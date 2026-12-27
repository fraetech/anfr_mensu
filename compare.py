#!/usr/bin/env python3
"""
compare.py - Comparaison de deux snapshots ANFR mensuels
Produit un diff JSON compact entre snapshot_YYYYMM.jsonl.gz (ancien) et (nouveau)

Usage:
    python3 compare.py --old snapshot_202604.jsonl.gz --new snapshot_202605.jsonl.gz
    python3 compare.py --old snapshot_202604.jsonl.gz --new snapshot_202605.jsonl.gz --out ./diff

Produit : diff_202604_202605.json.gz

Conventions JSON de sortie (format 2) :
  Clés courtes, aucun champ absent/vide.
  diff:  {"champ": [val_avant, val_apres]}
  add/del/mod à chaque niveau (station, antenne, émetteur, bande)
  sup:   SUP_ID du support de la station
  act:   codes d'action de la station, nomenclature hebdo
         (AJO, SUP, ALL, EXT, CHI, CHA, CHL, CHT, CHH, CHP, CHZ)
  on:    date de mise en service (émetteur, ou station à défaut d'émetteur)
  off:   true si la date de mise en service d'un émetteur disparaît

  Les dates administratives et les corrections de date (date → autre date)
  ne sont pas considérées comme des changements.
"""

import argparse
import gzip
import itertools
import json
import logging
import os
import sqlite3
import sys
import tempfile
import zlib
from collections import defaultdict
from datetime import datetime

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Champs comparés à chaque niveau (clé snapshot → clé diff)
# ---------------------------------------------------------------------------

CHAMPS_STATION = {
    "lat":          "lat",
    "lon":          "lon",
    "nature":       "nat",
    "hauteur":      "haut",
    "proprietaire": "prop",
    "exploitant":   "exp",
    "lieu":         "lieu",
    "adresse":      "adr",
    "code_postal":  "cp",
    "insee":        "insee",
    "date_implantation": "dt_impl",
    "date_modif":   "dt_mod",
    "date_service": "dt_svc",
}

# Champs station exclus du diff : les dates sont soit administratives, soit
# des corrections ; la mise en service (vide → date) est signalée par "on".
CHAMPS_STATION_HORS_DIFF = {"date_implantation", "date_modif", "date_service"}

# Code d'action associé à un champ station modifié
ACTION_PAR_CHAMP = {
    "sup": "CHI",
    "adr": "CHA", "lieu": "CHA", "cp": "CHA", "insee": "CHA",
    "lat": "CHL", "lon": "CHL",
    "nat": "CHT", "haut": "CHH", "prop": "CHP",
}

# Ordre d'écriture des codes dans "act"
ORDRE_ACTIONS = ["AJO", "SUP", "ALL", "EXT", "CHI", "CHA",
                 "CHL", "CHT", "CHH", "CHP", "CHZ"]

CHAMPS_ANTENNE = {
    "type_antenne": "type",
    "dimension":    "dim",
    "rayon":        "ray",
    "azimut":       "az",
    "alt_bas":      "alt",
}

CHAMPS_EMETTEUR = {
    "systeme":      "sys",
    "date_service": "dt_svc",
}

CHAMPS_BANDE = {
    "f_debut": "fd",
    "f_fin":   "ff",
    "unite":   "u",
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def fusionner_station(sta: dict, ligne: dict) -> None:
    """
    Une station peut apparaître sur plusieurs supports (une ligne par support) :
    on réunit les antennes et on garde les champs propres à chaque support.
    """
    sup = ligne.get("sup_id")
    if sup not in sta["supports"]:
        sta["supports"][sup] = {
            key: value for key, value in ligne.items() if key != "antennes"
        }
    antennes = ligne.get("antennes", [])
    if not antennes:
        return
    connues = sta.get("_aer_ids")
    if connues is None:
        connues = sta["_aer_ids"] = set()
    for antenne in antennes:
        aer_id = antenne["aer_id"]
        if aer_id not in connues:
            connues.add(aer_id)
            sta["antennes"].append(antenne)


def vue_support(sta: dict, sup: str | None) -> dict:
    """Station vue depuis le support `sup`, avec toutes ses antennes."""
    return {**sta["supports"][sup], "antennes": sta["antennes"]}


def cle_sup(sup: str | None) -> tuple:
    """Tri numérique des SUP_ID, indépendant de l'ordre des lignes."""
    s = sup or ""
    return (len(s), s)


def read_snapshot(path: str) -> dict:
    """
    Charge un snapshot en mémoire, principalement utile pour les petits fichiers.
    Le pipeline utilise iter_snapshot_pairs pour borner l'usage mémoire.
    """
    data = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            sta = obj.get("sta_nm_anfr")
            if not sta:
                continue
            if sta not in data:
                data[sta] = {"sta_nm_anfr": sta, "antennes": [], "supports": {}}
            fusionner_station(data[sta], obj)
    log.info("  %s : %d stations", os.path.basename(path), len(data))
    return data


def _charger_snapshot_sqlite(connection: sqlite3.Connection, path: str, cote: int) -> None:
    """Indexe les lignes d'un snapshot sur disque sans conserver les stations en RAM."""
    batch = []
    lus = 0
    with gzip.open(path, "rt", encoding="utf-8") as fichier:
        for sequence, ligne in enumerate(fichier):
            ligne = ligne.strip()
            if not ligne:
                continue
            station = json.loads(ligne).get("sta_nm_anfr")
            if not station:
                continue
            batch.append((station, cote, sequence, zlib.compress(ligne.encode("utf-8"), 1)))
            if len(batch) >= 2_000:
                connection.executemany(
                    "INSERT INTO snapshots (sta, side, seq, payload) VALUES (?, ?, ?, ?)",
                    batch,
                )
                lus += len(batch)
                batch.clear()
                if lus % 50_000 == 0:
                    log.info("  ... %s : %d lignes indexées", os.path.basename(path), lus)
    if batch:
        connection.executemany(
            "INSERT INTO snapshots (sta, side, seq, payload) VALUES (?, ?, ?, ?)",
            batch,
        )
        lus += len(batch)
    log.info("  %s : %d lignes indexées", os.path.basename(path), lus)


def iter_snapshot_pairs(old_path: str, new_path: str, temp_dir: str):
    """
    Parcourt l'union des stations sans charger les deux snapshots en mémoire.
    Les lignes compressées temporairement dans SQLite sont lues dans l'ordre
    station/support, ce qui limite l'usage mémoire à une station à la fois.
    """
    with tempfile.TemporaryDirectory(prefix="anfr-compare-", dir=temp_dir) as temp:
        database = os.path.join(temp, "snapshots.sqlite3")
        connection = sqlite3.connect(database)
        try:
            connection.execute("PRAGMA journal_mode=OFF")
            connection.execute("PRAGMA synchronous=OFF")
            connection.execute("PRAGMA temp_store=FILE")
            connection.execute("PRAGMA cache_size=-8192")
            connection.execute(
                "CREATE TABLE snapshots (sta TEXT, side INTEGER, seq INTEGER, payload BLOB)"
            )
            log.info("Indexation de l'ancien snapshot...")
            _charger_snapshot_sqlite(connection, old_path, 0)
            log.info("Indexation du nouveau snapshot...")
            _charger_snapshot_sqlite(connection, new_path, 1)
            connection.commit()
            connection.execute(
                "CREATE INDEX snapshots_by_station ON snapshots (sta, side, seq)"
            )
            cursor = connection.execute(
                "SELECT sta, side, payload FROM snapshots ORDER BY sta, side, seq"
            )
            for station_id, rows in itertools.groupby(cursor, key=lambda row: row[0]):
                station_old = None
                station_new = None
                for _, side, payload in rows:
                    ligne = json.loads(zlib.decompress(payload))
                    if side == 0:
                        if station_old is None:
                            station_old = {
                                "sta_nm_anfr": station_id,
                                "antennes": [],
                                "supports": {},
                            }
                        fusionner_station(station_old, ligne)
                    else:
                        if station_new is None:
                            station_new = {
                                "sta_nm_anfr": station_id,
                                "antennes": [],
                                "supports": {},
                            }
                        fusionner_station(station_new, ligne)
                yield station_id, station_old, station_new
        finally:
            connection.close()


def diff_champs(obj_old: dict, obj_new: dict, mapping: dict) -> dict:
    """
    Compare les champs scalaires définis dans `mapping`.
    Retourne uniquement les champs qui ont changé : {cle_courte: [avant, apres]}
    """
    d = {}
    for champ_long, cle_courte in mapping.items():
        v_old = obj_old.get(champ_long)
        v_new = obj_new.get(champ_long)
        if v_old != v_new:
            d[cle_courte] = [v_old, v_new]
    return d


def station_mini(sta: dict) -> dict:
    """Représentation minimale d'une station supprimée (juste pour la carte)."""
    obj = {"sta": sta["sta_nm_anfr"]}
    if sta.get("lat") is not None:
        obj["lat"] = sta["lat"]
    if sta.get("lon") is not None:
        obj["lon"] = sta["lon"]
    if sta.get("exploitant"):
        obj["exp"] = sta["exploitant"]
    if sta.get("nature"):
        obj["nat"] = sta["nature"]
    return obj


def normalise_bande(b: dict) -> tuple:
    """Clé de comparaison pour une bande (fd, ff, u) — sert de clé de set."""
    return (b.get("f_debut"), b.get("f_fin"), b.get("unite"))


def bandes_reelles(emr: dict) -> dict:
    """{clé: bande} des seules bandes qui portent une fréquence."""
    return {
        normalise_bande(b): b for b in emr.get("bandes", [])
        if b.get("f_debut") is not None or b.get("f_fin") is not None
    }


def bande_compact(b: dict) -> dict:
    """Bande complète en clés courtes, sans champs None."""
    obj = {}
    for long, court in CHAMPS_BANDE.items():
        v = b.get(long)
        if v is not None:
            obj[court] = v
    return obj


def emetteur_compact(emr: dict) -> dict:
    """Émetteur complet en clés courtes (pour les ajouts dans le diff)."""
    obj = {}
    if emr.get("emr_id"):
        obj["emr"] = emr["emr_id"]
    for long, court in CHAMPS_EMETTEUR.items():
        v = emr.get(long)
        if v is not None:
            obj[court] = v
    bandes = bandes_reelles(emr).values()
    if bandes:
        obj["ban"] = [bande_compact(b) for b in bandes]
    return obj


def antenne_compact(ant: dict) -> dict:
    """Antenne complète en clés courtes (pour les ajouts dans le diff)."""
    obj = {}
    if ant.get("aer_id"):
        obj["aer"] = ant["aer_id"]
    for long, court in CHAMPS_ANTENNE.items():
        v = ant.get(long)
        if v is not None:
            obj[court] = v
    emetteurs = ant.get("emetteurs", [])
    if emetteurs:
        obj["emr"] = [emetteur_compact(e) for e in emetteurs]
    return obj


def station_compact(sta: dict) -> dict:
    """Station complète en clés courtes (pour les ajouts dans le diff)."""
    obj = {"sta": sta["sta_nm_anfr"]}
    if sta.get("sup_id"):
        obj["sup"] = sta["sup_id"]
    for long, court in CHAMPS_STATION.items():
        v = sta.get(long)
        if v is not None:
            obj[court] = v
    antennes = sta.get("antennes", [])
    if antennes:
        obj["ant"] = [antenne_compact(a) for a in antennes]
    return obj


# ---------------------------------------------------------------------------
# Diff émetteur
# ---------------------------------------------------------------------------

def diff_emetteur(emr_old: dict, emr_new: dict) -> dict | None:
    """
    Compare deux emetteurs (meme emr_id, ou paire retrait + ajout identique).
    Retourne None si identiques, sinon l'objet de diff.
    Le systeme est toujours inclus pour l'affichage contextuel.
    """
    if emr_old == emr_new:
        return None

    sys_val = emr_old.get("systeme") or emr_new.get("systeme")
    result = {"emr": emr_new["emr_id"]}
    if sys_val:
        result["sys"] = sys_val  # contexte toujours present

    if emr_old.get("systeme") != emr_new.get("systeme"):
        result["diff"] = {"sys": [emr_old.get("systeme"), emr_new.get("systeme")]}

    # Mise en service : seuls vide → date et date → vide comptent
    dt_old, dt_new = emr_old.get("date_service"), emr_new.get("date_service")
    if dt_new and not dt_old:
        result["on"] = dt_new
        bandes = bandes_reelles(emr_new).values()
        if bandes:
            result["ban"] = [bande_compact(b) for b in bandes]
    elif dt_old and not dt_new:
        result["off"] = True

    # Bandes : comparaison par (fd, ff, u)
    bandes_old = bandes_reelles(emr_old)
    bandes_new = bandes_reelles(emr_new)

    ban_add = [bande_compact(bandes_new[k]) for k in bandes_new if k not in bandes_old]
    ban_del = [bande_compact(bandes_old[k]) for k in bandes_old if k not in bandes_new]

    if ban_add:
        result["ban+"] = ban_add
    if ban_del:
        result["ban-"] = ban_del

    if set(result.keys()) <= {"emr", "sys"}:  # rien change hormis le contexte sys
        return None
    return result


def apparier_identiques(retires: list, ajoutes: list) -> tuple[list, list, list]:
    """
    Apparie les retraits et ajouts d'un émetteur identique (même système, mêmes
    bandes) sur une antenne : l'ANFR a seulement renuméroté l'émetteur.
    Retourne (retraits restants, ajouts restants, paires (ancien, nouveau)).
    """
    def signature(e):
        return (e.get("systeme"), frozenset(bandes_reelles(e)))

    disponibles = defaultdict(list)
    for e in ajoutes:
        if e.get("systeme"):
            disponibles[signature(e)].append(e)

    restants, paires = [], []
    for ancien in retires:
        candidats = disponibles.get(signature(ancien))
        if not candidats:
            restants.append(ancien)
            continue
        # À signature égale, préférer celui qui a la même date de service
        i = next((i for i, e in enumerate(candidats)
                  if e.get("date_service") == ancien.get("date_service")), 0)
        paires.append((ancien, candidats.pop(i)))

    apparies = {n["emr_id"] for _, n in paires}
    return restants, [e for e in ajoutes if e["emr_id"] not in apparies], paires


# ---------------------------------------------------------------------------
# Diff antenne
# ---------------------------------------------------------------------------

def diff_antenne(ant_old: dict, ant_new: dict) -> dict | None:
    """
    Compare deux antennes (meme aer_id).
    Retourne None si identiques, sinon l'objet de diff.
    Le contexte de l'antenne (type, azimut, systemes) est toujours inclus
    pour permettre l'affichage sans lookup supplementaire.
    """
    if ant_old == ant_new:
        return None

    result = {"aer": ant_old["aer_id"]}

    # Contexte : valeurs courantes de l'antenne + systemes portes
    # Permet d'afficher "Yagi 240deg [5G NR, LTE]" dans le popup sans lookup
    ctx = {}
    for long, court in CHAMPS_ANTENNE.items():
        v = ant_new.get(long) if ant_new.get(long) is not None else ant_old.get(long)
        if v is not None:
            ctx[court] = v
    # Champs scalaires antenne
    d = diff_champs(ant_old, ant_new, CHAMPS_ANTENNE)
    if d:
        result["diff"] = d

    # Émetteurs : indexés par emr_id
    emr_old_map = {e["emr_id"]: e for e in ant_old.get("emetteurs", [])}
    emr_new_map = {e["emr_id"]: e for e in ant_new.get("emetteurs", [])}

    ids_old = set(emr_old_map)
    ids_new = set(emr_new_map)

    retires, ajoutes, paires = apparier_identiques(
        [emr_old_map[i] for i in sorted(ids_old - ids_new)],
        [emr_new_map[i] for i in sorted(ids_new - ids_old)],
    )
    paires += [(emr_old_map[i], emr_new_map[i]) for i in sorted(ids_old & ids_new)]

    emr_add = [emetteur_compact(e) for e in ajoutes]
    emr_del = [emetteur_compact(e) for e in retires]
    emr_mod = [d_emr for d_emr in (diff_emetteur(o, n) for o, n in paires) if d_emr]

    if emr_add:
        result["emr+"] = emr_add
    if emr_del:
        result["emr-"] = emr_del
    if emr_mod:
        result["emr~"] = emr_mod

    if set(result.keys()) <= {"aer"}:
        return None

    # Systèmes du contexte : tous si l'antenne change physiquement,
    # sinon seulement ceux dont un émetteur change.
    if "diff" in result:
        sys_set = {e.get("systeme") for e in
                   ant_old.get("emetteurs", []) + ant_new.get("emetteurs", [])}
    else:
        sys_set = set()
        for e in emr_add + emr_del + emr_mod:
            sys_set.add(e.get("sys"))
            sys_set.update(e.get("diff", {}).get("sys", []))
    sys_set.discard(None)
    if sys_set:
        ctx["sys"] = sorted(sys_set)
    if ctx:
        result["ctx"] = ctx
    return result


# ---------------------------------------------------------------------------
# Diff station
# ---------------------------------------------------------------------------

def codes_action(result: dict) -> list:
    """Codes d'action d'une station modifiée, déduits de son diff."""
    codes = {ACTION_PAR_CHAMP[k] for k in result.get("diff", {}) if k in ACTION_PAR_CHAMP}
    if "on" in result:
        codes.add("ALL")
    if "ant+" in result:
        codes.add("AJO")
    if "ant-" in result:
        codes.add("SUP")
    for ant in result.get("ant~", []):
        if "az" in ant.get("diff", {}):
            codes.add("CHZ")
        if "emr+" in ant:
            codes.add("AJO")
        if "emr-" in ant:
            codes.add("SUP")
        for emr in ant.get("emr~", []):
            if "on" in emr:
                codes.add("ALL")
            if "off" in emr:
                codes.add("EXT")
            if "ban+" in emr:
                codes.add("AJO")
            if "ban-" in emr:
                codes.add("SUP")
    return [c for c in ORDRE_ACTIONS if c in codes]


def diff_station(sta_old: dict, sta_new: dict) -> dict | None:
    """
    Compare deux stations (même sta_nm_anfr).
    Retourne None si aucun changement, sinon l'objet de diff compact.
    """
    if sta_old == sta_new:
        return None

    # Comparer les champs sur un même support quand c'est possible
    communs = set(sta_old["supports"]) & set(sta_new["supports"])
    sup_old = min(communs or sta_old["supports"], key=cle_sup)
    sup_new = min(communs or sta_new["supports"], key=cle_sup)
    sta_old = vue_support(sta_old, sup_old)
    sta_new = vue_support(sta_new, sup_new)

    result = {
        "sta": sta_old["sta_nm_anfr"],
        "lat": sta_new.get("lat") or sta_old.get("lat"),
        "lon": sta_new.get("lon") or sta_old.get("lon"),
    }
    if result["lat"] is None:
        result.pop("lat")
    if result["lon"] is None:
        result.pop("lon")
    if sup_new or sup_old:
        result["sup"] = sup_new or sup_old

    # Contexte station toujours present pour l'affichage dans le popup
    # On prend les valeurs nouvelles en priorite (ou anciennes si absentes)
    for long, court in [("exploitant","exp"), ("nature","nat"), ("hauteur","haut"),
                        ("proprietaire","prop"), ("lieu","lieu"), ("adresse","adr"),
                        ("code_postal","cp"), ("insee","insee")]:
        v = sta_new.get(long) if sta_new.get(long) is not None else sta_old.get(long)
        if v is not None:
            result[court] = v

    # Champs scalaires station
    d = diff_champs(sta_old, sta_new, {
        k: v for k, v in CHAMPS_STATION.items() if k not in CHAMPS_STATION_HORS_DIFF
    })
    if not communs and sup_old != sup_new:
        d["sup"] = [sup_old, sup_new]
    if d:
        result["diff"] = d

    # Antennes : indexées par aer_id
    ant_old_map = {a["aer_id"]: a for a in sta_old.get("antennes", [])}
    ant_new_map = {a["aer_id"]: a for a in sta_new.get("antennes", [])}

    ids_old = set(ant_old_map)
    ids_new = set(ant_new_map)

    ant_add = [antenne_compact(ant_new_map[i]) for i in sorted(ids_new - ids_old)]
    ant_del = [antenne_compact(ant_old_map[i]) for i in sorted(ids_old - ids_new)]
    ant_mod = []

    for aer_id in sorted(ids_old & ids_new):
        d_ant = diff_antenne(ant_old_map[aer_id], ant_new_map[aer_id])
        if d_ant:
            ant_mod.append(d_ant)

    if ant_add:
        result["ant+"] = ant_add
    if ant_del:
        result["ant-"] = ant_del
    if ant_mod:
        result["ant~"] = ant_mod

    # Mise en service de la station, si aucun émetteur ne la porte déjà
    emetteur_active = any("on" in e for a in ant_mod for e in a.get("emr~", []))
    if sta_new.get("date_service") and not sta_old.get("date_service") and not emetteur_active:
        result["on"] = sta_new["date_service"]

    # Champs contexte toujours presents - on verifie qu'il y a un vrai changement
    if not result.keys() & {"diff", "on", "ant+", "ant-", "ant~"}:
        return None
    codes = codes_action(result)
    if codes:
        result["act"] = codes
    return result


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Diff ANFR entre deux snapshots mensuels")
    parser.add_argument("--old", required=True, help="Snapshot ancien (snapshot_YYYYMM.jsonl.gz)")
    parser.add_argument("--new", required=True, help="Snapshot nouveau (snapshot_YYYYMM.jsonl.gz)")
    parser.add_argument("--out", default=".", help="Répertoire de sortie (défaut: .)")
    args = parser.parse_args()

    for p in (args.old, args.new):
        if not os.path.exists(p):
            log.error("Fichier introuvable : %s", p)
            sys.exit(1)

    # Extraction des mois depuis les noms de fichiers
    def extract_mois(path):
        base = os.path.basename(path)  # snapshot_202604.jsonl.gz
        parts = base.replace(".jsonl.gz", "").split("_")
        return parts[-1] if parts else "???"

    mois_old = extract_mois(args.old)
    mois_new = extract_mois(args.new)
    out_name = f"diff_{mois_old}_{mois_new}.json.gz"
    out_path = os.path.join(args.out, out_name)
    os.makedirs(args.out, exist_ok=True)

    log.info("=== Diff ANFR %s → %s ===", mois_old, mois_new)
    t0 = datetime.now()

    # --- Comparaison progressive des snapshots ---
    log.info("Comparaison des stations (index temporaire SQLite)...")
    ajouts = []
    suppressions = []
    modifications = []

    def entiere(sta, code):
        sup = min(sta["supports"], key=cle_sup)
        return {**station_compact(vue_support(sta, sup)), "act": [code]}

    for i, (_, sta_old, sta_new) in enumerate(
        iter_snapshot_pairs(args.old, args.new, args.out), start=1
    ):
        if sta_old is None:
            ajouts.append(entiere(sta_new, "AJO"))
        elif sta_new is None:
            suppressions.append(entiere(sta_old, "SUP"))
        else:
            modification = diff_station(sta_old, sta_new)
            if modification:
                modifications.append(modification)
        if i % 50_000 == 0:
            log.info(
                "  ... %d stations comparées (+%d / -%d / ~%d)",
                i,
                len(ajouts),
                len(suppressions),
                len(modifications),
            )

    stats = {
        "add": len(ajouts),
        "del": len(suppressions),
        "mod": len(modifications),
    }
    log.info("Résultats : +%d  -%d  ~%d", stats["add"], stats["del"], stats["mod"])

    # --- Écriture ---
    output = {
        "format": 2,
        "old": mois_old,
        "new": mois_new,
        "stats": stats,
    }
    if ajouts:
        output["add"] = ajouts
    if suppressions:
        output["del"] = suppressions
    if modifications:
        output["mod"] = modifications

    log.info("Écriture → %s", out_path)
    with gzip.open(out_path, "wt", encoding="utf-8", compresslevel=1) as f:
        json.dump(output, f, ensure_ascii=False, separators=(",", ":"))

    size_mb = os.path.getsize(out_path) / 1_048_576
    elapsed = (datetime.now() - t0).total_seconds()
    log.info("→ %.1f Mo en %.1f s", size_mb, elapsed)
    log.info("=== Terminé ===")


if __name__ == "__main__":
    main()
