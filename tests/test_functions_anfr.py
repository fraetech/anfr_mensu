import hashlib
import tempfile
import unittest
import zipfile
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


if __name__ == "__main__":
    unittest.main()
