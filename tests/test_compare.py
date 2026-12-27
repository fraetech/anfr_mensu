import gzip
import json
import tempfile
import unittest
from pathlib import Path

import compare


class EmitterActivationTests(unittest.TestCase):
    def test_identical_emitters_are_ignored(self):
        emitter = {
            "emr_id": "123",
            "systeme": "LTE 800",
            "date_service": None,
            "bandes": [{"f_debut": 791.0, "f_fin": 801.0, "unite": "M"}],
        }

        self.assertIsNone(compare.diff_emetteur(emitter, emitter.copy()))

    def test_activation_includes_current_frequency_bands(self):
        bands = [
            {"f_debut": 791.0, "f_fin": 801.0, "unite": "M"},
            {"f_debut": 832.0, "f_fin": 842.0, "unite": "M"},
        ]
        old = {
            "emr_id": "123",
            "systeme": "LTE 800",
            "date_service": None,
            "bandes": bands,
        }
        new = {**old, "date_service": "2026-11-30"}

        activation = compare.diff_emetteur(old, new)

        self.assertEqual(activation["on"], "2026-11-30")
        self.assertEqual(
            activation["ban"],
            [{"fd": 791.0, "ff": 801.0, "u": "M"}, {"fd": 832.0, "ff": 842.0, "u": "M"}],
        )
        self.assertNotIn("ban+", activation)

    def test_streamed_snapshot_comparison_preserves_activation_details(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            old_path = root / "old.jsonl.gz"
            new_path = root / "new.jsonl.gz"
            band = {"f_debut": 791.0, "f_fin": 801.0, "unite": "M"}

            def station(sta_id, service_date):
                return {
                    "sta_nm_anfr": sta_id,
                    "sup_id": "123",
                    "lat": 46.0,
                    "lon": 4.0,
                    "nature": "Pylône",
                    "antennes": [
                        {
                            "aer_id": "456",
                            "type_antenne": "Panneau",
                            "azimut": 120,
                            "emetteurs": [
                                {
                                    "emr_id": "789",
                                    "systeme": "LTE 800",
                                    "date_service": service_date,
                                    "bandes": [band],
                                }
                            ],
                        }
                    ],
                }

            def write_snapshot(path, records):
                with gzip.open(path, "wt", encoding="utf-8") as file:
                    for record in records:
                        file.write(json.dumps(record) + "\n")

            write_snapshot(
                old_path,
                [station("ACTIVATED", None), station("REMOVED", None)],
            )
            write_snapshot(
                new_path,
                [station("ACTIVATED", "2026-11-30"), station("ADDED", None)],
            )

            pairs = {
                sta_id: (old, new)
                for sta_id, old, new in compare.iter_snapshot_pairs(
                    str(old_path), str(new_path), temporary_directory
                )
            }
            old_snapshot = compare.read_snapshot(str(old_path))
            new_snapshot = compare.read_snapshot(str(new_path))

        old, new = pairs["ACTIVATED"]
        activation = compare.diff_station(old, new)
        self.assertEqual(activation["act"], ["ALL"])
        self.assertEqual(
            activation["ant~"][0]["emr~"][0]["ban"],
            [{"fd": 791.0, "ff": 801.0, "u": "M"}],
        )
        self.assertIsNone(pairs["REMOVED"][1])
        self.assertIsNone(pairs["ADDED"][0])
        expected_modifications = {
            sta_id: diff
            for sta_id in old_snapshot.keys() & new_snapshot.keys()
            if (diff := compare.diff_station(old_snapshot[sta_id], new_snapshot[sta_id]))
        }
        streamed_modifications = {
            sta_id: diff
            for sta_id, (old, new) in pairs.items()
            if old is not None and new is not None
            if (diff := compare.diff_station(old, new))
        }
        self.assertEqual(streamed_modifications, expected_modifications)


if __name__ == "__main__":
    unittest.main()
