"""Hand-calculable unit tests for v5.1 Stage-2 paired R/L/S evaluation metrics (P4)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_paired_stage2 import evaluate_paired_runs


class TestV51PairEvaluation(unittest.TestCase):
    def test_hand_calculated_macro_f1_damage_rate_and_negative_specificity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            labels_f = tmp_p / "labels.json"
            labels_f.write_text(
                json.dumps({
                    "labels": {
                        "pos_1": {"gold_testcases": ["f.py::test_a", "f.py::test_b"]},
                        "pos_2": {"gold_testcases": ["f.py::test_c"]},
                    }
                }),
                encoding="utf-8",
            )
            runs_f = tmp_p / "paired-runs.jsonl"
            # pos_1: P0={test_a} (F1=2/3). R keeps P0 (fallback). L adds test_x (FP, F1=2/4=0.5). S adds test_b (TP, F1=1.0).
            # pos_2: P0={test_c} (exact match, F1=1.0). R keeps P0 (1.0). L damages exact match by removing test_c (0.0). S keeps P0 (1.0).
            # neg_1 & neg_2: P0=[] for both. R keeps both empty (spec=1.0). L adds 1 FP on neg_1 (spec=0.5). S keeps both empty (spec=1.0).
            records = [
                {
                    "task_id": "pos_1",
                    "dataset": "train_pos157",
                    "canonical_p0": ["f.py::test_a"],
                    "arms": {
                        "R": {"p1": ["f.py::test_a"], "fallback_to_p0": True},
                        "L": {"p1": ["f.py::test_a", "f.py::test_x"], "fallback_to_p0": False},
                        "S": {"p1": ["f.py::test_a", "f.py::test_b"], "fallback_to_p0": False},
                    },
                },
                {
                    "task_id": "pos_2",
                    "dataset": "train_pos157",
                    "canonical_p0": ["f.py::test_c"],
                    "arms": {
                        "R": {"p1": ["f.py::test_c"], "fallback_to_p0": False},
                        "L": {"p1": [], "fallback_to_p0": False},
                        "S": {"p1": ["f.py::test_c"], "fallback_to_p0": False},
                    },
                },
                {
                    "task_id": "neg_1",
                    "dataset": "train_neg40",
                    "canonical_p0": [],
                    "arms": {
                        "R": {"p1": [], "fallback_to_p0": False},
                        "L": {"p1": ["f.py::test_fp"], "fallback_to_p0": False},
                        "S": {"p1": [], "fallback_to_p0": False},
                    },
                },
                {
                    "task_id": "neg_2",
                    "dataset": "train_neg40",
                    "canonical_p0": [],
                    "arms": {
                        "R": {"p1": [], "fallback_to_p0": False},
                        "L": {"p1": [], "fallback_to_p0": False},
                        "S": {"p1": [], "fallback_to_p0": False},
                    },
                },
            ]
            runs_f.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            ev = evaluate_paired_runs(paired_runs_jsonl=runs_f, pos_labels_json=labels_f)
            self.assertEqual(ev["positive_tasks"], 2)
            # Hand-calculated Macro F1: A=(2/3+1)/2=0.8333, R=0.8333, L=(0.5+0)/2=0.25, S=(1+1)/2=1.0
            self.assertAlmostEqual(ev["macro_f1_by_arm"]["A"], 0.8333, places=4)
            self.assertAlmostEqual(ev["macro_f1_by_arm"]["R"], 0.8333, places=4)
            self.assertAlmostEqual(ev["macro_f1_by_arm"]["L"], 0.25, places=4)
            self.assertAlmostEqual(ev["macro_f1_by_arm"]["S"], 1.0, places=4)

            # Check TP/FP deltas, damage rate, and fallback count
            self.assertEqual(ev["arm_counts"]["R"]["fallback_count"], 1)
            self.assertEqual(ev["arm_counts"]["L"]["added_fp"], 1)
            self.assertEqual(ev["arm_counts"]["L"]["removed_tp"], 1)
            self.assertEqual(ev["arm_counts"]["L"]["exact_match_damaged"], 1)
            self.assertEqual(ev["arm_counts"]["S"]["added_tp"], 1)
            self.assertEqual(ev["arm_counts"]["S"]["exact_match_damaged"], 0)

            # Check negative specificity denominator = 2
            self.assertEqual(ev["negative_specificity"]["L"]["total_neg"], 2)
            self.assertEqual(ev["negative_specificity"]["L"]["empty_correct"], 1)
            self.assertAlmostEqual(ev["negative_specificity"]["L"]["specificity"], 0.5, places=4)
            self.assertAlmostEqual(ev["negative_specificity"]["S"]["specificity"], 1.0, places=4)


if __name__ == "__main__":
    unittest.main()
