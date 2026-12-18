"""Unit tests for v5.1.5 T7c.3 expected-F1-recovery gate scoring models & margin table."""
from __future__ import annotations

import csv
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_gate_score_model import (
    PureLogisticClassifier,
    PureRidgeRegressor,
    TwoStageExpectedGainModel,
    compute_c2_margin_table,
)


class TestV51GateScoreModel(unittest.TestCase):
    def test_ridge_and_two_stage_models_rank_positive_gain_above_zero(self) -> None:
        X = [
            [1.0, 2.0, 0.9],
            [1.0, 1.8, 0.8],
            [0.0, -1.0, 0.1],
            [0.0, -1.5, 0.0],
            [0.0, -0.8, 0.2],
        ]
        y = [0.6, 0.5, 0.0, 0.0, 0.0]

        m1 = PureRidgeRegressor(l2=1.0).fit(X, y)
        p1 = m1.predict(X)
        self.assertGreater(min(p1[:2]), max(p1[2:]))

        # With <15 positive examples, TwoStage falls back cleanly to constant mean positive magnitude!
        m2 = TwoStageExpectedGainModel(l2=1.0, min_pos_for_mag_reg=15).fit(X, y)
        self.assertIsNone(m2.mag_reg)
        self.assertAlmostEqual(m2.const_mag, 0.55)
        p2 = m2.predict(X)
        self.assertGreater(min(p2[:2]), max(p2[2:]))

    def test_compute_c2_margin_table_buckets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            oof_csv = p / "oof.csv"
            rows = [
                {"model": "deepseek-flash", "task_id": "t1", "repo": "r1", "dataset": "train_pos157", "k": "8", "budget": "b40", "group": "C2", "p0_empty": "False", "g_empty_elig": "False", "g_empty_pct": "0", "g_empty_thr": "0.5", "g_add_elig": "True", "g_add_pct": "0.47", "g_add_thr": "0.50", "g_review_elig": "False", "g_review_pct": "0", "g_review_thr": "0.5", "triggered": "False", "block_reason": "below_budget_threshold", "v_joint_contrib_pp": "0.0"},
                {"model": "deepseek-flash", "task_id": "t2", "repo": "r1", "dataset": "train_pos157", "k": "8", "budget": "b40", "group": "C2", "p0_empty": "False", "g_empty_elig": "False", "g_empty_pct": "0", "g_empty_thr": "0.5", "g_add_elig": "True", "g_add_pct": "0.40", "g_add_thr": "0.50", "g_review_elig": "False", "g_review_pct": "0", "g_review_thr": "0.5", "triggered": "False", "block_reason": "below_budget_threshold", "v_joint_contrib_pp": "0.5"},
                {"model": "deepseek-flash", "task_id": "t3", "repo": "r1", "dataset": "train_pos157", "k": "8", "budget": "b40", "group": "C2", "p0_empty": "False", "g_empty_elig": "False", "g_empty_pct": "0", "g_empty_thr": "0.5", "g_add_elig": "True", "g_add_pct": "0.20", "g_add_thr": "0.50", "g_review_elig": "False", "g_review_pct": "0", "g_review_thr": "0.5", "triggered": "False", "block_reason": "below_budget_threshold", "v_joint_contrib_pp": "1.2"},
            ]
            with oof_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)

            _, smap = compute_c2_margin_table(oof_csv, p)
            ds = smap["deepseek-flash"]
            self.assertEqual(ds["d_le_0.05"]["total_tasks"], 1)
            self.assertEqual(ds["0.05_lt_d_le_0.15"]["loss_pp"], 0.5)
            self.assertEqual(ds["d_gt_0.15"]["loss_pp"], 1.2)
            self.assertEqual(ds["total"]["loss_pp"], 1.7)


if __name__ == "__main__":
    unittest.main()
