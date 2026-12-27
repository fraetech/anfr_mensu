#!/usr/bin/env python3
"""Met à jour l'index des cartes mensuelles publié par le site."""

import argparse
import csv
import logging
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TypedDict

APP_DIR = Path(__file__).resolve().parent
SITE_DIR = APP_DIR.parent / "fraetech.github.io"
HISTORY_PATH = SITE_DIR / "files" / "history_mensu.csv"
MONTHS_FR = (
    "janvier", "février", "mars", "avril", "mai", "juin",
    "juillet", "août", "septembre", "octobre", "novembre", "décembre",
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


class HistoryRow(TypedDict):
    label: str
    path: str


def history_entry(old_month: str, new_month: str) -> HistoryRow:
    date = datetime.strptime(new_month, "%Y%m")
    datetime.strptime(old_month, "%Y%m")
    return {
        "label": f"{MONTHS_FR[date.month - 1].capitalize()} - {date.year}",
        "path": f"diff_{old_month}_{new_month}.json",
    }


def update_history(history_path: Path, old_month: str, new_month: str) -> None:
    entry = history_entry(old_month, new_month)
    rows: list[HistoryRow] = []
    if history_path.is_file():
        with history_path.open(mode="r", encoding="utf-8", newline="") as file:
            rows = [
                {"label": row.get("label") or "", "path": row.get("path") or ""}
                for row in csv.DictReader(file)
                if row.get("path") != entry["path"]
            ]
    rows.append(entry)
    rows.sort(key=lambda row: row["path"])

    history_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{history_path.name}.",
        suffix=".tmp",
        dir=history_path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as file:
            writer = csv.writer(file, lineterminator="\n")
            writer.writerow(("label", "path"))
            writer.writerows((row["label"], row["path"]) for row in rows)
        os.replace(temporary_name, history_path)
    finally:
        Path(temporary_name).unlink(missing_ok=True)
    log.info("Historique mensuel mis à jour : %s", history_path)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Mettre à jour l'historique des cartes mensuelles.")
    parser.add_argument("old_month", help="Mois précédent (YYYYMM).")
    parser.add_argument("new_month", help="Mois traité (YYYYMM).")
    args = parser.parse_args()
    try:
        update_history(HISTORY_PATH, args.old_month, args.new_month)
    except (OSError, ValueError) as exc:
        log.error("Échec de la mise à jour de l'historique : %s", exc)
        raise SystemExit(1) from exc
