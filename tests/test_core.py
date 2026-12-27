import gzip
import json
import subprocess
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import core
import determine_maj
import functions_anfr


class CoreNotificationTests(unittest.TestCase):
    def test_pipeline_failure_sends_fatal_sms(self):
        with patch.object(functions_anfr, "send_sms") as send_sms:
            core.report_pipeline_error(ValueError("diff invalide"))

        send_sms.assert_called_once_with(
            "Erreur pipeline mensuel : diff invalide",
            "FATAL",
        )

    def test_pipeline_suppresses_sms_for_known_anfr_network_errors(self):
        with patch.object(functions_anfr, "send_sms") as send_sms:
            core.report_pipeline_error(OSError("HTTP Error 500"))

        send_sms.assert_not_called()

    def test_detector_sends_sms_for_timeout_and_subprocess_failures(self):
        with patch.object(functions_anfr, "send_sms") as send_sms:
            determine_maj.report_detection_error(
                subprocess.TimeoutExpired(["core.py"], 3600)
            )
            determine_maj.report_detection_error(
                subprocess.CalledProcessError(
                    1,
                    ["/usr/bin/python3", "/app/github.py"],
                )
            )

        self.assertEqual(
            send_sms.call_args_list,
            [
                unittest.mock.call("Erreur : temps d'exécution dépassé.", "FATAL"),
                unittest.mock.call("Échec de github.py (code 1).", "FATAL"),
            ],
        )

    def test_detector_does_not_duplicate_core_failure_sms(self):
        with patch.object(functions_anfr, "send_sms") as send_sms:
            determine_maj.report_detection_error(
                subprocess.CalledProcessError(
                    1,
                    ["/usr/bin/python3", "/app/core.py", "--new-month", "202611"],
                )
            )

        send_sms.assert_not_called()

    def test_update_sends_range_counts_and_successful_push_notifications(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            diff_dir = root / "diff"
            resources = {
                month: {
                    kind: functions_anfr.ExportResource(
                        month=month,
                        kind=kind,
                        filename=f"{month}30-export-etalab-{kind}.zip",
                        url="https://static.data.gouv.fr/archive.zip",
                    )
                    for kind in ("data", "ref")
                }
                for month in ("202610", "202611")
            }
            args = Namespace(
                no_download=False,
                new_month=None,
                force=False,
                diff_dir=diff_dir,
                no_publish=False,
            )

            def run_stage(label, _command):
                if label.startswith("Prétraitement"):
                    for month in ("202610", "202611"):
                        (root / f"snapshot_{month}.jsonl.gz").touch()
                elif label.startswith("Comparaison"):
                    diff_dir.mkdir(parents=True, exist_ok=True)
                    with gzip.open(
                        diff_dir / "diff_202610_202611.json.gz",
                        "wt",
                        encoding="utf-8",
                    ) as diff_file:
                        json.dump(
                            {"stats": {"add": 12, "del": 3, "mod": 7}},
                            diff_file,
                        )

            with (
                patch.object(core, "APP_DIR", root),
                patch.object(core, "SNAPSHOT_DIR", root),
                patch.object(core, "DATA_DIR", root / "data"),
                patch.object(core, "REF_DIR", root / "ref"),
                patch.object(core, "STATE_PATH", root / ".state.json"),
                patch.object(core, "run_stage", side_effect=run_stage),
                patch.object(functions_anfr, "fetch_resources", return_value=resources),
                patch.object(functions_anfr, "download_resource"),
                patch.object(functions_anfr, "send_sms") as send_sms,
            ):
                result = core.main(args)

        self.assertEqual(result, diff_dir / "diff_202610_202611.json.gz")
        messages = [call.args[0] for call in send_sms.call_args_list]
        self.assertEqual(
            messages,
            [
                "Mise à jour lancée entre 202610 et 202611.",
                "Bilan 202610 → 202611 : 12 ajo, 3 supp, 7 modif.",
                "Push GitHub réussi pour 202610 → 202611.",
            ],
        )

    def test_cron_skips_a_published_pair_after_its_outputs_are_purged(self):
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
            state_path = root / ".state.json"
            functions_anfr.save_processed_update(
                resources,
                "202610",
                "202611",
                state_path=state_path,
            )

            with (
                patch.object(determine_maj, "APP_DIR", root),
                patch.object(determine_maj, "STATE_PATH", state_path),
                patch.object(determine_maj, "DATA_DIR", root / "data"),
                patch.object(determine_maj, "REF_DIR", root / "ref"),
                patch.object(determine_maj, "SNAPSHOT_DIR", root),
                patch.object(determine_maj, "DIFF_DIR", root / "diff"),
                patch.object(
                    determine_maj.functions_anfr,
                    "fetch_resources",
                    return_value=resources,
                ),
                patch.object(
                    determine_maj.functions_anfr,
                    "purge_expired_artifacts",
                ) as purge,
                patch.object(determine_maj.subprocess, "run") as run,
            ):
                determine_maj.main()

        run.assert_not_called()
        purge.assert_called_once()

    def test_cron_forces_reprocessing_when_a_purged_source_changes(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            old_resources = {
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
            new_resources = {
                **old_resources,
                "202611": {
                    **old_resources["202611"],
                    "data": functions_anfr.ExportResource(
                        month="202611",
                        kind="data",
                        filename="20261130-export-etalab-data.zip",
                        url="https://static.data.gouv.fr/updated-data.zip",
                        created_at="2026-12-02T00:00:00+00:00",
                    ),
                },
            }
            state_path = root / ".state.json"
            functions_anfr.save_processed_update(
                old_resources,
                "202610",
                "202611",
                state_path=state_path,
            )

            with (
                patch.object(determine_maj, "APP_DIR", root),
                patch.object(determine_maj, "STATE_PATH", state_path),
                patch.object(determine_maj, "DATA_DIR", root / "data"),
                patch.object(determine_maj, "REF_DIR", root / "ref"),
                patch.object(determine_maj, "SNAPSHOT_DIR", root),
                patch.object(determine_maj, "DIFF_DIR", root / "diff"),
                patch.object(
                    determine_maj.functions_anfr,
                    "fetch_resources",
                    return_value=new_resources,
                ),
                patch.object(determine_maj.subprocess, "run") as run,
            ):
                determine_maj.main()

        command = run.call_args.args[0]
        self.assertEqual(command[-1], "--force")


if __name__ == "__main__":
    unittest.main()
