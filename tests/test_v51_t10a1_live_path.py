"""Unit tests for v5.1.5 T10a.1 live-path five-arm runner, sanitized C2 loader, and exact scoring."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v51_five_arm_scoring import (
    evaluate_five_arm_runs,
    run_hand_calculated_scoring_regression,
)
from experiment.openspec_routed.v51_paired_stage2 import load_sanitized_c2_task_ids


class TestV51T10a1LivePath(unittest.TestCase):
    def test_sanitized_c2_loader_rejects_host_columns_and_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p_bad = Path(tmp) / "bad.csv"
            p_bad.write_text("model,task_id,triggered,gold_count\ndeepseek-flash,t1,True,2\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_sanitized_c2_task_ids(sanitized_gate_csv=p_bad, model_profile="deepseek-flash")

            p_empty = Path(tmp) / "empty.csv"
            p_empty.write_text("model,task_id,triggered\ndeepseek-flash,t1,False\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                load_sanitized_c2_task_ids(sanitized_gate_csv=p_empty, model_profile="deepseek-flash")

            p_ok = Path(tmp) / "ok.csv"
            p_ok.write_text("model,task_id,triggered\ndeepseek-flash,t2,True\ndeepseek-flash,t1,True\n", encoding="utf-8")
            self.assertEqual(load_sanitized_c2_task_ids(sanitized_gate_csv=p_ok, model_profile="deepseek-flash"), ["t1", "t2"])

    def test_hand_calculated_scoring_regression_all_seven_cases_and_dual_denom(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            reg = run_hand_calculated_scoring_regression(workspace_dir=ws, output_csv=ws / "reg.csv")
            self.assertTrue(reg["passed"])
            self.assertEqual(reg["cases_checked"], 7)

            # Verify evaluate_five_arm_runs separates positive/negative/combined and dual denominators
            run_rows = [
                {
                    "task_id": "pos1",
                    "dataset": "train_pos157",
                    "canonical_p0": ["a.py::t1"],
                    "arms": {
                        "R": {"status": "COMPLETED", "p1": ["a.py::t1"], "fallback_to_p0": False},
                        "L": {"status": "COMPLETED", "p1": ["a.py::t1"], "fallback_to_p0": False},
                        "S": {"status": "COMPLETED", "p1": ["a.py::t1"], "fallback_to_p0": False},
                        "S+Repo": {"status": "COMPLETED", "p1": ["a.py::t1", "a.py::t2"], "fallback_to_p0": False},
                        "S+Repo+CS": {"status": "PENDING_RECONCILIATION", "p1": ["a.py::t1"], "fallback_to_p0": True},
                    },
                },
                {
                    "task_id": "neg1",
                    "dataset": "train_neg40",
                    "canonical_p0": ["a.py::fp1"],
                    "arms": {
                        "R": {"status": "COMPLETED", "p1": [], "fallback_to_p0": False},
                        "L": {"status": "COMPLETED", "p1": ["a.py::fp1"], "fallback_to_p0": False},
                        "S": {"status": "COMPLETED", "p1": ["a.py::fp1"], "fallback_to_p0": False},
                        "S+Repo": {"status": "COMPLETED", "p1": [], "fallback_to_p0": False},
                        "S+Repo+CS": {"status": "COMPLETED", "p1": [], "fallback_to_p0": False},
                    },
                },
            ]
            ev = evaluate_five_arm_runs(
                run_rows=run_rows,
                labels_by_tid={"pos1": {"a.py::t1", "a.py::t2"}},
                policy_pos_denom=156,
                policy_neg_denom=40,
            )
            # Negative FP removal is accurately tracked (fp_removed=1, fp_delta=-1, wrong_empty_fixed=1)!
            neg_sr = ev["arm_tables"]["negative"]["S+Repo"]
            self.assertEqual(neg_sr["fp_removed"], 1)
            self.assertEqual(neg_sr["fp_delta"], -1)
            self.assertEqual(neg_sr["wrong_empty_fixed"], 1)
            # Incomplete arm counted separately from completed noop!
            pos_cs = ev["arm_tables"]["positive"]["S+Repo+CS"]
            self.assertEqual(pos_cs["incomplete_or_pending"], 1)
            self.assertEqual(pos_cs["completed_noop"], 0)


if __name__ == "__main__":
    unittest.main()
