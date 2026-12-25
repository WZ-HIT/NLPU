"""Unit tests for v5.3.2 offline FV applicability profiler & 7-repo LORO routing."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v532_fv_applicability_loro import (
    _apply_policy_to_task,
    aggregate_verdict_map_from_reports,
    load_latest_validated_contract,
    run_loro_evaluation_for_arm,
)


def _dummy_feat(*, closed_top8: int = 4, exact_top8: int = 2, new_feat: int = 0) -> dict[str, object]:
    return {
        "pr_anchor_called_by_tests_ratio": 0.8 if closed_top8 >= 3 else 0.0,
        "pr_anchor_called_by_tests_count": closed_top8,
        "pr_anchor_existing_prod_def_ratio": 1.0 if closed_top8 >= 3 else 0.0,
        "top8_closed_call_assert_count": closed_top8,
        "top8_exact_prod_call_count": exact_top8,
        "top8_direct_or_helper_call_count": closed_top8,
        "top8_lexical_only_count": 0 if closed_top8 >= 3 else 4,
        "top8_count": 4,
        "manifest_nontrivial_repo_fact_count": 1 if closed_top8 >= 3 else 0,
        "s1_read_top8_file_ratio": 0.0,
        "clue_new_feature_lex_flag": new_feat,
        "clue_bugfix_lex_flag": 1 if new_feat == 0 else 0,
        "clue_has_missing_explicit_path": 0,
        "clue_missing_backtick_prod_sym_count": 0,
        "r1_is_1C": 0,
    }


class TestV532FvApplicabilityLoro(unittest.TestCase):
    def test_contract_loader_skips_obligation_matrix_and_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            (sd / "obligation_matrix.json").write_text(
                json.dumps({"clauses": ["C1", "C2"], "rows": []}),
                encoding="utf-8",
            )
            (sd / "validated_contract.json").write_text(
                json.dumps({
                    "schema": "v53-local-contract-v2.1",
                    "normalized_clauses": [{"clause_id": "C1"}],
                }),
                encoding="utf-8",
            )
            (sd / "truncated.json").write_text(
                json.dumps({
                    "schema": "v53-local-contract-v2.1",
                    "truncated_stdout": True,
                    "normalized_clauses": [{"clause_id": "C9"}],
                }),
                encoding="utf-8",
            )
            vc = load_latest_validated_contract(sd)
            self.assertIsNotNone(vc)
            assert vc is not None
            self.assertEqual(vc["normalized_clauses"][0]["clause_id"], "C1")

    def test_verdict_ranking_and_four_quadrant_policy_filtering(self) -> None:
        vrs = [{
            "pair_results": [
                {
                    "test_id": "t::p0_disjoint",
                    "scope_status": "DISJOINT_SCOPE",
                    "conflict_status": "NOT_IN_SCOPE",
                    "weak_assertion_status": "NOT_IN_SCOPE",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "caller_preserved_status": "PRESERVED_COUNTEREVIDENCE",
                    "witness": {"resolved_callsite_count": 1},
                },
                {
                    "test_id": "t::add_conflict",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "FINITE_SAMPLE_CONFLICT_WITNESS",
                    "weak_assertion_status": "NOT_APPLICABLE_CONFLICT",
                    "impact_state": "CONFLICT",
                },
                {
                    "test_id": "t::add_weak",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "NO_DIRECT_CONFLICT",
                    "weak_assertion_status": "WEAK_ASSERTION",
                    "impact_state": "IN_SCOPE_WEAK_ASSERTION",
                },
                {
                    "test_id": "t::add_in_scope_unknown",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                    "caller_preserved_status": "UNKNOWN",
                },
                {
                    "test_id": "t::add_proved_preserved",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "NO_DIRECT_CONFLICT",
                    "weak_assertion_status": "REJECTS_BAD",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "caller_preserved_status": "ASSERTION_ALREADY_HANDLES_NEW_BEHAVIOR",
                },
                {
                    "test_id": "t::add_unknown",
                    "scope_status": "UNKNOWN",
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                },
            ]
        }]
        vmap = aggregate_verdict_map_from_reports(vrs)
        self.assertEqual(vmap["t::p0_disjoint"], "DISJOINT_SCOPE")
        self.assertEqual(vmap["t::add_conflict"], "FINITE_SAMPLE_CONFLICT_WITNESS")
        self.assertEqual(vmap["t::add_weak"], "WEAK_ASSERTION")
        # Fix 1: IN_SCOPE + UNKNOWN MUST NOT be conflated with IN_SCOPE_PRESERVED!
        self.assertEqual(vmap["t::add_in_scope_unknown"], "IN_SCOPE_UNKNOWN")
        self.assertEqual(vmap["t::add_proved_preserved"], "IN_SCOPE_PRESERVED")
        self.assertEqual(vmap["t::add_unknown"], "UNKNOWN")

        # Quadrant C (|P0| >= 1, woken via contract cue): protect P0 even if DISJOINT_SCOPE; keep ONLY conflict-witnessed add!
        pred_c, woke_c, _ = _apply_policy_to_task(
            policy_name="Q3_FourQuadrant_OnDemand_FV",
            canonical_p0={"t::p0_disjoint"},
            inf_feat=_dummy_feat(),
            task_cues={"has_any_contract_cue": True},
            arm_pred={"t::add_conflict", "t::add_weak", "t::add_in_scope_unknown", "t::add_proved_preserved", "t::add_unknown"},
            verdict_map=vmap,
            tau_empty=0.25,
            t12c_verified_adds=None,
        )
        self.assertTrue(woke_c)
        self.assertEqual(pred_c, {"t::p0_disjoint", "t::add_conflict"})

        # Fix 2: Unwoken Quadrant D (|P0| >= 1, has_any_contract_cue=False) MUST return P0 without reading Stage-2 conflict!
        pred_unwoken, woke_unwoken, edited_unwoken = _apply_policy_to_task(
            policy_name="Q3_FourQuadrant_OnDemand_FV",
            canonical_p0={"t::p0_disjoint"},
            inf_feat=_dummy_feat(),
            task_cues={"has_any_contract_cue": False},
            arm_pred={"t::add_conflict"},
            verdict_map={"t::add_conflict": "PROVEN_CONFLICT"},
            tau_empty=0.25,
            t12c_verified_adds=None,
        )
        self.assertFalse(woke_unwoken)
        self.assertFalse(edited_unwoken)
        self.assertEqual(pred_unwoken, {"t::p0_disjoint"})

        # Quadrant A (|P0| == 0, high auth): drop ONLY proved IN_SCOPE_PRESERVED & DISJOINT_SCOPE;
        # NEVER suppress IN_SCOPE_UNKNOWN, UNKNOWN, or WEAK_ASSERTION!
        pred_a, woke_a, _ = _apply_policy_to_task(
            policy_name="Q2_AuthEmpty_Plus_VerdictFilter",
            canonical_p0=set(),
            inf_feat=_dummy_feat(closed_top8=4, exact_top8=2, new_feat=0),
            task_cues={"has_any_contract_cue": False},
            arm_pred={
                "t::add_conflict",
                "t::add_weak",
                "t::add_in_scope_unknown",
                "t::add_proved_preserved",
                "t::add_unknown",
                "t::p0_disjoint",
            },
            verdict_map=vmap,
            tau_empty=0.25,
            t12c_verified_adds=None,
        )
        self.assertTrue(woke_a)
        self.assertEqual(
            pred_a,
            {"t::add_conflict", "t::add_weak", "t::add_in_scope_unknown", "t::add_unknown"},
        )

        # Quadrant A with bulk guard: filter surviving UNKNOWN/IN_SCOPE_UNKNOWN burst (>=3) through t12c_verified_adds
        pred_q4, _, _ = _apply_policy_to_task(
            policy_name="Q4_FourQuadrant_OnDemand_FV_Plus_BulkGuard",
            canonical_p0=set(),
            inf_feat=_dummy_feat(closed_top8=4, exact_top8=2, new_feat=0),
            task_cues={"has_any_contract_cue": False},
            arm_pred={"t::add_conflict", "t::add_in_scope_unknown", "t::u2", "t::u3"},
            verdict_map=vmap,
            tau_empty=0.25,
            t12c_verified_adds={"t::u2"},
        )
        self.assertEqual(pred_q4, {"t::add_conflict", "t::u2"})

    def test_loro_fold_isolation_and_pzg_separation(self) -> None:
        pos_ids = ["r1__pkg__p1", "r2__pkg__p2"]
        neg_ids = ["r1__pkg__n1", "r2__pkg__n2"]
        pzg_ids = ["scrapy__scrapy__pr8067"]
        seals = {
            "r1__pkg__p1": {"canonical_p0": []},
            "r2__pkg__p2": {"canonical_p0": []},
            "r1__pkg__n1": {"canonical_p0": []},
            "r2__pkg__n2": {"canonical_p0": []},
            "scrapy__scrapy__pr8067": {"canonical_p0": ["t::z"]},
        }
        gold = {
            "r1__pkg__p1": {"t::g1"},
            "r2__pkg__p2": {"t::g2"},
            "r1__pkg__n1": set(),
            "r2__pkg__n2": set(),
            "scrapy__scrapy__pr8067": set(),
        }
        feats = {
            "r1__pkg__p1": _dummy_feat(closed_top8=4, exact_top8=2, new_feat=0),
            "r2__pkg__p2": _dummy_feat(closed_top8=4, exact_top8=2, new_feat=0),
            "r1__pkg__n1": _dummy_feat(closed_top8=0, exact_top8=0, new_feat=1),
            "r2__pkg__n2": _dummy_feat(closed_top8=0, exact_top8=0, new_feat=1),
            "scrapy__scrapy__pr8067": _dummy_feat(closed_top8=2, exact_top8=1, new_feat=0),
        }
        cues = {k: {"has_any_contract_cue": False} for k in seals}
        arm_pred = {
            "r1__pkg__p1": {"t::g1"},
            "r2__pkg__p2": {"t::g2"},
            "r1__pkg__n1": {"t::fp1"},
            "r2__pkg__n2": {"t::fp2"},
            "scrapy__scrapy__pr8067": {"t::z"},
        }
        costs = {k: 0.05 for k in seals}
        res = run_loro_evaluation_for_arm(
            arm_label="synthetic",
            pos_ids=pos_ids, neg_ids=neg_ids, pzg_ids=pzg_ids,
            seals_by_tid=seals, gold_by_tid=gold, feats_by_tid=feats, cues_by_tid=cues,
            arm_pred_by_tid=arm_pred, vmap_by_tid={}, cost_by_tid=costs, t12c_by_tid={},
            outer_repos=["r1/pkg", "r2/pkg"], n_iter=100,
        )
        p_q2 = res["policies"]["Q2_AuthEmpty_FVFilter_LORO_lam025"]
        self.assertEqual(p_q2["n_pos"], 2)
        self.assertEqual(p_q2["n_neg"], 2)
        self.assertEqual(p_q2["n_pos_zero_gold"], 1)
        self.assertEqual(p_q2["macro_f1"], 1.0)
        self.assertEqual(p_q2["neg_specificity"], 1.0)
        self.assertEqual(p_q2["pos_zero_gold_fp_methods"], 1)
        self.assertGreater(p_q2["cost_savings_pct"], 0.0)


if __name__ == "__main__":
    unittest.main()
