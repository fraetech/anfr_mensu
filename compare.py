#!/usr/bin/env python3
"""
compare.py - Comparaison de deux snapshots ANFR mensuels
Produit un diff JSON compact entre snapshot_YYYYMM.jsonl.gz (ancien) et (nouveau)

Usage:
    python3 compare.py --old snapshot_202604.jsonl.gz --new snapshot_202605.jsonl.gz
    python3 compare.py --old snapshot_202604.jsonl.gz --new snapshot_202605.jsonl.gz --out ./diff

Produit : diff_202604_202605.json.gz

Conventions JSON de sortie :
  Clés courtes, aucun champ absent/vide.
  diff:  {"champ": [val_avant, val_apres]}
  add/del/mod à chaque niveau (station, antenne, émetteur, bande)
"""

import argparse
import gzip
import json
import logging
import os
import sys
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

def read_snapshot(path: str) -> dict:
    """
    Lit un .jsonl.gz ligne par ligne.
    Retourne un dict {sta_nm_anfr: objet_station}.
    ~50 Mo gzippé → ~200-300 Mo décompressé en RAM, acceptable sur RPi 4.
    """
    data = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            sta = obj.get("sta_nm_anfr")
            if sta:
                data[sta] = obj
    log.info("  %s : %d stations", os.path.basename(path), len(data))
    return data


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
    bandes = emr.get("bandes", [])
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
    Compare deux emetteurs (meme emr_id).
    Retourne None si identiques, sinon l'objet de diff.
    Le systeme est toujours inclus pour l'affichage contextuel.
    """
    sys_val = emr_old.get("systeme") or emr_new.get("systeme")
    result = {"emr": emr_old["emr_id"]}
    if sys_val:
        result["sys"] = sys_val  # contexte toujours present

    # Champs scalaires
    d = diff_champs(emr_old, emr_new, CHAMPS_EMETTEUR)
    if d:
        result["diff"] = d

    # Bandes : comparaison par (fd, ff, u)
    bandes_old = {normalise_bande(b): b for b in emr_old.get("bandes", [])}
    bandes_new = {normalise_bande(b): b for b in emr_new.get("bandes", [])}

    ban_add = [bande_compact(bandes_new[k]) for k in bandes_new if k not in bandes_old]
    ban_del = [bande_compact(bandes_old[k]) for k in bandes_old if k not in bandes_new]

    if ban_add:
        result["ban+"] = ban_add
    if ban_del:
        result["ban-"] = ban_del

    if set(result.keys()) <= {"emr", "sys"}:  # rien change hormis le contexte sys
        return None
    return result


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
    result = {"aer": ant_old["aer_id"]}

    # Contexte : valeurs courantes de l'antenne + systemes portes
    # Permet d'afficher "Yagi 240deg [5G NR, LTE]" dans le popup sans lookup
    ctx = {}
    for long, court in CHAMPS_ANTENNE.items():
        v = ant_new.get(long) if ant_new.get(long) is not None else ant_old.get(long)
        if v is not None:
            ctx[court] = v
    sys_set = set()
    for e in ant_old.get("emetteurs", []) + ant_new.get("emetteurs", []):
        s = e.get("systeme")
        if s:
            sys_set.add(s)
    if sys_set:
        ctx["sys"] = sorted(sys_set)
    if ctx:
        result["ctx"] = ctx

    # Champs scalaires antenne
    d = diff_champs(ant_old, ant_new, CHAMPS_ANTENNE)
    if d:
        result["diff"] = d

    # Émetteurs : indexés par emr_id
    emr_old_map = {e["emr_id"]: e for e in ant_old.get("emetteurs", [])}
    emr_new_map = {e["emr_id"]: e for e in ant_new.get("emetteurs", [])}

    ids_old = set(emr_old_map)
    ids_new = set(emr_new_map)

    emr_add = [emetteur_compact(emr_new_map[i]) for i in ids_new - ids_old]
    emr_del = [emetteur_compact(emr_old_map[i]) for i in ids_old - ids_new]
    emr_mod = []

    for emr_id in ids_old & ids_new:
        d_emr = diff_emetteur(emr_old_map[emr_id], emr_new_map[emr_id])
        if d_emr:
            emr_mod.append(d_emr)

    if emr_add:
        result["emr+"] = emr_add
    if emr_del:
        result["emr-"] = emr_del
    if emr_mod:
        result["emr~"] = emr_mod

    # ctx est toujours present, donc on verifie qu'il y a autre chose que aer+ctx
    if set(result.keys()) <= {"aer", "ctx"}:
        return None
    return result


# ---------------------------------------------------------------------------
# Diff station
# ---------------------------------------------------------------------------

def diff_station(sta_old: dict, sta_new: dict) -> dict | None:
    """
    Compare deux stations (même sta_nm_anfr).
    Retourne None si identiques, sinon l'objet de diff compact.
    """
    result = {
        "sta": sta_old["sta_nm_anfr"],
        "lat": sta_new.get("lat") or sta_old.get("lat"),
        "lon": sta_new.get("lon") or sta_old.get("lon"),
    }
    if result["lat"] is None:
        result.pop("lat")
    if result["lon"] is None:
        result.pop("lon")

    # Contexte station toujours present pour l'affichage dans le popup
    # On prend les valeurs nouvelles en priorite (ou anciennes si absentes)
    for long, court in [("exploitant","exp"), ("nature","nat"), ("hauteur","haut"),
                        ("proprietaire","prop"), ("lieu","lieu"), ("adresse","adr"),
                        ("code_postal","cp"), ("insee","insee")]:
        v = sta_new.get(long) if sta_new.get(long) is not None else sta_old.get(long)
        if v is not None:
            result[court] = v

    # Champs scalaires station
    d = diff_champs(sta_old, sta_new, CHAMPS_STATION)
    # lat/lon déjà gérés séparément — on les retire du diff si présents
    d.pop("lat", None)
    d.pop("lon", None)
    if d:
        result["diff"] = d

    # Antennes : indexées par aer_id
    ant_old_map = {a["aer_id"]: a for a in sta_old.get("antennes", [])}
    ant_new_map = {a["aer_id"]: a for a in sta_new.get("antennes", [])}

    ids_old = set(ant_old_map)
    ids_new = set(ant_new_map)

    ant_add = [antenne_compact(ant_new_map[i]) for i in ids_new - ids_old]
    ant_del = [antenne_compact(ant_old_map[i]) for i in ids_old - ids_new]
    ant_mod = []

    for aer_id in ids_old & ids_new:
        d_ant = diff_antenne(ant_old_map[aer_id], ant_new_map[aer_id])
        if d_ant:
            ant_mod.append(d_ant)

    if ant_add:
        result["ant+"] = ant_add
    if ant_del:
        result["ant-"] = ant_del
    if ant_mod:
        result["ant~"] = ant_mod

    # Champs contexte toujours presents - on verifie qu'il y a un vrai changement
    ctx_keys = {"sta", "lat", "lon", "exp", "nat", "haut", "prop", "lieu", "adr", "cp", "insee"}
    if set(result.keys()) <= ctx_keys:
        return None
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

    # Chargement des deux snapshots en RAM
    log.info("Chargement ancien snapshot...")
    snap_old = read_snapshot(args.old)
    log.info("Chargement nouveau snapshot...")
    snap_new = read_snapshot(args.new)

    stas_old = set(snap_old)
    stas_new = set(snap_new)

    # --- Ajouts ---
    log.info("Calcul des ajouts...")
    ajouts = [station_compact(snap_new[s]) for s in sorted(stas_new - stas_old)]

    # --- Suppressions ---
    log.info("Calcul des suppressions...")
    suppressions = [station_compact(snap_old[s]) for s in sorted(stas_old - stas_new)]

    # --- Modifications ---
    log.info("Calcul des modifications (%d stations communes)...", len(stas_old & stas_new))
    modifications = []
    communes = stas_old & stas_new
    for i, sta_id in enumerate(sorted(communes)):
        d = diff_station(snap_old[sta_id], snap_new[sta_id])
        if d:
            modifications.append(d)
        if (i + 1) % 50_000 == 0:
            log.info("  ... %d / %d comparées (%d modifs)", i + 1, len(communes), len(modifications))

    stats = {
        "add": len(ajouts),
        "del": len(suppressions),
        "mod": len(modifications),
    }
    log.info("Résultats : +%d  -%d  ~%d", stats["add"], stats["del"], stats["mod"])

    # --- Écriture ---
    output = {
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
    with gzip.open(out_path, "wt", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, separators=(",", ":"))

    size_mb = os.path.getsize(out_path) / 1_048_576
    elapsed = (datetime.now() - t0).total_seconds()
    log.info("→ %.1f Mo en %.1f s", size_mb, elapsed)
    log.info("=== Terminé ===")


if __name__ == "__main__":
    main()
