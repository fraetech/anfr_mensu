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
STATE_PATH = functions_anfr.PROCESSED_UPDATE_STATE_PATH

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def main() -> None:
    resources = functions_anfr.fetch_resources()
    old_month, new_month = functions_anfr.select_periods(resources)
    state = functions_anfr.load_processed_update(STATE_PATH)
    state_matches = functions_anfr.processed_update_matches(
        state,
        resources,
        old_month,
        new_month,
    )
    same_processed_pair = (
        state is not None
        and state.get("old_month") == old_month
        and state.get("new_month") == new_month
    )
    source_metadata_changed = same_processed_pair and not state_matches
    changed_archives = []
    for month in (old_month, new_month):
        for kind, directory in (("data", DATA_DIR), ("ref", REF_DIR)):
            resource = resources[month][kind]
            archive = directory / resource.filename
            if archive.is_file() and not functions_anfr.resource_matches_file(archive, resource):
                changed_archives.append(resource)

    if state_matches and not changed_archives:
        log.info("Mise à jour %s → %s déjà publiée.", old_month, new_month)
        functions_anfr.purge_expired_artifacts(
            DATA_DIR,
            REF_DIR,
            SNAPSHOT_DIR,
            DIFF_DIR,
        )
        return

    snapshot = SNAPSHOT_DIR / f"snapshot_{new_month}.jsonl.gz"
    diff = DIFF_DIR / f"diff_{old_month}_{new_month}.json.gz"
    if (
        snapshot.is_file()
        and diff.is_file()
        and not changed_archives
        and not source_metadata_changed
    ):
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
        functions_anfr.save_processed_update(
            resources,
            old_month,
            new_month,
            state_path=STATE_PATH,
        )
        functions_anfr.purge_expired_artifacts(
            DATA_DIR,
            REF_DIR,
            SNAPSHOT_DIR,
            DIFF_DIR,
        )
        return

    if changed_archives:
        filenames = ", ".join(resource.filename for resource in changed_archives)
        log.info("Archive ANFR modifiée détectée : %s", filenames)
    elif source_metadata_changed:
        log.info("Métadonnées ANFR modifiées détectées pour %s → %s.", old_month, new_month)
    else:
        log.info("Nouvelle mise à jour ANFR détectée : %s", new_month)
    command = [
        sys.executable,
        str(APP_DIR / "core.py"),
        "--new-month",
        new_month,
    ]
    if changed_archives or source_metadata_changed:
        command.append("--force")
    subprocess.run(
        command,
        cwd=APP_DIR,
        check=True,
        timeout=3600,
    )


def report_detection_error(exc: Exception) -> None:
    log.error("Échec du contrôle de mise à jour : %s", exc)
    if isinstance(exc, subprocess.TimeoutExpired):
        functions_anfr.send_sms("Erreur : temps d'exécution dépassé.", "FATAL")
        return
    if isinstance(exc, subprocess.CalledProcessError):
        command = exc.cmd if isinstance(exc.cmd, (list, tuple)) else (exc.cmd,)
        scripts = [
            Path(str(part)).name
            for part in command
            if str(part).endswith(".py")
        ]
        if "core.py" in scripts:
            log.info("L'échec de core.py a déjà été signalé par le pipeline.")
            return
        script = scripts[-1] if scripts else "sous-processus"
        functions_anfr.send_sms(
            f"Échec de {script} (code {exc.returncode}).",
            "FATAL",
        )
        return
    message = str(exc)
    if functions_anfr.is_anfr_network_error(message):
        log.warning("Erreur de connexion à ANFR détectée ; SMS d'erreur non envoyé.")
        return
    functions_anfr.send_sms(f"Erreur contrôle mensuel : {message}", "FATAL")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Détecter et publier les mises à jour ANFR.")
    parser.parse_args()
    try:
        main()
    except Exception as exc:
        report_detection_error(exc)
        raise SystemExit(1) from exc
