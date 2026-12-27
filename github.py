#!/usr/bin/env python3
"""Publie le diff mensuel et son historique sur le site GitHub Pages."""

import argparse
import gzip
import logging
import os
import shutil
import subprocess
import tempfile
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SITE_DIR = APP_DIR.parent / "fraetech.github.io"
DIFF_DIR = APP_DIR / "diff"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger(__name__)


def decompress_diff(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    try:
        with os.fdopen(descriptor, "wb") as output:
            with gzip.open(source, "rb") as compressed:
                shutil.copyfileobj(compressed, output)
        os.replace(temporary_name, destination)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def publish_diff(old_month: str, new_month: str, diff_dir: Path, site_dir: Path) -> list[Path]:
    datetime.strptime(old_month, "%Y%m")
    datetime.strptime(new_month, "%Y%m")
    source = diff_dir / f"diff_{old_month}_{new_month}.json.gz"
    if not source.is_file():
        raise FileNotFoundError(f"Diff mensuel introuvable : {source}")
    mensu_dir = site_dir / "mensu"
    archive = mensu_dir / f"diff_{old_month}_{new_month}.json"
    current = mensu_dir / "diff.json"

    decompress_diff(source, archive)
    decompress_diff(source, current)
    log.info("Diff publié : %s et %s", archive, current)
    return [
        archive,
        current,
        site_dir / "files" / "history_mensu.csv",
        site_dir / "mensu" / "historique.html",
    ]


def run_git(repo_dir: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo_dir), *args], check=check)


def commit_and_push(repo_dir: Path, paths: list[Path], old_month: str, new_month: str) -> None:
    if not (repo_dir / ".git").exists():
        raise FileNotFoundError(f"Dépôt du site introuvable : {repo_dir}")

    staged = run_git(repo_dir, "diff", "--cached", "--quiet", check=False)
    if staged.returncode not in (0, 1):
        raise subprocess.CalledProcessError(staged.returncode, staged.args)
    if staged.returncode == 1:
        raise RuntimeError("Le dépôt du site contient déjà des changements staged.")

    relative_paths = [str(path.relative_to(repo_dir)) for path in paths]
    run_git(repo_dir, "add", "--", *relative_paths)
    changes = run_git(repo_dir, "diff", "--cached", "--quiet", check=False)
    if changes.returncode == 1:
        run_git(
            repo_dir,
            "commit",
            "-m",
            f"Mise à jour mensuelle ANFR {old_month} → {new_month}",
        )
    elif changes.returncode != 0:
        raise subprocess.CalledProcessError(changes.returncode, changes.args)
    else:
        log.info("Aucun changement à committer sur le site.")

    run_git(repo_dir, "push")
    log.info("Publication GitHub Pages terminée.")


def main(old_month: str, new_month: str) -> None:
    published_paths = publish_diff(old_month, new_month, DIFF_DIR, SITE_DIR)
    commit_and_push(SITE_DIR, published_paths, old_month, new_month)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Publier un diff mensuel sur GitHub Pages.")
    parser.add_argument("old_month", help="Mois précédent (YYYYMM).")
    parser.add_argument("new_month", help="Mois traité (YYYYMM).")
    args = parser.parse_args()
    try:
        main(args.old_month, args.new_month)
    except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
        log.error("Échec de la publication : %s", exc)
        raise SystemExit(1) from exc
