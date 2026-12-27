#!/usr/bin/env python3
"""Détecte la publication d'un nouvel export mensuel et lance le pipeline."""

import argparse
import logging
import subprocess
import sys
from pathlib import Path

import functions_anfr

APP_DIR = Path(__file__).resolve().parent
SNAPSHOT_DIR = APP_DIR
DIFF_DIR = APP_DIR / "diff"
DATA_DIR = APP_DIR / "data"
REF_DIR = APP_DIR / "ref"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def main() -> None:
    resources = functions_anfr.fetch_resources()
    old_month, new_month = functions_anfr.select_periods(resources)
    snapshot = SNAPSHOT_DIR / f"snapshot_{new_month}.jsonl.gz"
    diff = DIFF_DIR / f"diff_{old_month}_{new_month}.json.gz"

    changed_archives = []
    for month in (old_month, new_month):
        for kind, directory in (("data", DATA_DIR), ("ref", REF_DIR)):
            resource = resources[month][kind]
            archive = directory / resource.filename
            if archive.is_file() and not functions_anfr.resource_matches_file(archive, resource):
                changed_archives.append(resource)

    if snapshot.is_file() and diff.is_file() and not changed_archives:
        log.info("Données %s déjà générées ; vérification de la publication.", new_month)
        subprocess.run(
            [
                sys.executable,
                str(APP_DIR / "historique.py"),
                old_month,
                new_month,
            ],
            cwd=APP_DIR,
            check=True,
            timeout=60,
        )
        subprocess.run(
            [
                sys.executable,
                str(APP_DIR / "github.py"),
                old_month,
                new_month,
            ],
            cwd=APP_DIR,
            check=True,
            timeout=600,
        )
        return

    if changed_archives:
        filenames = ", ".join(resource.filename for resource in changed_archives)
        log.info("Archive ANFR modifiée détectée : %s", filenames)
    else:
        log.info("Nouvelle mise à jour ANFR détectée : %s", new_month)
    command = [
        sys.executable,
        str(APP_DIR / "core.py"),
        "--new-month",
        new_month,
    ]
    if changed_archives:
        command.append("--force")
    subprocess.run(
        command,
        cwd=APP_DIR,
        check=True,
        timeout=3600,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Détecter et publier les mises à jour ANFR.")
    parser.parse_args()
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        log.error("Échec du contrôle de mise à jour : %s", exc)
        raise SystemExit(1) from exc
