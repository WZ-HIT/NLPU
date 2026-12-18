"""Unit tests for v5.1.5 Gate 2 (P9) interpretable 3-entry review gate."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_review_gate import (
    FrozenReviewGate,
    compute_task_gate_raw_scores,
    evaluate_legacy_gate_on_rows,
)
from tests.test_v51_ranker import _dummy_row


class TestV51ReviewGate(unittest.TestCase):
    def test_lexical_only_weak_candidate_never_triggers_g_empty_or_g_add(self) -> None:
        weak = _dummy_row("t::weak", deep_rank=1, in_p0=False, param_table=False)
        weak["a_target_call_match"] = "lexical_only"
        weak["a_local_assertion"] = True
        rec_e = compute_task_gate_raw_scores(
            displayed_rows=[weak], p0_is_empty=True, add_scores={"t::weak": 0.99}, review_scores={}
        )
        self.assertIsNone(rec_e["g_empty_score"])

        rec_a = compute_task_gate_raw_scores(
            displayed_rows=[weak], p0_is_empty=False, add_scores={"t::weak": 0.99}, review_scores={}
        )
        self.assertIsNone(rec_a["g_add_score"])
        self.assertIsNone(rec_a["g_review_score"])

    def test_frozen_percentile_gate_and_passthrough_on_ineligible(self) -> None:
        train_recs = []
        for i in range(10):
            r_add = _dummy_row(f"p{i}::fn", deep_rank=1, in_p0=False, param_table=True)
            r_rev = _dummy_row(f"p{i}::fp", deep_rank=2, in_p0=True, guard="direct_decorator")
            train_recs.append(
                compute_task_gate_raw_scores(
                    displayed_rows=[r_add, r_rev],
                    p0_is_empty=False,
                    add_scores={f"p{i}::fn": 0.1 * (i + 1)},
                    review_scores={f"p{i}::fp": 0.05 * (i + 1)},
                )
            )
        gate = FrozenReviewGate().fit(train_recs)
        self.assertIn(0.30, gate.budget_thresholds)
        self.assertGreater(gate.budget_thresholds[0.10], gate.budget_thresholds[0.50])

        # High-scoring eligible task triggers at 30% budget
        trig_hi, entry_hi, _sc = gate.should_trigger(train_recs[-1], threshold=gate.budget_thresholds[0.30])
        self.assertTrue(trig_hi)
        self.assertIn(entry_hi, ("G-add", "G-review"))

        # Ineligible empty-displayed task never triggers
        empty_rec = compute_task_gate_raw_scores(displayed_rows=[], p0_is_empty=True, add_scores={}, review_scores={})
        trig_em, entry_em, sc_em = gate.should_trigger(empty_rec, threshold=1e-9)
        self.assertFalse(trig_em)
        self.assertEqual(entry_em, "none")
        self.assertEqual(sc_em, 0.0)

    def test_legacy_gate_replication(self) -> None:
        r = _dummy_row("t::c1", deep_rank=1, in_p0=False, param_table=True)
        r["raw_score"] = 10.0
        self.assertTrue(evaluate_legacy_gate_on_rows(displayed_rows=[r], p0_is_empty=False, window_limit=6))
        self.assertFalse(evaluate_legacy_gate_on_rows(displayed_rows=[], p0_is_empty=False, window_limit=6))


if __name__ == "__main__":
    unittest.main()
