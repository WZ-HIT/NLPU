"""Safety and cross-model comparability checks; no Docker or model requests."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from experiment.openspec_routed import v51_train_suite as suite


class TrainSuiteTests(unittest.TestCase):
    def test_no_authorization_never_checks_or_launches(self):
        with patch.object(suite, "check_suite") as check, patch.object(suite.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "authorize-live-models"):
                suite.run_suite(Path("/nonexistent"))
            check.assert_not_called()
            run.assert_not_called()

    def test_cross_model_prompt_mismatch_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            secret = root / "secret"
            secret.write_text("test-placeholder")
            for profile in suite.PROFILES:
                for split in suite.SPLITS:
                    directory = root / profile / split
                    directory.mkdir(parents=True)
                    (directory / "offline-acceptance.json").write_text(json.dumps(
                        {"status": "PASS", "model_profile": profile}))

            def plan(directory):
                count = suite.SPLITS[directory.name]
                return {"model_profile": directory.parent.name, "rollout_per_target": 250000,
                        "timeout_seconds": 2700, "formal_attempts": 1,
                        "split_manifest_sha256": "fixed", "masked_site_packages": [],
                        "targets": [{"task_id": str(i), "base_sha": "base",
                                     "task_md_sha256": "task", "prompt_sha256": directory.parent.name}
                                    for i in range(count)]}

            with patch.object(suite, "verify_lock", side_effect=plan), \
                    patch.object(suite, "resolve_secret_file", return_value=secret):
                with self.assertRaisesRegex(RuntimeError, "Cross-model input mismatch"):
                    suite.check_suite(root)

    def test_suite_stops_on_failed_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for profile in suite.PROFILES:
                (root / profile).mkdir()
            with patch.object(suite, "check_suite"), \
                    patch.object(suite.subprocess, "run") as run:
                run.return_value.returncode = 1
                with self.assertRaisesRegex(RuntimeError, "stopped"):
                    suite.run_suite(root, authorize_live=True)
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
