"""Unit tests for v5.1.5 T7a gate loss diagnostics (`FrozenReviewGate.diagnose_task`)."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_review_gate import FrozenReviewGate


class TestV51GateDiagnostics(unittest.TestCase):
    def test_all_four_block_reasons_and_eligible_only_control(self) -> None:
        """T7a: Explicitly verify all 4 mutually-exclusive block reasons and `eligible_only_trigger`."""
        train_recs = [
            {"g_empty_score": None, "g_add_score": 1.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["a"], "g_review_cands": []},
            {"g_empty_score": None, "g_add_score": 2.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["b"], "g_review_cands": []},
            {"g_empty_score": None, "g_add_score": 3.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["c"], "g_review_cands": []},
            {"g_empty_score": None, "g_add_score": 4.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["d"], "g_review_cands": []},
        ]
        gate = FrozenReviewGate().fit(train_recs)

        # 1) no_eligible_candidate
        d_none = gate.diagnose_task(
            {"g_empty_score": None, "g_add_score": None, "g_review_score": None, "g_empty_cands": [], "g_add_cands": [], "g_review_cands": []},
            threshold=0.5,
        )
        self.assertFalse(d_none["eligible_only_trigger"])
        self.assertFalse(d_none["triggered"])
        self.assertEqual(d_none["block_reason"], "no_eligible_candidate")

        # 2) empty_reference_dist (G-empty had 0 training examples -> ref_empty is empty)
        d_empty_ref = gate.diagnose_task(
            {"g_empty_score": 5.0, "g_add_score": None, "g_review_score": None, "g_empty_cands": ["e1"], "g_add_cands": [], "g_review_cands": []},
            threshold=1e-9,
        )
        self.assertTrue(d_empty_ref["eligible_only_trigger"])
        self.assertFalse(d_empty_ref["triggered"])
        self.assertEqual(d_empty_ref["block_reason"], "empty_reference_dist")
        self.assertEqual(d_empty_ref["entries"]["G-empty"]["ref_size"], 0)

        # 3) zero_percentile_score (raw score 0.5 < min training score 1.0 -> bisect_right == 0 -> pct == 0.0)
        d_zero = gate.diagnose_task(
            {"g_empty_score": None, "g_add_score": 0.5, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["a0"], "g_review_cands": []},
            threshold=1e-9,
        )
        self.assertTrue(d_zero["eligible_only_trigger"])
        self.assertFalse(d_zero["triggered"])
        self.assertEqual(d_zero["block_reason"], "zero_percentile_score")
        self.assertEqual(d_zero["entries"]["G-add"]["percentile"], 0.0)

        # 4) below_budget_threshold (raw score 1.5 -> pct = 0.25 > 0.0, but < 0.60)
        d_below = gate.diagnose_task(
            {"g_empty_score": None, "g_add_score": 1.5, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["a1"], "g_review_cands": []},
            threshold=0.60,
        )
        self.assertTrue(d_below["eligible_only_trigger"])
        self.assertFalse(d_below["triggered"])
        self.assertEqual(d_below["block_reason"], "below_budget_threshold")
        self.assertAlmostEqual(d_below["entries"]["G-add"]["percentile"], 0.25)

        # 5) triggered (raw score 3.5 -> pct = 0.75 >= 0.60)
        d_trig = gate.diagnose_task(
            {"g_empty_score": None, "g_add_score": 3.5, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["a3"], "g_review_cands": []},
            threshold=0.60,
        )
        self.assertTrue(d_trig["eligible_only_trigger"])
        self.assertTrue(d_trig["triggered"])
        self.assertEqual(d_trig["block_reason"], "triggered")
        self.assertEqual(d_trig["winning_entry"], "G-add")


if __name__ == "__main__":
    unittest.main()
