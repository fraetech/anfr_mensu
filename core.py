#!/usr/bin/env python3
"""Orchestre téléchargement, génération des snapshots et comparaison mensuelle."""

import argparse
import gzip
import json
import logging
import subprocess
import sys
from pathlib import Path

import functions_anfr

APP_DIR = Path(__file__).resolve().parent
DATA_DIR = APP_DIR / "data"
REF_DIR = APP_DIR / "ref"
SNAPSHOT_DIR = APP_DIR
DIFF_DIR = APP_DIR / "diff"
STATE_PATH = functions_anfr.PROCESSED_UPDATE_STATE_PATH

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def run_stage(label: str, command: list[str]) -> None:
    log.info("%s", label)
    subprocess.run(command, cwd=APP_DIR, check=True)


def read_diff_stats(diff_path: Path) -> dict[str, int]:
    with gzip.open(diff_path, "rt", encoding="utf-8") as diff_file:
        diff = json.load(diff_file)
    stats = diff.get("stats") if isinstance(diff, dict) else None
    keys = ("add", "del", "mod")
    if not isinstance(stats, dict) or any(
        type(stats.get(key)) is not int or stats[key] < 0 for key in keys
    ):
        raise ValueError(f"Statistiques absentes ou invalides dans le diff : {diff_path}")
    return {key: stats[key] for key in keys}


def report_pipeline_error(exc: Exception) -> None:
    log.error("Échec du pipeline : %s", exc)
    message = str(exc)
    if functions_anfr.is_anfr_network_error(message):
        log.warning("Erreur de connexion à ANFR détectée ; SMS d'erreur non envoyé.")
        return
    if isinstance(exc, subprocess.CalledProcessError):
        message = f"Échec d'une étape du pipeline (code {exc.returncode})."
    functions_anfr.send_sms(f"Erreur pipeline mensuel : {message}", "FATAL")


def main(args: argparse.Namespace) -> Path:
    if args.no_download:
        resources = functions_anfr.local_resources(DATA_DIR, REF_DIR)
    else:
        resources = functions_anfr.fetch_resources()

    old_month, new_month = functions_anfr.select_periods(resources, args.new_month)
    functions_anfr.send_sms(f"Mise à jour lancée entre {old_month} et {new_month}.")

    if not args.no_download:
        for month in (old_month, new_month):
            for kind, directory in (("data", DATA_DIR), ("ref", REF_DIR)):
                functions_anfr.download_resource(resources[month][kind], directory)

    old_snapshot = SNAPSHOT_DIR / f"snapshot_{old_month}.jsonl.gz"
    new_snapshot = SNAPSHOT_DIR / f"snapshot_{new_month}.jsonl.gz"
    pretrait_command = [
        sys.executable,
        str(APP_DIR / "pretrait.py"),
        "--data",
        str(DATA_DIR),
        "--ref",
        str(REF_DIR),
        "--mois",
        old_month,
        new_month,
        "--outdir",
        str(SNAPSHOT_DIR),
    ]
    if args.force:
        pretrait_command.append("--force")
    run_stage(f"Prétraitement des mois {old_month} et {new_month}", pretrait_command)

    missing_snapshots = [path for path in (old_snapshot, new_snapshot) if not path.is_file()]
    if missing_snapshots:
        names = ", ".join(path.name for path in missing_snapshots)
        raise FileNotFoundError(f"Le prétraitement n'a pas produit les snapshots attendus : {names}")

    run_stage(
        f"Comparaison des snapshots {old_month} → {new_month}",
        [
            sys.executable,
            str(APP_DIR / "compare.py"),
            "--old",
            str(old_snapshot),
            "--new",
            str(new_snapshot),
            "--out",
            str(args.diff_dir),
        ],
    )
    diff_path = args.diff_dir / f"diff_{old_month}_{new_month}.json.gz"
    if not diff_path.is_file():
        raise FileNotFoundError(f"Le diff attendu n'a pas été produit : {diff_path}")
    log.info("Mise à jour générée : %s", diff_path)
    stats = read_diff_stats(diff_path)
    functions_anfr.send_sms(
        f"Bilan {old_month} → {new_month} : "
        f"{stats['add']} ajo, {stats['del']} supp, {stats['mod']} modif."
    )
    if not args.no_publish:
        run_stage(
            f"Ajout de {old_month} → {new_month} à l'historique",
            [
                sys.executable,
                str(APP_DIR / "historique.py"),
                old_month,
                new_month,
            ],
        )
        run_stage(
            f"Publication de la carte {old_month} → {new_month}",
            [
                sys.executable,
                str(APP_DIR / "github.py"),
                old_month,
                new_month,
            ],
        )
        functions_anfr.send_sms(f"Push GitHub réussi pour {old_month} → {new_month}.")
        functions_anfr.save_processed_update(
            resources,
            old_month,
            new_month,
            state_path=STATE_PATH,
        )
        removed_archives = functions_anfr.purge_expired_artifacts(
            DATA_DIR,
            REF_DIR,
            SNAPSHOT_DIR,
            args.diff_dir,
        )
        log.info("Purge terminée : %d archive(s) supprimée(s).", len(removed_archives))
    return diff_path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Génération d'un diff mensuel ANFR.")
    parser.add_argument(
        "--new-month",
        help="Mois de fin au format YYYYMM (par défaut : dernière paire disponible).",
    )
    parser.add_argument(
        "--no-download",
        action="store_true",
        help="Utilise uniquement les archives DATA/REF présentes dans data/ et ref/.",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Recalcule les snapshots même s'ils existent déjà.",
    )
    parser.add_argument(
        "--diff-dir",
        type=Path,
        default=DIFF_DIR,
        help="Répertoire de sortie du diff (défaut : diff/).",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="Ne met pas à jour l'historique et ne publie pas sur GitHub Pages.",
    )
    try:
        main(parser.parse_args())
    except Exception as exc:
        report_pipeline_error(exc)
        raise SystemExit(1) from exc
