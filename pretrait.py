#!/usr/bin/env python3
"""
pretrait.py - Prétraitement des données ANFR mensuelles
Fusionne les 5 fichiers .txt en un snapshot normalisé (JSON Lines gzippé)

Usage:
    python3 pretrait.py --data ./data --ref ./ref --mois 202604 202605

Pour chaque mois demandé, cherche dans ./data un zip du type
  YYYYMM*data*.zip  (ex: 20260430-export-etalab-data.zip)
et dans ./ref un zip du type
  YYYYMM*ref*.zip   (ex: 20260430-export-etalab-ref.zip)

Produit un fichier snapshot_YYYYMM.jsonl.gz par mois (skippé si déjà présent).

Format de sortie .jsonl.gz : une ligne = un objet JSON = une station complète
avec ses antennes, émetteurs et bandes déjà fusionnés et libellés résolus.
"""

import argparse
import csv
import gzip
import io
import json
import logging
import os
import sys
import zipfile
from collections import defaultdict
from datetime import date, datetime
from fnmatch import fnmatch
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)
DEFAULT_INSEE_PATH = (
    Path(__file__).resolve().parent.parent
    / "anfr_hebdo"
    / "files"
    / "cc_insee"
    / "cc_insee.csv"
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def find_zip(directory: str, mois: str, kind: str) -> str | None:
    """
    Cherche dans `directory` un zip correspondant au mois YYYYMM et au type
    'data' ou 'ref'. Retourne le chemin complet ou None.
    Ex: 20260430-export-etalab-data.zip  →  mois=202604, kind=data
    """
    prefix = mois  # "202604"
    candidates = [
        fname
        for fname in os.listdir(directory)
        if fname.endswith(".zip") and fname[:6] == prefix and kind in fname.lower()
    ]
    if not candidates:
        return None
    return os.path.join(directory, max(candidates))


def csv_rows_with_columns(file):
    """Retourne un lecteur CSV rapide et l'index de chaque colonne."""
    reader = csv.reader(file, delimiter=";")
    columns = {name: index for index, name in enumerate(next(reader, []))}
    return reader, columns


def csv_cell(row: list[str], index: int | None, default: str = "") -> str:
    """Accède à une colonne sans construire le dictionnaire de DictReader."""
    if index is None:
        return default
    try:
        return row[index]
    except IndexError:
        return default


def open_txt_from_zip(zf: zipfile.ZipFile, filename: str):
    """
    Ouvre un fichier .txt depuis un ZipFile en streaming.
    Essaie UTF-8 d'abord (exports recents), puis latin-1 en fallback.
    Retourne un TextIOWrapper utilisable comme fichier texte.
    """
    target = None
    for name in zf.namelist():
        if os.path.basename(name).upper() == filename.upper():
            target = name
            break
    if target is None:
        raise FileNotFoundError(f"{filename} introuvable dans le zip")

    # Detecter l'encodage : lire les premiers octets et tenter UTF-8
    with zf.open(target) as probe:
        sample = probe.read(4096)
    try:
        sample.decode("utf-8")
        encoding = "utf-8"
    except UnicodeDecodeError:
        encoding = "latin-1"

    raw = zf.open(target)
    return io.TextIOWrapper(raw, encoding=encoding, errors="replace", newline="")


def dms_to_decimal(deg, mn, sc, hemi: str) -> float | None:
    """Convertit DMS (degrés/minutes/secondes + hémisphère) en décimal."""
    try:
        val = float(deg) + float(mn) / 60 + float(sc) / 3600
        if hemi.upper() in ("S", "W"):
            val = -val
        return round(val, 6)
    except (ValueError, TypeError):
        return None


def parse_date(s: str) -> str | None:
    """DD/MM/YYYY → YYYY-MM-DD, ou None si vide/invalide."""
    if not s:
        return None
    value = s.strip()
    if not value:
        return None
    if len(value) == 10 and value[2] == "/" and value[5] == "/":
        day, month, year = value[:2], value[3:5], value[6:]
    elif len(value) == 10 and value[4] == "-" and value[7] == "-":
        year, month, day = value[:4], value[5:7], value[8:]
    else:
        parts = value.split("/")
        if len(parts) == 3:
            day, month, year = parts
        else:
            parts = value.split("-")
            if len(parts) != 3:
                return None
            year, month, day = parts
    if len(year) != 4:
        return None
    try:
        parsed = date(int(year), int(month), int(day))
        if parsed.year < 1000:
            return parsed.strftime("%Y-%m-%d")
        return parsed.isoformat()
    except ValueError:
        return None


def parse_float(s: str) -> float | None:
    """Nombre ANFR (virgule ou point décimal) → float, ou None si vide/invalide."""
    try:
        return float(s.strip().replace(",", "."))
    except (ValueError, AttributeError):
        return None


def parse_azimut(s: str) -> int | float | None:
    """Azimut : entier si possible, sinon une décimale ("127,5" → 127.5)."""
    v = parse_float(s)
    if v is None:
        return None
    return int(v) if v.is_integer() else round(v, 1)


def load_insee_mapping(filepath: str | Path) -> dict[str, str]:
    """Charge le référentiel INSEE sous la forme {code_commune: 'CP VILLE'}."""
    mapping = {}
    with open(filepath, mode="r", encoding="ISO-8859-1", newline="") as file:
        reader = csv.reader(file, delimiter=";")
        for row in reader:
            if len(row) < 3:
                continue
            code = row[0].strip().replace("\ufeff", "").upper()
            if not code or code.startswith("#"):
                continue
            if code.isdigit():
                code = code.zfill(5)
            postal_code = row[2].strip()
            city = row[1].strip()
            if postal_code and city:
                mapping[code] = f"{postal_code} {city}"
    if not mapping:
        raise ValueError(f"Aucune commune exploitable dans le référentiel INSEE : {filepath}")
    return mapping


def convert_insee_address(
    insee_code: str | None,
    postal_code: str | None,
    insee_mapping: dict[str, str],
) -> str | None:
    """Remplace le code postal seul par le code postal et le nom de commune."""
    code = (insee_code or "").strip().upper()
    if code.isdigit():
        code = code.zfill(5)
    return insee_mapping.get(code, postal_code or None)


def load_ref_dict(zf: zipfile.ZipFile, filename: str, key_col: str, value_col: str) -> dict:
    """Charge un petit fichier REF depuis le zip → dict {key: value}."""
    try:
        f = open_txt_from_zip(zf, filename)
        reader = csv.DictReader(f, delimiter=";")
        result = {}
        for row in reader:
            k = row.get(key_col, "").strip()
            v = row.get(value_col, "").strip()
            if k:
                result[k] = v
        log.info("  REF %s : %d entrées", filename, len(result))
        return result
    except FileNotFoundError as e:
        log.warning("  %s", e)
        return {}


# ---------------------------------------------------------------------------
# Chargement des REF
# ---------------------------------------------------------------------------

def load_refs(ref_zip_path: str) -> dict:
    log.info("Chargement REF depuis : %s", os.path.basename(ref_zip_path))
    with zipfile.ZipFile(ref_zip_path, "r") as zf:
        return {
            "exploitants":    load_ref_dict(zf, "SUP_EXPLOITANT.txt",   "ADM_ID", "ADM_LB_NOM"),
            "natures":        load_ref_dict(zf, "SUP_NATURE.txt",        "NAT_ID", "NAT_LB_NOM"),
            "proprietaires":  load_ref_dict(zf, "SUP_PROPRIETAIRE.txt",  "TPO_ID", "TPO_LB"),
            "types_antenne":  load_ref_dict(zf, "SUP_TYPE_ANTENNE.txt",  "TAE_ID", "TAE_LB"),
        }


# ---------------------------------------------------------------------------
# Chargement des fichiers DATA intermédiaires
# ---------------------------------------------------------------------------

def load_stations(zf: zipfile.ZipFile, refs: dict) -> dict:
    f = open_txt_from_zip(zf, "SUP_STATION.txt")
    reader, columns = csv_rows_with_columns(f)
    sta_col = columns["STA_NM_ANFR"]
    adm_col = columns.get("ADM_ID")
    comsis_col = columns.get("DEM_NM_COMSIS")
    implant_col = columns.get("DTE_IMPLANTATION")
    modif_col = columns.get("DTE_MODIF")
    service_col = columns.get("DTE_EN_SERVICE")
    stations = {}
    for row in reader:
        sta = csv_cell(row, sta_col).strip()
        adm_id = csv_cell(row, adm_col).strip()
        stations[sta] = {
            "exploitant":        refs["exploitants"].get(adm_id, adm_id or None),
            "dem_comsis":        csv_cell(row, comsis_col).strip() or None,
            "date_implantation": parse_date(csv_cell(row, implant_col)),
            "date_modif":        parse_date(csv_cell(row, modif_col)),
            "date_service":      parse_date(csv_cell(row, service_col)),
        }
    log.info("  SUP_STATION  : %d stations", len(stations))
    return stations


def load_bandes(zf: zipfile.ZipFile) -> dict:
    """Charge les bandes en tuples compacts : {EMR_ID: [(debut, fin, unite)]}."""
    try:
        f = open_txt_from_zip(zf, "SUP_BANDE.txt")
    except FileNotFoundError as e:
        log.warning("  %s", e)
        return {}
    reader, columns = csv_rows_with_columns(f)
    emr_col = columns.get("EMR_ID")
    start_col = columns.get("BAN_NB_F_DEB")
    end_col = columns.get("BAN_NB_F_FIN")
    unit_col = columns.get("BAN_FG_UNITE")
    bandes: dict = defaultdict(list)
    band_count = 0
    for row in reader:
        emr_id = csv_cell(row, emr_col).strip()
        if not emr_id:
            continue
        fd = csv_cell(row, start_col).strip().replace(",", ".")
        ff = csv_cell(row, end_col).strip().replace(",", ".")
        if not fd and not ff:
            continue  # bande sans fréquence : aucune information
        bandes[emr_id].append((
            float(fd) if fd else None,
            float(ff) if ff else None,
            csv_cell(row, unit_col).strip() or None,
        ))
        band_count += 1
    log.info(
        "  SUP_BANDE    : %d émetteurs avec bandes (%d bandes)",
        len(bandes),
        band_count,
    )
    return dict(bandes)


def load_emetteurs(zf: zipfile.ZipFile, bandes: dict) -> dict:
    """
    dict {(STA_NM_ANFR, AER_ID): [{systeme, date_service, bandes}]}
    Associe les bandes compactes puis vide le dictionnaire source.
    """
    try:
        f = open_txt_from_zip(zf, "SUP_EMETTEUR.txt")
    except FileNotFoundError as e:
        log.error("  %s", e)
        return {}
    reader, columns = csv_rows_with_columns(f)
    sta_col = columns["STA_NM_ANFR"]
    aer_col = columns.get("AER_ID")
    emr_col = columns.get("EMR_ID")
    system_col = columns.get("EMR_LB_SYSTEME")
    service_col = columns.get("EMR_DT_SERVICE")
    emetteurs: dict = defaultdict(list)
    for row in reader:
        sta    = csv_cell(row, sta_col).strip()
        aer_id = csv_cell(row, aer_col).strip()
        emr_id = csv_cell(row, emr_col).strip()
        emetteurs[(sta, aer_id)].append({
            "emr_id":       emr_id,
            "systeme":      csv_cell(row, system_col).strip() or None,
            "date_service": parse_date(csv_cell(row, service_col)),
            "bandes":       bandes.get(emr_id, []),
        })
    bandes.clear()  # libère la RAM
    log.info("  SUP_EMETTEUR : %d (sta, aer) avec émetteurs", len(emetteurs))
    return dict(emetteurs)


def emetteur_snapshot(emetteur: dict) -> dict:
    """Convertit les bandes internes compactes vers le format JSON du snapshot."""
    return {
        "emr_id": emetteur["emr_id"],
        "systeme": emetteur["systeme"],
        "date_service": emetteur["date_service"],
        "bandes": [
            {"f_debut": debut, "f_fin": fin, "unite": unite}
            for debut, fin, unite in emetteur["bandes"]
        ],
    }


def load_antennes(zf: zipfile.ZipFile, refs: dict) -> tuple[dict, dict]:
    """
    Retourne :
      antennes_by_key  : {(STA_NM_ANFR, AER_ID): {infos antenne}}
      antennes_by_sup  : {SUP_ID: [(STA_NM_ANFR, AER_ID)]}  ← index pour jointure rapide
    """
    try:
        f = open_txt_from_zip(zf, "SUP_ANTENNE.txt")
    except FileNotFoundError as e:
        log.error("  %s", e)
        return {}, {}
    reader, columns = csv_rows_with_columns(f)
    sta_col = columns["STA_NM_ANFR"]
    aer_col = columns.get("AER_ID")
    type_col = columns.get("TAE_ID")
    sup_col = columns.get("SUP_ID")
    az_col = columns.get("AER_NB_AZIMUT")
    alt_col = columns.get("AER_NB_ALT_BAS")
    dim_col = columns.get("AER_NB_DIMENSION")
    ray_col = columns.get("AER_FG_RAYON")
    antennes_by_key: dict = {}
    antennes_by_sup: dict = defaultdict(list)
    for row in reader:
        sta    = csv_cell(row, sta_col).strip()
        aer_id = csv_cell(row, aer_col).strip()
        tae_id = csv_cell(row, type_col).strip()
        sup_id = csv_cell(row, sup_col).strip()
        az_raw = csv_cell(row, az_col).strip()
        al_raw = csv_cell(row, alt_col).strip()
        dm_raw = csv_cell(row, dim_col).strip()

        key = (sta, aer_id)
        antennes_by_key[key] = {
            "aer_id":       aer_id,
            "type_antenne": refs["types_antenne"].get(tae_id, tae_id or None),
            "dimension":    float(dm_raw.replace(",", ".")) if dm_raw else None,
            "rayon":        csv_cell(row, ray_col).strip() or None,
            "azimut":       parse_azimut(az_raw),
            "alt_bas":      float(al_raw.replace(",", ".")) if al_raw else None,
            "sup_id":       sup_id or None,
        }
        if sup_id:
            antennes_by_sup[sup_id].append(key)

    log.info("  SUP_ANTENNE  : %d antennes", len(antennes_by_key))
    return antennes_by_key, dict(antennes_by_sup)


# ---------------------------------------------------------------------------
# Stream SUP_SUPPORT → écriture JSON Lines
# ---------------------------------------------------------------------------

def stream_supports(
    zf: zipfile.ZipFile,
    refs: dict,
    stations: dict,
    antennes_by_key: dict,
    antennes_by_sup: dict,
    emetteurs: dict,
    insee_mapping: dict[str, str],
    output_path: str,
) -> int:
    try:
        f = open_txt_from_zip(zf, "SUP_SUPPORT.txt")
    except FileNotFoundError as e:
        log.error("  %s", e)
        return 0

    support_column_names = (
        "SUP_ID",
        "STA_NM_ANFR",
        "COR_NB_DG_LAT",
        "COR_NB_MN_LAT",
        "COR_NB_SC_LAT",
        "COR_CD_NS_LAT",
        "COR_NB_DG_LON",
        "COR_NB_MN_LON",
        "COR_NB_SC_LON",
        "COR_CD_EW_LON",
        "NAT_ID",
        "TPO_ID",
        "SUP_NM_HAUT",
        "ADR_LB_LIEU",
        "ADR_LB_ADD1",
        "ADR_LB_ADD2",
        "ADR_LB_ADD3",
        "COM_CD_INSEE",
        "ADR_NM_CP",
    )

    count = 0
    skipped = 0

    # Compression rapide : le snapshot reste gzipé, mais ne consomme pas
    # plusieurs minutes de CPU sur une machine peu puissante.
    with gzip.open(output_path, "wt", encoding="utf-8", compresslevel=1) as f_out:
        reader, columns = csv_rows_with_columns(f)
        output_columns = {name: columns.get(name) for name in support_column_names}
        for row in reader:
            sup_id = csv_cell(row, output_columns["SUP_ID"]).strip()
            sta    = csv_cell(row, output_columns["STA_NM_ANFR"]).strip()

            if not sta:
                skipped += 1
                continue

            lat = dms_to_decimal(
                csv_cell(row, output_columns["COR_NB_DG_LAT"]),
                csv_cell(row, output_columns["COR_NB_MN_LAT"]),
                csv_cell(row, output_columns["COR_NB_SC_LAT"]),
                csv_cell(row, output_columns["COR_CD_NS_LAT"], "N"),
            )
            lon = dms_to_decimal(
                csv_cell(row, output_columns["COR_NB_DG_LON"]),
                csv_cell(row, output_columns["COR_NB_MN_LON"]),
                csv_cell(row, output_columns["COR_NB_SC_LON"]),
                csv_cell(row, output_columns["COR_CD_EW_LON"], "E"),
            )

            nat_id  = csv_cell(row, output_columns["NAT_ID"]).strip()
            tpo_id  = csv_cell(row, output_columns["TPO_ID"]).strip()
            haut_r  = csv_cell(row, output_columns["SUP_NM_HAUT"]).strip()

            # Jointure station
            station_info = stations.get(sta, {})

            # Antennes de ce support via l'index sup_id, filtrées par sta
            # (un support peut heberger plusieurs stations distinctes)
            ant_keys = antennes_by_sup.get(sup_id, [])
            antennes_enrichies = []
            for key in ant_keys:
                if key[0] != sta:
                    continue
                ant = antennes_by_key[key]
                aer_id = ant["aer_id"]
                ems = emetteurs.get((sta, aer_id), [])
                antennes_enrichies.append({
                    **ant,
                    "emetteurs": [emetteur_snapshot(emr) for emr in ems],
                })

            obj = {
                "sta_nm_anfr": sta,
                "sup_id":      sup_id or None,
                "lat":         lat,
                "lon":         lon,
                "nature":      refs["natures"].get(nat_id, nat_id or None),
                "hauteur":     float(haut_r.replace(",", ".")) if haut_r else None,
                "proprietaire": refs["proprietaires"].get(tpo_id, tpo_id or None),
                "lieu":        csv_cell(row, output_columns["ADR_LB_LIEU"]).strip() or None,
                "adresse":     " ".join(filter(None, [
                                   csv_cell(row, output_columns["ADR_LB_ADD1"]).strip(),
                                   csv_cell(row, output_columns["ADR_LB_ADD2"]).strip(),
                                   csv_cell(row, output_columns["ADR_LB_ADD3"]).strip(),
                               ])) or None,
                "code_postal": convert_insee_address(
                    csv_cell(row, output_columns["COM_CD_INSEE"]),
                    csv_cell(row, output_columns["ADR_NM_CP"]),
                    insee_mapping,
                ),
                "insee":       csv_cell(row, output_columns["COM_CD_INSEE"]).strip() or None,
                **station_info,
                "antennes":    antennes_enrichies,
            }

            f_out.write(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n")
            count += 1
            if count % 50_000 == 0:
                log.info("    ... %d supports écrits", count)

    log.info("  SUP_SUPPORT  : %d écrits, %d ignorés", count, skipped)
    return count


# ---------------------------------------------------------------------------
# Traitement d'un mois
# ---------------------------------------------------------------------------

def process_mois(
    mois: str,
    data_dir: str,
    ref_dir: str,
    output_path: str,
    insee_mapping: dict[str, str],
):
    log.info("=== Traitement mois %s ===", mois)

    # Trouver les zips
    data_zip = find_zip(data_dir, mois, "data")
    ref_zip  = find_zip(ref_dir,  mois, "ref")

    if not data_zip:
        log.error("Zip DATA introuvable pour %s dans %s", mois, data_dir)
        return False
    if not ref_zip:
        log.error("Zip REF introuvable pour %s dans %s", mois, ref_dir)
        return False

    log.info("DATA : %s", os.path.basename(data_zip))
    log.info("REF  : %s", os.path.basename(ref_zip))

    # REF (zip séparé, petit)
    refs = load_refs(ref_zip)

    # DATA : on ouvre le zip une seule fois et on charge tout dans l'ordre optimal
    log.info("Chargement DATA depuis : %s", os.path.basename(data_zip))
    with zipfile.ZipFile(data_zip, "r") as zf:
        phase_started = datetime.now()
        stations = load_stations(zf, refs)
        log.info("  Temps SUP_STATION : %.1f s", (datetime.now() - phase_started).total_seconds())

        phase_started = datetime.now()
        bandes   = load_bandes(zf)
        log.info("  Temps SUP_BANDE   : %.1f s", (datetime.now() - phase_started).total_seconds())

        phase_started = datetime.now()
        emetteurs = load_emetteurs(zf, bandes)   # vide bandes après fusion
        log.info("  Temps SUP_EMETTEUR : %.1f s", (datetime.now() - phase_started).total_seconds())

        phase_started = datetime.now()
        antennes_by_key, antennes_by_sup = load_antennes(zf, refs)
        log.info("  Temps SUP_ANTENNE : %.1f s", (datetime.now() - phase_started).total_seconds())

        phase_started = datetime.now()
        log.info("Stream SUP_SUPPORT → %s", output_path)
        count = stream_supports(
            zf, refs, stations,
            antennes_by_key, antennes_by_sup,
            emetteurs, insee_mapping, output_path,
        )
        log.info("  Temps SUP_SUPPORT : %.1f s", (datetime.now() - phase_started).total_seconds())

    size_mb = os.path.getsize(output_path) / 1_048_576
    log.info("→ %s : %.1f Mo (%d enregistrements)", output_path, size_mb, count)
    return count > 0


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Prétraitement ANFR mensuel")
    parser.add_argument("--data", required=True,
                        help="Répertoire contenant les zips DATA (ex: 20260430-export-etalab-data.zip)")
    parser.add_argument("--ref",  required=True,
                        help="Répertoire contenant les zips REF  (ex: 20260430-export-etalab-ref.zip)")
    parser.add_argument("--mois", required=True, nargs="+",
                        help="Un ou plusieurs mois au format YYYYMM (ex: 202604 202605)")
    parser.add_argument("--outdir", default=".",
                        help="Répertoire de sortie des snapshots (défaut: répertoire courant)")
    parser.add_argument("--force", action="store_true",
                        help="Recalcule même si le snapshot existe déjà")
    parser.add_argument("--insee", type=Path, default=DEFAULT_INSEE_PATH,
                        help="CSV INSEE (défaut : référentiel partagé avec anfr_hebdo)")
    args = parser.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    insee_mapping = load_insee_mapping(args.insee)
    t_global = datetime.now()

    failed_months = []
    for mois in args.mois:
        if len(mois) != 6 or not mois.isdigit():
            log.error("Format de mois invalide : %s (attendu YYYYMM)", mois)
            failed_months.append(mois)
            continue

        output_path = os.path.join(args.outdir, f"snapshot_{mois}.jsonl.gz")

        if os.path.exists(output_path) and not args.force:
            log.info("Snapshot %s déjà présent, ignoré (--force pour recalculer)", output_path)
            continue

        t0 = datetime.now()
        ok = process_mois(mois, args.data, args.ref, output_path, insee_mapping)
        elapsed = (datetime.now() - t0).total_seconds()
        if ok:
            log.info("Mois %s traité en %.1f s\n", mois, elapsed)
        else:
            log.error("Échec pour le mois %s\n", mois)
            failed_months.append(mois)

    log.info("=== Total : %.1f s ===", (datetime.now() - t_global).total_seconds())
    if failed_months:
        raise SystemExit(f"Échec du prétraitement des mois : {', '.join(failed_months)}")


if __name__ == "__main__":
    main()
