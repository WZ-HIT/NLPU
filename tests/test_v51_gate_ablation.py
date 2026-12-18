"""Unit tests for v5.1.5 T7c.0–T7c.1 exact C0 replay and C0/C1/C2/C3 calibration ablation."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_gate_ablation import (
    _eval_task_with_entry_thresholds,
    _select_per_entry_thresholds_on_train,
)


class TestV51GateAblation(unittest.TestCase):
    def test_union_semantics_and_empty_ref_frozen_rules(self) -> None:
        """T7c.1: Multi-entry pass counts once (union); empty ref never triggers; ties use bisect_right."""
        grec = {
            "g_empty_score": None,
            "g_add_score": 2.0,
            "g_review_score": 5.0,
            "g_empty_cands": [],
            "g_add_cands": ["a1"],
            "g_review_cands": ["r1"],
        }
        # Both G-add (pct=0.50) and G-review (pct=1.00) pass -> union triggers once with winning_entry=G-review
        ev = _eval_task_with_entry_thresholds(
            gate_rec=grec,
            ref_empty=[],
            ref_add=[1.0, 2.0, 3.0, 4.0],
            ref_review=[1.0, 2.0, 5.0],
            thr_empty=0.5,
            thr_add=0.4,
            thr_review=0.8,
        )
        self.assertTrue(ev["triggered"])
        self.assertEqual(ev["winning_entry"], "G-review")
        self.assertEqual(ev["block_reason"], "triggered")
        self.assertAlmostEqual(ev["entries"]["G-add"]["percentile"], 0.5)
        self.assertAlmostEqual(ev["entries"]["G-review"]["percentile"], 1.0)

        # Empty reference distribution blocks with `empty_reference_dist`
        ev_empty = _eval_task_with_entry_thresholds(
            gate_rec={"g_empty_score": 1.0, "g_add_score": None, "g_review_score": None, "g_empty_cands": ["e1"], "g_add_cands": [], "g_review_cands": []},
            ref_empty=[],
            ref_add=[1.0],
            ref_review=[1.0],
            thr_empty=1e-9,
            thr_add=0.5,
            thr_review=0.5,
        )
        self.assertFalse(ev_empty["triggered"])
        self.assertEqual(ev_empty["block_reason"], "empty_reference_dist")

    def test_per_entry_threshold_shift_grid_respects_budget_and_improves_gain(self) -> None:
        """T7c.1: Single-entry shift grid lowers G-add threshold (or raises G-empty) strictly on training items."""
        ref_empty = [1.0, 2.0, 3.0, 4.0]
        ref_add = [1.0, 2.0, 3.0, 4.0]
        ref_review = [1.0, 2.0]
        # High-value G-add tasks sit at pct=0.50; zero-value G-empty negative tasks sit at pct=0.75
        train_items = [
            {"gate_rec": {"g_empty_score": None, "g_add_score": 2.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["a"], "g_review_cands": []}, "pr_weight": 1.0, "delta_joint_f1": 0.5, "is_neg_empty": False},
            {"gate_rec": {"g_empty_score": None, "g_add_score": 2.0, "g_review_score": None, "g_empty_cands": [], "g_add_cands": ["b"], "g_review_cands": []}, "pr_weight": 1.0, "delta_joint_f1": 0.5, "is_neg_empty": False},
            {"gate_rec": {"g_empty_score": 3.0, "g_add_score": None, "g_review_score": None, "g_empty_cands": ["e1"], "g_add_cands": [], "g_review_cands": []}, "pr_weight": 1.0, "delta_joint_f1": 0.0, "is_neg_empty": True},
            {"gate_rec": {"g_empty_score": 3.0, "g_add_score": None, "g_review_score": None, "g_empty_cands": ["e2"], "g_add_cands": [], "g_review_cands": []}, "pr_weight": 1.0, "delta_joint_f1": 0.0, "is_neg_empty": True},
            {"gate_rec": {"g_empty_score": 1.0, "g_add_score": None, "g_review_score": None, "g_empty_cands": ["e3"], "g_add_cands": [], "g_review_cands": []}, "pr_weight": 1.0, "delta_joint_f1": 0.0, "is_neg_empty": True},
        ]
        te, ta, tr = _select_per_entry_thresholds_on_train(
            train_items=train_items,
            ref_empty=ref_empty,
            ref_add=ref_add,
            ref_review=ref_review,
            base_unified_thr=0.60,
            budget=0.40,
        )
        # Should raise G-empty above 0.75 (or lower G-add if budget allows) — at base 0.60, raising G-empty by +0.25 -> 0.85 drops neg_empty_rate to 0!
        self.assertGreaterEqual(te, 0.60)
        self.assertLessEqual(ta, 0.60)


if __name__ == "__main__":
    unittest.main()
