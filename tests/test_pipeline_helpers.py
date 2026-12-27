import csv
import gzip
import json
import tempfile
import unittest
from pathlib import Path
import zipfile

import github
import historique
import pretrait


class InseeConversionTests(unittest.TestCase):
    def test_insee_code_resolves_postcode_and_city(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            reference = Path(temporary_directory) / "cc_insee.csv"
            with reference.open("w", encoding="ISO-8859-1", newline="") as file:
                file.write(
                    "#Code_commune_INSEE;Nom_de_la_commune;Code_postal;Libellé\n"
                    "01001;L ABERGEMENT;01400;L ABERGEMENT;\n"
                    "2A004;AJACCIO;20000;AJACCIO;\n"
                )

            mapping = pretrait.load_insee_mapping(reference)

        self.assertEqual(pretrait.convert_insee_address("1001", "01400", mapping), "01400 L ABERGEMENT")
        self.assertEqual(pretrait.convert_insee_address("2A004", "20000", mapping), "20000 AJACCIO")
        self.assertEqual(pretrait.convert_insee_address("99999", "01234", mapping), "01234")

    def test_snapshot_stream_contains_enriched_postal_address(self):
        support_csv = (
            "SUP_ID;STA_NM_ANFR;COM_CD_INSEE;ADR_NM_CP\n"
            "SUP1;STA1;01001;01400\n"
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            data_zip = root / "data.zip"
            snapshot = root / "snapshot.jsonl.gz"
            with zipfile.ZipFile(data_zip, "w") as archive:
                archive.writestr("SUP_SUPPORT.txt", support_csv)
            with zipfile.ZipFile(data_zip) as archive:
                count = pretrait.stream_supports(
                    archive,
                    {"natures": {}, "proprietaires": {}},
                    {},
                    {},
                    {},
                    {},
                    {"01001": "01400 L ABERGEMENT"},
                    str(snapshot),
                )
            with gzip.open(snapshot, "rt", encoding="utf-8") as file:
                station = json.loads(file.readline())

        self.assertEqual(count, 1)
        self.assertEqual(station["code_postal"], "01400 L ABERGEMENT")


class HistoryTests(unittest.TestCase):
    def test_history_entry_is_idempotent_and_uses_map_filename(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            history_path = Path(temporary_directory) / "history_mensu.csv"
            historique.update_history(history_path, "202610", "202611")
            historique.update_history(history_path, "202610", "202611")

            with history_path.open(encoding="utf-8", newline="") as file:
                rows = list(csv.DictReader(file))

        self.assertEqual(
            rows,
            [{"label": "Novembre - 2026", "path": "diff_202610_202611.json"}],
        )


class DiffPublicationTests(unittest.TestCase):
    def test_decompresses_archive_for_latest_and_historical_map(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            diff_dir = root / "diff"
            site_dir = root / "site"
            diff_dir.mkdir()
            source = diff_dir / "diff_202610_202611.json.gz"
            contents = b'{"format":2,"old":"202610","new":"202611"}'
            with gzip.open(source, "wb") as file:
                file.write(contents)

            published = github.publish_diff("202610", "202611", diff_dir, site_dir)

            self.assertEqual((site_dir / "mensu" / "diff.json").read_bytes(), contents)
            self.assertEqual((site_dir / "mensu" / "diff_202610_202611.json").read_bytes(), contents)
            self.assertIn(site_dir / "files" / "history_mensu.csv", published)


if __name__ == "__main__":
    unittest.main()
