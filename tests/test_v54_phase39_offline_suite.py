"""Unit tests for v5.4 Phase 3.9.1–3.9.3 offline audit suite."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v54_phase39_offline_suite import (
    _sha256_canonical_obj,
    build_strict_sets_from_vrs,
    evaluate_test_evidence_v54,
    exact_discordant_binomial_test,
    exact_or_mc_paired_contrast,
    verify_c5_saved_static_obligation,
)
from experiment.openspec_routed.v532_fv_applicability_loro import (
    _apply_policy_to_task,
    decide_task_wake,
)


def _feat(*, high_auth: bool = True) -> dict[str, object]:
    c = 4 if high_auth else 0
    return {
        "pr_anchor_called_by_tests_ratio": 0.9 if high_auth else 0.0,
        "pr_anchor_called_by_tests_count": c,
        "pr_anchor_existing_prod_def_ratio": 1.0 if high_auth else 0.0,
        "top8_closed_call_assert_count": c,
        "top8_exact_prod_call_count": 2 if high_auth else 0,
        "top8_direct_or_helper_call_count": c,
        "top8_lexical_only_count": 0 if high_auth else 4,
        "top8_count": 4,
        "manifest_nontrivial_repo_fact_count": 1 if high_auth else 0,
        "s1_read_top8_file_ratio": 0.0,
        "clue_new_feature_lex_flag": 0 if high_auth else 1,
        "clue_bugfix_lex_flag": 1 if high_auth else 0,
        "clue_has_missing_explicit_path": 0,
        "clue_missing_backtick_prod_sym_count": 0,
        "r1_is_1C": 0,
    }


class TestV54Phase39OfflineSuite(unittest.TestCase):
    def test_strict_multi_clause_semantics_and_latest_report_binding(self) -> None:
        # Superseded earlier iteration had PROVEN_CONFLICT, but latest iteration has IN_SCOPE + UNKNOWN
        vr_old = {
            "pair_results": [{
                "clause_id": "C1",
                "test_id": "t::m1",
                "scope_status": "IN_SCOPE",
                "conflict_status": "PROVEN_CONFLICT",
                "weak_assertion_status": "NOT_APPLICABLE_CONFLICT",
                "caller_preserved_status": "NOT_PRESERVED",
                "impact_state": "CONFLICT",
                "extension_state": "UNKNOWN",
                "four_step_trace": {"step2_old_explicitly_modeled": True},
            }]
        }
        vr_latest = {
            "pair_results": [
                # m1: IN_SCOPE + UNKNOWN_ASSERTION -> IN_SCOPE_UNKNOWN (must neither filter nor add as conflict!)
                {
                    "clause_id": "C1",
                    "test_id": "t::m1",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "caller_preserved_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                    "extension_state": "UNKNOWN",
                    "funnel_stage": "5_drop_assertion_semantics_unmodeled",
                },
                # m_coexist: C1 is PROVED_DISJOINT_SCOPE, C2 is IN_SCOPE_UNKNOWN -> MUST NOT filter!
                {
                    "clause_id": "C1",
                    "test_id": "t::m_coexist",
                    "scope_status": "DISJOINT_SCOPE",
                    "conflict_status": "NOT_IN_SCOPE",
                    "weak_assertion_status": "NOT_IN_SCOPE",
                    "caller_preserved_status": "PRESERVED_COUNTEREVIDENCE",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "extension_state": "CLEAR_NON_OWNER",
                    "proof_scope": "ast_call_binding_exact",
                    "witness": {"resolved_callsite_count": 1},
                },
                {
                    "clause_id": "C2",
                    "test_id": "t::m_coexist",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "caller_preserved_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                    "extension_state": "UNKNOWN",
                },
                # m_param_row: DISJOINT_SCOPE on finite_table_row_exact -> row-only, MUST NOT filter whole method!
                {
                    "clause_id": "C1",
                    "test_id": "t::m_param_row",
                    "scope_status": "DISJOINT_SCOPE",
                    "conflict_status": "NOT_IN_SCOPE",
                    "weak_assertion_status": "NOT_IN_SCOPE",
                    "caller_preserved_status": "PRESERVED_COUNTEREVIDENCE",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "extension_state": "CLEAR_NON_OWNER",
                    "proof_scope": "finite_table_row_exact",
                    "witness": {"resolved_callsite_count": 2},
                },
                # m_zero_cs: DISJOINT_SCOPE with resolved_callsite_count=0 -> invalid, MUST NOT filter!
                {
                    "clause_id": "C1",
                    "test_id": "t::m_zero_cs",
                    "scope_status": "DISJOINT_SCOPE",
                    "conflict_status": "NOT_IN_SCOPE",
                    "weak_assertion_status": "NOT_IN_SCOPE",
                    "caller_preserved_status": "PRESERVED_COUNTEREVIDENCE",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "extension_state": "CLEAR_NON_OWNER",
                    "proof_scope": "ast_call_binding_exact",
                    "witness": {"resolved_callsite_count": 0},
                },
                # m_weak: WEAK_ASSERTION -> pending extension review, MUST NOT filter!
                {
                    "clause_id": "C1",
                    "test_id": "t::m_weak",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "NO_DIRECT_CONFLICT",
                    "weak_assertion_status": "WEAK_ASSERTION",
                    "caller_preserved_status": "NOT_PRESERVED_WEAK_ASSERTION",
                    "impact_state": "IN_SCOPE_WEAK_ASSERTION",
                    "extension_state": "UNKNOWN",
                },
                # m_strict_ok: all clauses PROVED_IN_SCOPE_PRESERVED & CLEAR_NON_OWNER -> CAN filter!
                {
                    "clause_id": "C1",
                    "test_id": "t::m_strict_ok",
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "NO_DIRECT_CONFLICT",
                    "weak_assertion_status": "REJECTS_BAD",
                    "caller_preserved_status": "ASSERTION_ALREADY_HANDLES_NEW_BEHAVIOR",
                    "impact_state": "EXISTING_INPUTS_PRESERVED",
                    "extension_state": "CLEAR_NON_OWNER",
                },
            ]
        }

        ev_m1 = evaluate_test_evidence_v54([vr_old, vr_latest], "t::m1")
        self.assertEqual(ev_m1["summary_state"], "IN_SCOPE_UNKNOWN")
        self.assertFalse(ev_m1["can_strictly_add_conflict"], "must not inherit superseded vr_old conflict")
        self.assertFalse(ev_m1["can_strictly_filter_addition"])

        veto_set, conf_set, by_tid = build_strict_sets_from_vrs([vr_old, vr_latest])
        self.assertEqual(conf_set, set())
        self.assertEqual(veto_set, {"t::m_strict_ok"})
        self.assertEqual(by_tid["t::m_coexist"]["filter_block_reason"], "contains_unresolved_or_unknown_clause")
        self.assertEqual(by_tid["t::m_param_row"]["filter_block_reason"], "disjoint_row_only_or_extension_unexcluded")
        self.assertEqual(by_tid["t::m_weak"]["filter_block_reason"], "weak_assertion_pending_extension_review")

    def test_unwoken_material_removal_hash_invariance(self) -> None:
        tasks = [
            ("t_woken_emp", set(), _feat(high_auth=True), {"has_any_contract_cue": False}),
            ("t_blocked_emp", set(), _feat(high_auth=False), {"has_any_contract_cue": False}),
            ("t_unwoken_nonemp", {"t::p0"}, _feat(high_auth=True), {"has_any_contract_cue": False}),
        ]
        clean_preds = {}
        poison_preds = {}
        for tid, p0, ft, cu in tasks:
            wk = decide_task_wake(
                policy_name="Q3_FourQuadrant_OnDemand_FV",
                canonical_p0=p0,
                inf_feat=ft,
                task_cues=cu,
                tau_empty=0.25,
            )
            pr1, _, _ = _apply_policy_to_task(
                policy_name="Q3_FourQuadrant_OnDemand_FV",
                canonical_p0=p0,
                inf_feat=ft,
                task_cues=cu,
                arm_pred={"t::g1"},
                verdict_map={"t::g1": "PROVEN_CONFLICT"},
                tau_empty=0.25,
                t12c_verified_adds=None,
            )
            pr2, _, _ = _apply_policy_to_task(
                policy_name="Q3_FourQuadrant_OnDemand_FV",
                canonical_p0=p0,
                inf_feat=ft,
                task_cues=cu,
                arm_pred={"t::g1"} if wk["should_wake"] else {"t::poison_fp"},
                verdict_map={"t::g1": "PROVEN_CONFLICT"} if wk["should_wake"] else {"t::poison_fp": "PROVEN_CONFLICT"},
                tau_empty=0.25,
                t12c_verified_adds=None,
            )
            clean_preds[tid] = sorted(pr1)
            poison_preds[tid] = sorted(pr2)

        self.assertEqual(_sha256_canonical_obj(clean_preds), _sha256_canonical_obj(poison_preds))
        self.assertEqual(clean_preds["t_unwoken_nonemp"], ["t::p0"])
        self.assertEqual(clean_preds["t_blocked_emp"], [])

    def test_exact_sign_flip_and_discordant_binomial(self) -> None:
        # 5 wins of +1.0, 0 losses -> exact two-sided p = 2 / 32 = 0.0625
        c = exact_or_mc_paired_contrast([1.0] * 5 + [0.0] * 15, task_ids=[f"t{i}" for i in range(20)])
        self.assertEqual(c["p_method"], "exact_sign_flip_2pow5")
        self.assertAlmostEqual(c["p_two_sided"], 2.0 / 32.0, places=6)

        # 4 discordant pairs all in one direction -> 2 * (1 / 16) = 0.125
        b = exact_discordant_binomial_test(
            {"n1": True, "n2": True, "n3": True, "n4": True, "n5": True},
            {"n1": False, "n2": False, "n3": False, "n4": False, "n5": True},
        )
        self.assertEqual(b["discordant_total"], 4)
        self.assertAlmostEqual(b["exact_binomial_p_two_sided"], 0.125, places=6)

    def test_c5_saved_static_obligation_checker(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = root / "ws"
            (ws / "tests").mkdir(parents=True)
            (ws / "tests/test_u.py").write_text(
                "import pytest\n"
                "@pytest.mark.parametrize('x', [1, 2])\n"
                "def test_table(x):\n"
                "    assert x > 0\n"
                "def test_no_ref():\n"
                "    assert 1 == 1\n",
                encoding="utf-8",
            )
            sd = root / "scratch"
            sd.mkdir()
            (sd / "obligation_matrix.json").write_text(
                json.dumps({
                    "cells": {
                        "tests/test_u.py::test_table": {
                            "C1": {
                                "impact_state": "EXISTING_INPUTS_PRESERVED",
                                "extension_state": "CLEAR_OWNER",
                                "witness_or_ref": "tests/test_u.py:2-4 parametrize table hosts new x case.",
                            }
                        },
                        "tests/test_u.py::test_no_ref": {
                            "C1": {
                                "impact_state": "EXISTING_INPUTS_PRESERVED",
                                "extension_state": "CLEAR_OWNER",
                                "witness_or_ref": "No line numbers saved here.",
                            }
                        },
                    }
                }),
                encoding="utf-8",
            )
            cache: dict[Path, ast.Module | None] = {}
            ok_res = verify_c5_saved_static_obligation(
                repo_root=ws,
                test_id="tests/test_u.py::test_table",
                ctrl_scratch_dir=sd,
                ctrl_raw_response='{"add": ["tests/test_u.py::test_table"], "remove": []}',
                ast_cache=cache,
            )
            self.assertTrue(ok_res["accepted"])

            miss_res = verify_c5_saved_static_obligation(
                repo_root=ws,
                test_id="tests/test_u.py::test_no_ref",
                ctrl_scratch_dir=sd,
                ctrl_raw_response='{"add": ["tests/test_u.py::test_no_ref"], "remove": []}',
                ast_cache=cache,
            )
            self.assertFalse(miss_res["accepted"])
            self.assertEqual(miss_res["reason"], "missing_saved_line_source_ref")


if __name__ == "__main__":
    unittest.main()
