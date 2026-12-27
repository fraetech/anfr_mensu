#!/usr/bin/env python3
"""Accès aux exports mensuels ANFR publiés sur data.gouv.fr."""

import calendar
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

APP_DIR = Path(__file__).resolve().parent
DATASET_API_URL = (
    "https://www.data.gouv.fr/api/1/datasets/"
    "donnees-sur-les-installations-radioelectriques-de-plus-de-5-watts-1/"
)
RESOURCE_PATTERN = re.compile(
    r"^(?P<date>\d{8})-export-etalab-(?P<kind>data|ref)\.zip$"
)
ALLOWED_RESOURCE_HOSTS = {"static.data.gouv.fr", "www.data.gouv.fr"}
SMS_SCRIPT = APP_DIR.parent / "dim_brest" / "sms.py"
PROCESSED_UPDATE_STATE_PATH = APP_DIR / ".anfr_mensu_state.json"
SNAPSHOT_PATTERN = re.compile(r"^snapshot_(?P<month>\d{6})\.jsonl\.gz$")
DIFF_PATTERN = re.compile(r"^diff_(?P<old>\d{6})_(?P<new>\d{6})\.json\.gz$")
PARTIAL_ARCHIVE_PATTERN = re.compile(
    r"^\.(?P<date>\d{8})-export-etalab-(?P<kind>data|ref)\.zip\..+\.part$"
)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExportResource:
    month: str
    kind: str
    filename: str
    url: str
    checksum_type: str | None = None
    checksum_value: str | None = None
    filesize: int | None = None
    created_at: str = ""


def parse_resources(resources: list[dict]) -> dict[str, dict[str, ExportResource]]:
    """Indexe les ressources DATA et REF par mois à partir du JSON data.gouv."""
    indexed: dict[str, dict[str, ExportResource]] = {}
    for resource in resources:
        url = resource.get("url")
        if not isinstance(url, str):
            continue

        parsed_url = urlsplit(url)
        filename = unquote(Path(parsed_url.path).name)
        match = RESOURCE_PATTERN.fullmatch(filename)
        if not match:
            continue
        if parsed_url.scheme != "https" or parsed_url.hostname not in ALLOWED_RESOURCE_HOSTS:
            raise ValueError(f"URL d'archive non autorisée : {url}")

        export_date = match.group("date")
        datetime.strptime(export_date, "%Y%m%d")
        month = export_date[:6]
        checksum = resource.get("checksum") or {}
        if not isinstance(checksum, dict):
            checksum = {}
        candidate = ExportResource(
            month=month,
            kind=match.group("kind"),
            filename=filename,
            url=url,
            checksum_type=checksum.get("type"),
            checksum_value=checksum.get("value"),
            filesize=resource.get("filesize"),
            created_at=resource.get("created_at", ""),
        )
        current = indexed.setdefault(month, {}).get(candidate.kind)
        if current is None or (candidate.created_at, candidate.filename) > (
            current.created_at,
            current.filename,
        ):
            indexed[month][candidate.kind] = candidate
    return indexed


def fetch_resources(api_url: str = DATASET_API_URL) -> dict[str, dict[str, ExportResource]]:
    """Récupère la liste des ZIP publiés sur la fiche officielle du jeu de données."""
    request = urllib.request.Request(
        api_url,
        headers={"User-Agent": "anfr-mensu/1.0"},
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        payload = json.load(response)

    resources = payload.get("resources")
    if not isinstance(resources, list):
        raise ValueError("La réponse data.gouv.fr ne contient pas la liste des ressources.")
    indexed = parse_resources(resources)
    if not any({"data", "ref"} <= set(month_resources) for month_resources in indexed.values()):
        raise ValueError("Aucune paire d'archives ANFR DATA/REF trouvée sur data.gouv.fr.")
    return indexed


def complete_months(resources: dict[str, dict[str, ExportResource]]) -> list[str]:
    """Retourne, dans l'ordre chronologique, les mois disposant des deux archives."""
    return sorted(
        month
        for month, month_resources in resources.items()
        if {"data", "ref"} <= set(month_resources)
    )


def select_periods(
    resources: dict[str, dict[str, ExportResource]],
    new_month: str | None = None,
) -> tuple[str, str]:
    """Sélectionne le dernier mois et le mois complet qui le précède."""
    months = complete_months(resources)
    if new_month is not None:
        datetime.strptime(new_month, "%Y%m")
        if new_month not in months:
            raise ValueError(f"Aucune paire d'archives DATA/REF disponible pour {new_month}.")
        index = months.index(new_month)
        if index == 0:
            raise ValueError(f"Aucun mois de comparaison antérieur à {new_month}.")
        return months[index - 1], new_month

    if len(months) < 2:
        raise ValueError("Il faut au moins deux mois complets d'archives ANFR pour comparer.")
    return months[-2], months[-1]


def local_resources(data_dir: Path, ref_dir: Path) -> dict[str, dict[str, ExportResource]]:
    """Indexe les archives déjà présentes localement, sans contacter le réseau."""
    indexed: dict[str, dict[str, ExportResource]] = {}
    for directory, kind in ((data_dir, "data"), (ref_dir, "ref")):
        for path in directory.glob("*.zip"):
            match = RESOURCE_PATTERN.fullmatch(path.name)
            if not match or match.group("kind") != kind:
                continue
            month = match.group("date")[:6]
            datetime.strptime(month, "%Y%m")
            resource = ExportResource(month, kind, path.name, "")
            current = indexed.setdefault(month, {}).get(kind)
            if current is None or resource.filename > current.filename:
                indexed[month][kind] = resource
    return indexed


def resource_matches_file(path: Path, resource: ExportResource) -> bool:
    if not path.is_file():
        return False
    if resource.filesize is not None and path.stat().st_size != resource.filesize:
        return False
    checksum_type = resource.checksum_type
    checksum_value = resource.checksum_value
    if checksum_type and checksum_value:
        try:
            digest = hashlib.new(checksum_type)
        except ValueError as exc:
            raise ValueError(f"Type de checksum non pris en charge : {checksum_type}") from exc
        with path.open("rb") as file:
            for block in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest().lower() != checksum_value.lower():
            return False
    return zipfile.is_zipfile(path)


def download_resource(resource: ExportResource, directory: Path) -> Path:
    """Télécharge une archive en flux, vérifie son intégrité puis la rend disponible."""
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / resource.filename
    if resource_matches_file(destination, resource):
        log.info("Archive déjà à jour : %s", destination)
        return destination

    request = urllib.request.Request(
        resource.url,
        headers={"User-Agent": "anfr-mensu/1.0"},
    )
    digest = None
    checksum_value = resource.checksum_value
    if resource.checksum_type and checksum_value:
        try:
            digest = hashlib.new(resource.checksum_type)
        except ValueError as exc:
            raise ValueError(
                f"Type de checksum non pris en charge : {resource.checksum_type}"
            ) from exc

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{resource.filename}.",
        suffix=".part",
        dir=directory,
    )
    temporary_path = Path(temporary_name)
    try:
        size = 0
        with os.fdopen(descriptor, "wb") as output:
            with urllib.request.urlopen(request, timeout=180) as response:
                while block := response.read(1024 * 1024):
                    output.write(block)
                    size += len(block)
                    if digest is not None:
                        digest.update(block)

        if resource.filesize is not None and size != resource.filesize:
            raise ValueError(
                f"Taille incorrecte pour {resource.filename} : "
                f"{size} octets reçus, {resource.filesize} attendus."
            )
        if digest is not None and checksum_value is not None:
            if digest.hexdigest().lower() != checksum_value.lower():
                raise ValueError(f"Checksum invalide pour {resource.filename}.")
        if not zipfile.is_zipfile(temporary_path):
            raise ValueError(f"Le fichier téléchargé n'est pas un ZIP valide : {resource.filename}.")

        os.replace(temporary_path, destination)
        log.info("Archive téléchargée : %s (%d octets)", destination, size)
        return destination
    finally:
        temporary_path.unlink(missing_ok=True)


def purge_expired_artifacts(
    data_dir: Path,
    ref_dir: Path,
    snapshot_dir: Path,
    diff_dir: Path,
    now: datetime | None = None,
) -> list[Path]:
    """Purge les archives locales et les résultats générés âgés d'au moins trois mois."""
    current_time = now or datetime.now()
    cutoff_month_index = current_time.year * 12 + current_time.month - 1 - 3
    cutoff_year, cutoff_month_index = divmod(cutoff_month_index, 12)
    cutoff_month = cutoff_month_index + 1
    cutoff_day = min(
        current_time.day,
        calendar.monthrange(cutoff_year, cutoff_month)[1],
    )
    cutoff = current_time.replace(
        year=cutoff_year,
        month=cutoff_month,
        day=cutoff_day,
    )
    candidates: set[Path] = set()

    for directory, expected_kind in ((data_dir, "data"), (ref_dir, "ref")):
        for path in directory.glob("*.zip"):
            match = RESOURCE_PATTERN.fullmatch(path.name)
            if match and match.group("kind") == expected_kind and path.is_file():
                candidates.add(path)
        for path in directory.glob(".*.part"):
            match = PARTIAL_ARCHIVE_PATTERN.fullmatch(path.name)
            if match and match.group("kind") == expected_kind and path.is_file():
                candidates.add(path)

    for path in snapshot_dir.glob("snapshot_*.jsonl.gz"):
        if SNAPSHOT_PATTERN.fullmatch(path.name) and path.is_file():
            candidates.add(path)
    for path in diff_dir.glob("diff_*.json.gz"):
        if DIFF_PATTERN.fullmatch(path.name) and path.is_file():
            candidates.add(path)
    latest_diff = diff_dir / "diff.json"
    if latest_diff.is_file():
        candidates.add(latest_diff)

    removed: list[Path] = []
    cutoff_timestamp = cutoff.timestamp()
    for path in candidates:
        try:
            if path.stat().st_mtime > cutoff_timestamp:
                continue
            path.unlink()
        except OSError as exc:
            log.error("Impossible de purger le fichier local %s : %s", path, exc)
            continue
        removed.append(path)
        log.info("Fichier local ancien supprimé : %s", path)

    return removed


def _processed_update_record(
    resources: dict[str, dict[str, ExportResource]],
    old_month: str,
    new_month: str,
) -> dict:
    resource_fields = (
        "filename",
        "url",
        "checksum_type",
        "checksum_value",
        "filesize",
        "created_at",
    )
    return {
        "version": 1,
        "old_month": old_month,
        "new_month": new_month,
        "resources": {
            month: {
                kind: {
                    field: getattr(resources[month][kind], field)
                    for field in resource_fields
                }
                for kind in ("data", "ref")
            }
            for month in (old_month, new_month)
        },
    }


def load_processed_update(state_path: Path = PROCESSED_UPDATE_STATE_PATH) -> dict | None:
    if not state_path.is_file():
        return None
    with state_path.open(encoding="utf-8") as state_file:
        state = json.load(state_file)
    if not isinstance(state, dict) or state.get("version") != 1:
        raise ValueError(f"État local de mise à jour invalide : {state_path}")
    return state


def processed_update_matches(
    state: dict | None,
    resources: dict[str, dict[str, ExportResource]],
    old_month: str,
    new_month: str,
) -> bool:
    return state == _processed_update_record(resources, old_month, new_month)


def save_processed_update(
    resources: dict[str, dict[str, ExportResource]],
    old_month: str,
    new_month: str,
    state_path: Path = PROCESSED_UPDATE_STATE_PATH,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{state_path.name}.",
        suffix=".tmp",
        dir=state_path.parent,
        text=True,
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as state_file:
            json.dump(
                _processed_update_record(resources, old_month, new_month),
                state_file,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            state_file.write("\n")
        os.replace(temporary_name, state_path)
    finally:
        Path(temporary_name).unlink(missing_ok=True)


def send_sms(message: str, level: str = "INFO") -> None:
    """Transmet un SMS par le même relais que le projet anfr_hebdo."""
    try:
        subprocess.run(
            [
                sys.executable,
                str(SMS_SCRIPT),
                f"MAJ_ANFR_MENSU - {level} - {message}",
            ],
            cwd=SMS_SCRIPT.parent,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        log.error("Échec de l'envoi du SMS : %s", exc)


def is_anfr_network_error(message: str) -> bool:
    markers = (
        "443",
        "500",
        "read timed out",
        "service unavailable",
        "httpsconnectionpool",
    )
    lowered_message = message.lower()
    return any(marker in lowered_message for marker in markers)
