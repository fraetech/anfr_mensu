import hashlib
import os
import tempfile
import unittest
import zipfile
from datetime import datetime
from pathlib import Path

import functions_anfr
import pretrait


class ParseResourcesTests(unittest.TestCase):
    def setUp(self):
        self.resources = [
            {
                "url": (
                    "https://static.data.gouv.fr/resources/anfr/"
                    "20261031-export-etalab-data.zip"
                ),
                "created_at": "2026-11-06T08:30:07+00:00",
            },
            {
                "url": (
                    "https://static.data.gouv.fr/resources/anfr/"
                    "20261031-export-etalab-ref.zip"
                ),
                "created_at": "2026-11-06T08:30:15+00:00",
            },
            {
                "url": (
                    "https://static.data.gouv.fr/resources/anfr/"
                    "20261130-export-etalab-data.zip"
                ),
                "created_at": "2026-12-06T08:30:07+00:00",
            },
            {
                "url": (
                    "https://static.data.gouv.fr/resources/anfr/"
                    "20261130-export-etalab-ref.zip"
                ),
                "created_at": "2026-12-06T08:30:15+00:00",
            },
            {"url": "https://static.data.gouv.fr/resources/anfr/notice.pdf"},
        ]

    def test_selects_latest_two_complete_months(self):
        resources = functions_anfr.parse_resources(self.resources)

        self.assertEqual(functions_anfr.select_periods(resources), ("202610", "202611"))

    def test_selects_explicit_end_month(self):
        resources = functions_anfr.parse_resources(self.resources)

        self.assertEqual(
            functions_anfr.select_periods(resources, "202611"),
            ("202610", "202611"),
        )

    def test_requires_two_complete_months(self):
        resources = functions_anfr.parse_resources(self.resources[:2])

        with self.assertRaisesRegex(ValueError, "au moins deux mois"):
            functions_anfr.select_periods(resources)

    def test_rejects_archive_url_outside_data_gouv(self):
        resources = [
            {
                "url": "https://example.org/20261130-export-etalab-data.zip",
                "created_at": "2026-12-06T08:30:07+00:00",
            }
        ]

        with self.assertRaisesRegex(ValueError, "non autorisée"):
            functions_anfr.parse_resources(resources)

    def test_resource_integrity_detects_a_changed_archive(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            archive = Path(temporary_directory) / "20261130-export-etalab-data.zip"
            with zipfile.ZipFile(archive, "w") as zip_file:
                zip_file.writestr("payload.txt", "ANFR")
            content = archive.read_bytes()
            resource = functions_anfr.ExportResource(
                month="202611",
                kind="data",
                filename=archive.name,
                url="https://static.data.gouv.fr/example.zip",
                checksum_type="sha256",
                checksum_value=hashlib.sha256(content).hexdigest(),
                filesize=len(content),
            )

            self.assertTrue(functions_anfr.resource_matches_file(archive, resource))
            archive.write_bytes(b"not the original zip")
            self.assertFalse(functions_anfr.resource_matches_file(archive, resource))


class LocalArchiveTests(unittest.TestCase):
    def test_find_zip_uses_latest_archive_for_a_month(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            for name in (
                "20261015-export-etalab-data.zip",
                "20261031-export-etalab-data.zip",
            ):
                (Path(temporary_directory) / name).touch()

            latest_archive = pretrait.find_zip(temporary_directory, "202610", "data")

            self.assertIsNotNone(latest_archive)
            assert latest_archive is not None
            self.assertEqual(Path(latest_archive).name, "20261031-export-etalab-data.zip")


class ArchivePurgeTests(unittest.TestCase):
    def test_purges_old_archives_snapshots_and_diffs_by_file_age(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            data_dir = root / "data"
            ref_dir = root / "ref"
            snapshot_dir = root / "snapshots"
            diff_dir = root / "diff"
            data_dir.mkdir()
            ref_dir.mkdir()
            snapshot_dir.mkdir()
            diff_dir.mkdir()
            now = datetime(2026, 12, 27, 12)
            cutoff = datetime(2026, 9, 27, 12).timestamp()
            expired = data_dir / "20260926-export-etalab-data.zip"
            expired_ref = ref_dir / "20260927-export-etalab-ref.zip"
            expired_snapshot = snapshot_dir / "snapshot_202609.jsonl.gz"
            expired_diff = diff_dir / "diff_202608_202609.json.gz"
            partial = data_dir / ".20260926-export-etalab-data.zip.abcd.part"
            recent = data_dir / "20260928-export-etalab-data.zip"
            unrelated = data_dir / "notes.zip"
            published_latest = diff_dir / "diff.json"
            for path in (
                expired,
                expired_ref,
                expired_snapshot,
                expired_diff,
                partial,
                recent,
                unrelated,
                published_latest,
            ):
                path.touch()
            for path in (
                expired,
                expired_ref,
                expired_snapshot,
                expired_diff,
                partial,
                published_latest,
            ):
                os.utime(path, (cutoff - 1, cutoff - 1))
            os.utime(recent, (now.timestamp(), now.timestamp()))

            removed = functions_anfr.purge_expired_artifacts(
                data_dir,
                ref_dir,
                snapshot_dir,
                diff_dir,
                now=now,
            )

            self.assertEqual(
                set(removed),
                {
                    expired,
                    expired_ref,
                    expired_snapshot,
                    expired_diff,
                    partial,
                    published_latest,
                },
            )
            for path in removed:
                self.assertFalse(path.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(unrelated.exists())


class ProcessedUpdateStateTests(unittest.TestCase):
    def test_saved_state_tracks_source_metadata_for_the_processed_pair(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            resources = {
                month: {
                    kind: functions_anfr.ExportResource(
                        month=month,
                        kind=kind,
                        filename=f"{month}30-export-etalab-{kind}.zip",
                        url=f"https://static.data.gouv.fr/{month}-{kind}.zip",
                        created_at="2026-12-01T00:00:00+00:00",
                    )
                    for kind in ("data", "ref")
                }
                for month in ("202610", "202611")
            }
            state_path = root / "state.json"

            functions_anfr.save_processed_update(
                resources,
                "202610",
                "202611",
                state_path=state_path,
            )
            state = functions_anfr.load_processed_update(state_path)

            self.assertTrue(
                functions_anfr.processed_update_matches(
                    state, resources, "202610", "202611"
                )
            )
            changed_resources = {
                **resources,
                "202611": {
                    **resources["202611"],
                    "data": functions_anfr.ExportResource(
                        month="202611",
                        kind="data",
                        filename="20261130-export-etalab-data.zip",
                        url="https://static.data.gouv.fr/updated-data.zip",
                        created_at="2026-12-02T00:00:00+00:00",
                    ),
                },
            }
            self.assertFalse(
                functions_anfr.processed_update_matches(
                    state, changed_resources, "202610", "202611"
                )
            )


if __name__ == "__main__":
    unittest.main()
