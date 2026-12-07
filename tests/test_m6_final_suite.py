"""Unit tests for M6 turnkey suite orchestrator (cryptographic freeze verification, paired significance, fail-closed gate)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiment.openspec_routed.m6_final_suite import (
    M6_SUBRUN_SPECS,
    PINNED_V3_FINAL_SHA256,
    evaluate_m6_suite,
    paired_significance,
    run_m6_suite,
    verify_frozen_v3_code,
)


class TestM6FinalSuite(unittest.TestCase):
    def test_frozen_v3_final_code_matches_pinned_sha256(self) -> None:
        verified = verify_frozen_v3_code(ROOT)
        self.assertEqual(verified, PINNED_V3_FINAL_SHA256)
        self.assertEqual(len(M6_SUBRUN_SPECS), 6)

    def test_paired_significance_bootstrap_and_permutation(self) -> None:
        scores_a = [1.0, 0.8, 0.9, 0.7, 1.0, 0.6, 0.85, 0.9, 1.0, 0.75]
        scores_b = [0.0, 0.5, 0.4, 0.7, 0.2, 0.0, 0.5, 0.3, 0.5, 0.25]
        res = paired_significance(scores_a, scores_b, n_iter=2000, seed=42)
        self.assertGreater(res["mean_delta"], 0.45)
        self.assertGreater(res["bootstrap_95ci"][0], 0.25)
        self.assertLess(res["paired_permutation_p_two_sided"], 0.01)
        self.assertEqual(res["wins_ties_losses"], {"wins": 9, "ties": 1, "losses": 0})

    def test_run_m6_suite_fails_closed_without_live_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "refused"):
                run_m6_suite(data_root=Path(tmp), suite_root=Path(tmp), authorize_live=False)

    def test_synthetic_end_to_end_evaluate_m6_suite_generates_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            suite_root = root / "suite"
            (data_root / "host-only").mkdir(parents=True)
            labels = {
                "id_repo__pr1": {"gold_testcases": ["tests/test_a.py::test_x"]},
                "ood_repo__pr2": {"gold_testcases": ["tests/test_b.py::test_y"]},
            }
            (data_root / "host-only/HOST-ten-repo-labels.json").write_text(
                json.dumps({"labels": labels}), encoding="utf-8"
            )

            subruns = []
            for spec in M6_SUBRUN_SPECS:
                sdir = suite_root / spec["key"]
                tid = "id_repo__pr1" if spec["split"] == "id_test" else "ood_repo__pr2"
                repo = "id/repo" if spec["split"] == "id_test" else "ood/repo"
                gold_id = labels[tid]["gold_testcases"][0]
                g_path, g_sym = gold_id.split("::", 1)

                tdir = sdir / "tasks" / tid
                (tdir / "planning-artifacts").mkdir(parents=True)
                (tdir / "output").mkdir(parents=True)
                (tdir / "seal.json").write_text(json.dumps({"state": "DETECT_SEALED"}), encoding="utf-8")
                cands = [{"path": g_path, "symbols": [g_sym], "reason": "ok"}] if spec["group"] == "v3_full" else []
                (tdir / "planning-artifacts/detection-draft.json").write_text(
                    json.dumps({"candidates": cands}), encoding="utf-8"
                )
                (tdir / "output/token-usage.json").write_text(json.dumps({"total_tokens": 120000}), encoding="utf-8")
                (tdir / "output/agent.jsonl").write_text("", encoding="utf-8")
                (sdir / "plan.json").write_text(
                    json.dumps({
                        "targets": [{
                            "task_id": tid,
                            "repo": repo,
                            "stage1_route": "1A_FULL_PROSE",
                            "task_dir": str(tdir),
                        }]
                    }),
                    encoding="utf-8",
                )
                subruns.append({**spec, "output_dir": str(sdir), "target_count": 1})

            (suite_root / "suite-manifest.json").write_text(
                json.dumps({"pinned_v3_final_sha256": PINNED_V3_FINAL_SHA256, "subruns": subruns}),
                encoding="utf-8",
            )
            ev = evaluate_m6_suite(data_root=data_root, suite_root=suite_root)
            self.assertEqual(ev["combined_93"]["v3_full"]["macro"]["f1"], 1.0)
            self.assertEqual(ev["combined_93"]["v2_4"]["macro"]["f1"], 0.0)
            self.assertTrue((suite_root / "M6_FINAL_REPORT.md").is_file())


if __name__ == "__main__":
    unittest.main()
