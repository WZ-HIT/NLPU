"""Unit tests for v5.1.5 Gate 2 (P8) pure-Python L2 dual-pool ranker."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_ranker import (
    DualPoolRanker,
    FEATURE_KEYS_BY_PACK,
    L2LogisticModel,
    mix_ranked_candidates,
)


def _dummy_row(tid: str, *, deep_rank: int, in_p0: bool, param_table: bool = False, guard: str = "none") -> dict:
    return {
        "test_id": tid,
        "raw_deep_rank": deep_rank,
        "pool_rank": deep_rank,
        "raw_score": 10.0 - deep_rank * 0.2,
        "in_p0": in_p0,
        "ep_symbol_call": True,
        "ep_explicit_file": False,
        "ep_module_stem": False,
        "ep_symbol_name": False,
        "ep_boundary_literal": False,
        "ep_kwarg": False,
        "ep_literal": False,
        "ep_env_guard": guard != "none",
        "ep_exception": False,
        "ep_bm25_lexical": param_table,
        "fact_count_01": 1,
        "fact_count_02": 1,
        "fact_count_03": 0,
        "fact_count_04": 1 if guard != "none" else 0,
        "cat_count": 2,
        "resolved_fact_count": 2,
        "ambiguous_fact_count": 0,
        "has_flowing_boundary": False,
        "has_mock_interception": False,
        "path_clue_jaccard": 0.1,
        "qualname_clue_jaccard": 0.1,
        "p0_same_file": True,
        "p0_callee_overlap_ratio": 0.5,
        "a_target_call_match": "exact_prod_binding",
        "a_case_table_owner": "parametrize_table" if param_table else "single_case",
        "a_case_rows_known": 4 if param_table else 1,
        "a_case_rows_truncated": False,
        "a_same_axis_sibling_count": 1,
        "a_local_assertion": True,
        "a_shared_check_only": False,
        "a_method_owns_input": True,
        "a_has_membership_assert": False,
        "a_has_exact_count_assert": False,
        "a_has_equality_assert": True,
        "a_has_type_assert": False,
        "a_p0_uncovered_callee": False,
        "a_p0_uncovered_assert_dim": param_table,
        "b_has_omitted_default": False,
        "b_has_omitted_task_kwarg": False,
        "b_has_explicit_task_kwarg": False,
        "b_multi_callsite_mix": False,
        "b_receiver_resolution": "resolved",
        "b_warning_capture_mode": "none",
        "b_guard_applies": guard,
        "b_fixture_scope_match": "none",
        "b_pass_body_with_guard": False,
    }


class TestV51Ranker(unittest.TestCase):
    def test_feature_packs_have_unique_keys(self) -> None:
        for pack, keys in FEATURE_KEYS_BY_PACK.items():
            self.assertEqual(len(keys), len(set(keys)), msg=f"Duplicate keys in {pack}")
        self.assertEqual(set(FEATURE_KEYS_BY_PACK["B1"]) | set(FEATURE_KEYS_BY_PACK["B2"]), set(FEATURE_KEYS_BY_PACK["B3"]))

    def test_l2_logistic_separates_cleanly_and_is_deterministic(self) -> None:
        X = [[2.0, 0.1], [1.8, -0.2], [2.2, 0.0], [-2.0, 0.1], [-1.9, -0.1], [-2.1, 0.2]]
        y = [1, 1, 1, 0, 0, 0]
        m1 = L2LogisticModel(l2=1.0).fit(X, y)
        m2 = L2LogisticModel(l2=1.0).fit(X, y)
        p1 = m1.predict_proba(X)
        p2 = m2.predict_proba(X)
        self.assertEqual(p1, p2)
        self.assertTrue(all(v > 0.7 for v in p1[:3]))
        self.assertTrue(all(v < 0.3 for v in p1[3:]))

    def test_dual_pool_ranker_and_mix_budget_rules(self) -> None:
        bundles = []
        for i in range(6):
            r_fn = _dummy_row(f"t{i}::fn", deep_rank=8, in_p0=False, param_table=True)
            r_ctrl = _dummy_row(f"t{i}::ctrl", deep_rank=1, in_p0=False, param_table=False)
            r_fp = _dummy_row(f"t{i}::fp", deep_rank=2, in_p0=True, guard="direct_decorator")
            r_tp = _dummy_row(f"t{i}::tp", deep_rank=3, in_p0=True, guard="none")
            bundles.append({
                "task_id": f"pr_{i}",
                "rows": [r_fn, r_ctrl, r_fp, r_tp],
                "gold_set": {f"t{i}::fn", f"t{i}::tp"},
                "p0_set": {f"t{i}::fp", f"t{i}::tp"},
                "pr_weight": 1.0,
            })

        ranker = DualPoolRanker(pack="B3", l2=1.0).fit(task_bundles=bundles)
        test_rows = [
            _dummy_row("q::fn", deep_rank=8, in_p0=False, param_table=True),
            _dummy_row("q::ctrl1", deep_rank=1, in_p0=False, param_table=False),
            _dummy_row("q::ctrl2", deep_rank=2, in_p0=False, param_table=False),
            _dummy_row("q::ctrl3", deep_rank=3, in_p0=False, param_table=False),
            _dummy_row("q::fp_guarded", deep_rank=4, in_p0=True, guard="direct_decorator"),
            _dummy_row("q::tp_plain", deep_rank=5, in_p0=True, guard="none"),
        ]
        add_s, rev_s = ranker.score_task_rows(test_rows)
        self.assertGreater(add_s["q::fn"], add_s["q::ctrl1"])
        self.assertGreater(rev_s["q::fp_guarded"], rev_s["q::tp_plain"])

        # Mixed k=4 reserves floor(4/4)=1 slot for qualified review (`q::fp_guarded`), placed after 3 add slots
        mixed4 = mix_ranked_candidates(task_rows=test_rows, add_scores=add_s, review_scores=rev_s, k=4, add_only=False)
        self.assertEqual(len(mixed4), 4)
        self.assertEqual(mixed4[0]["test_id"], "q::fn")
        self.assertEqual(mixed4[-1]["test_id"], "q::fp_guarded")

        # add_only=True uses all 4 slots for unselected candidates
        add4 = mix_ranked_candidates(task_rows=test_rows, add_scores=add_s, review_scores=rev_s, k=4, add_only=True)
        self.assertEqual(len(add4), 4)
        self.assertTrue(all(not r["in_p0"] for r in add4))


if __name__ == "__main__":
    unittest.main()
