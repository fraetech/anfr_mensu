import csv
import gzip
import json
import tempfile
import unittest
from datetime import date
from pathlib import Path
import zipfile

import github
import historique
import pretrait


class InseeConversionTests(unittest.TestCase):
    def test_csv_cell_defaults_for_missing_columns_and_short_rows(self):
        self.assertEqual(pretrait.csv_cell(["value"], None, "missing"), "missing")
        self.assertEqual(pretrait.csv_cell(["value"], 1, "missing"), "missing")
        self.assertEqual(pretrait.csv_cell(["value"], 0, "missing"), "value")

    def test_parse_date_accepts_source_formats_and_rejects_invalid_dates(self):
        self.assertEqual(pretrait.parse_date("30/11/2026"), "2026-11-30")
        self.assertEqual(pretrait.parse_date("2026-11-30"), "2026-11-30")
        self.assertEqual(pretrait.parse_date(" 30/11/2026 "), "2026-11-30")
        self.assertEqual(pretrait.parse_date("1/2/2026"), "2026-02-01")
        self.assertEqual(
            pretrait.parse_date("15/10/0025"),
            date(25, 10, 15).strftime("%Y-%m-%d"),
        )
        self.assertIsNone(pretrait.parse_date("31/02/2026"))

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

    def test_compact_band_join_keeps_snapshot_json_shape(self):
        support_csv = (
            "SUP_ID;STA_NM_ANFR;COM_CD_INSEE;ADR_NM_CP\n"
            "SUP1;STA1;01001;01400\n"
        )
        antenna_csv = (
            "STA_NM_ANFR;AER_ID;TAE_ID;SUP_ID;AER_NB_AZIMUT;"
            "AER_NB_ALT_BAS;AER_NB_DIMENSION;AER_FG_RAYON\n"
            "STA1;AER1;TYPE1;SUP1;120;20;2,7;D\n"
        )
        emitter_csv = (
            "STA_NM_ANFR;AER_ID;EMR_ID;EMR_LB_SYSTEME;EMR_DT_SERVICE\n"
            "STA1;AER1;EMR1;LTE 800;30/11/2026\n"
        )
        band_csv = (
            "EMR_ID;BAN_NB_F_DEB;BAN_NB_F_FIN;BAN_FG_UNITE\n"
            "EMR1;791;801;M\n"
        )

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            archive_path = root / "data.zip"
            snapshot_path = root / "snapshot.jsonl.gz"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("SUP_SUPPORT.txt", support_csv)
                archive.writestr("SUP_ANTENNE.txt", antenna_csv)
                archive.writestr("SUP_EMETTEUR.txt", emitter_csv)
                archive.writestr("SUP_BANDE.txt", band_csv)

            with zipfile.ZipFile(archive_path) as archive:
                bands = pretrait.load_bandes(archive)
                emitters = pretrait.load_emetteurs(archive, bands)
                antennas_by_key, antennas_by_support = pretrait.load_antennes(
                    archive, {"types_antenne": {"TYPE1": "Panneau"}}
                )
                pretrait.stream_supports(
                    archive,
                    {"natures": {}, "proprietaires": {}},
                    {},
                    antennas_by_key,
                    antennas_by_support,
                    emitters,
                    {},
                    str(snapshot_path),
                )

            with gzip.open(snapshot_path, "rt", encoding="utf-8") as file:
                snapshot = json.loads(file.readline())

        self.assertEqual(
            snapshot["antennes"][0]["emetteurs"][0]["bandes"],
            [{"f_debut": 791.0, "f_fin": 801.0, "unite": "M"}],
        )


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
            self.assertNotIn(site_dir / "mensu" / "historique.html", published)


if __name__ == "__main__":
    unittest.main()
