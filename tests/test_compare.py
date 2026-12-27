import unittest

import compare


class EmitterActivationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
