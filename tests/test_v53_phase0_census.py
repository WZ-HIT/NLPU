"""Offline unit tests for v5.3 Phase 0 baseline parity, joint 16-task sampling, and AST census."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v53_phase0_census import (
    PILOT16_SEED,
    _scan_test_file_ast_tiers,
    build_joint_pilot16_sample,
)


class TestV53Phase0Census(unittest.TestCase):
    def test_joint_pilot16_five_strata_deterministic_and_balanced(self) -> None:
        seals_ds: dict[str, dict] = {}
        seals_glm: dict[str, dict] = {}
        repos = ("org1__repo1", "org2__repo2", "org3__repo3", "org4__repo4")

        # Populate pools: 6 pos_both_empty, 6 pos_disagree, 6 pos_both_nonempty, 4 neg_both_empty, 4 neg_both_nonempty
        for i in range(6):
            r = repos[i % len(repos)]
            t_ee = f"{r}__pr10{i}"
            seals_ds[t_ee] = {"task_id": t_ee, "dataset": "train_pos157", "sealed": True, "canonical_p0": []}
            seals_glm[t_ee] = {"task_id": t_ee, "dataset": "train_pos157", "sealed": True, "canonical_p0": []}

            t_dis = f"{r}__pr20{i}"
            seals_ds[t_dis] = {
                "task_id": t_dis,
                "dataset": "train_pos157",
                "sealed": True,
                "canonical_p0": [] if i % 2 == 0 else ["tests/test_a.py::test_x"],
            }
            seals_glm[t_dis] = {
                "task_id": t_dis,
                "dataset": "train_pos157",
                "sealed": True,
                "canonical_p0": ["tests/test_a.py::test_x"] if i % 2 == 0 else [],
            }

            t_nn = f"{r}__pr30{i}"
            seals_ds[t_nn] = {"task_id": t_nn, "dataset": "train_pos157", "sealed": True, "canonical_p0": ["tests/test_a.py::test_y"]}
            seals_glm[t_nn] = {"task_id": t_nn, "dataset": "train_pos157", "sealed": True, "canonical_p0": ["tests/test_a.py::test_y"]}

        # Add zero-target positive task (must be excluded from 155-style positive pools)
        t_zero = "scrapy__scrapy__pr8067"
        seals_ds[t_zero] = {"task_id": t_zero, "dataset": "train_pos157", "sealed": True, "canonical_p0": ["tests/t.py::test_z"]}
        seals_glm[t_zero] = {"task_id": t_zero, "dataset": "train_pos157", "sealed": True, "canonical_p0": ["tests/t.py::test_z"]}

        # Add unsealed GLM task (must be excluded from common_sealed)
        t_uns = "pandas-dev__pandas__pr70593"
        seals_ds[t_uns] = {"task_id": t_uns, "dataset": "train_pos157", "sealed": True, "canonical_p0": []}
        seals_glm[t_uns] = {"task_id": t_uns, "dataset": "train_pos157", "sealed": False, "canonical_p0": []}

        for i in range(4):
            r = repos[i % len(repos)]
            t_nee = f"{r}__pr40{i}"
            seals_ds[t_nee] = {"task_id": t_nee, "dataset": "train_neg40", "sealed": True, "canonical_p0": []}
            seals_glm[t_nee] = {"task_id": t_nee, "dataset": "train_neg40", "sealed": True, "canonical_p0": []}

            t_nnn = f"{r}__pr50{i}"
            seals_ds[t_nnn] = {"task_id": t_nnn, "dataset": "train_neg40", "sealed": True, "canonical_p0": ["tests/t.py::test_fp"]}
            seals_glm[t_nnn] = {"task_id": t_nnn, "dataset": "train_neg40", "sealed": True, "canonical_p0": ["tests/t.py::test_fp"]}

        res1 = build_joint_pilot16_sample(
            seals_ds=seals_ds,
            seals_glm=seals_glm,
            zero_target_pos_ids={t_zero},
            seed=PILOT16_SEED,
        )
        res2 = build_joint_pilot16_sample(
            seals_ds=seals_ds,
            seals_glm=seals_glm,
            zero_target_pos_ids={t_zero},
            seed=PILOT16_SEED,
        )
        self.assertEqual(res1["pilot_16_task_ids"], res2["pilot_16_task_ids"])
        self.assertEqual(len(res1["pilot_16_task_ids"]), 16)
        self.assertNotIn(t_zero, res1["pilot_16_task_ids"])
        self.assertNotIn(t_uns, res1["pilot_16_task_ids"])
        self.assertEqual(len(res1["sampled_by_stratum"]["pos_both_empty"]), 4)
        self.assertEqual(len(res1["sampled_by_stratum"]["pos_disagree"]), 4)
        self.assertEqual(len(res1["sampled_by_stratum"]["pos_both_nonempty"]), 4)
        self.assertEqual(len(res1["sampled_by_stratum"]["neg_both_empty"]), 2)
        self.assertEqual(len(res1["sampled_by_stratum"]["neg_both_nonempty"]), 2)

    def test_scan_test_file_ast_tiers_classifies_p0_p1_p2(self) -> None:
        code = """
import pytest
from unittest.mock import patch

def _check_msg(res):
    assert "ok" in res

@pytest.mark.parametrize("val, exp", [("a", "ok_a"), ("b", "ok_b")])
def test_param_and_origin(val, exp):
    out = compute(val)
    assert out == exp
    _check_msg(out)

@patch("pkg.mod.dep")
def test_mocked(mock_dep, *dyn_args):
    assert len(compute(*dyn_args)) == 2
"""
        with tempfile.TemporaryDirectory() as td:
            tf = Path(td) / "test_sample.py"
            tf.write_text(code, encoding="utf-8")
            counts = _scan_test_file_ast_tiers(tf)
        self.assertEqual(counts["test_methods"], 2)
        self.assertEqual(counts["p0_static_parametrize_methods"], 1)
        self.assertEqual(counts["p1_local_origin_chain_methods"], 1)
        self.assertEqual(counts["p1_helper_or_marker_methods"], 1)
        self.assertEqual(counts["p2_mock_callback_dyn_methods"], 1)


if __name__ == "__main__":
    unittest.main()
