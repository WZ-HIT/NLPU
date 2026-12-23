"""Phase 2.1 regression test suite covering Fixes A, B, C, D and the 9-stage verification funnel."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from experiment.openspec_routed.v53_factorial_runner import FV_RUNTIME_DIR, extract_v53_scratch_telemetry
from public_v53 import (  # type: ignore
    SPEC_ENGINE_VERSION,
    model_tests_for_contract,
    validate_contract_document,
)
from public_v53_verify import VERIFY_ENGINE_VERSION, run_machine_verification  # type: ignore


class TestV53Phase21Hardening(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-v53-p21-")
        self.ws = Path(self._tmp.name)
        (self.ws / "pkg").mkdir()
        (self.ws / "tests").mkdir()

        (self.ws / "pkg/formatter.py").write_text(
            "class BaseFormatter:\n"
            "    def set_locale(self, flag=False):\n"
            "        self.flag = flag\n\n"
            "class EngFormatter(BaseFormatter):\n"
            "    def __init__(self, unit='', places=None, useLocale=False):\n"
            "        self.unit = unit\n"
            "        self.places = places\n"
            "        self.useLocale = useLocale\n\n"
            "    def __call__(self, x, pos=None):\n"
            "        return f'{x}{self.unit}'\n\n"
            "    def format_data(self, value):\n"
            "        return str(value)\n\n"
            "def compute_metric(x, scale=1):\n"
            "    return x * scale\n",
            encoding="utf-8",
        )

        (self.ws / "tests/test_formatter.py").write_text(
            "import pytest\n"
            "import numpy.testing as npt\n"
            "import pandas._testing as tm\n"
            "from sklearn.utils._testing import assert_almost_equal\n"
            "from pkg.formatter import EngFormatter, compute_metric\n\n"
            "def test_zero_callsite_indirect_fixture(custom_runner):\n"
            "    out = custom_runner.execute(100)\n"
            "    assert out == '100'\n\n"
            "def test_ctor_only():\n"
            "    fmt = EngFormatter(unit='Hz', useLocale=True)\n"
            "    assert fmt is not None\n\n"
            "def test_tracked_dunder_call():\n"
            "    fmt = EngFormatter(unit='Hz')\n"
            "    res = fmt(1000)\n"
            "    assert res == '1000Hz'\n\n"
            "def test_ambiguous_callable_param(maybe_fmt):\n"
            "    res = maybe_fmt(1000)\n"
            "    assert res == '1000Hz'\n\n"
            "def test_all_wrapper_origins():\n"
            "    a = compute_metric(3)\n"
            "    npt.assert_allclose(a, 3.0, rtol=1e-5)\n"
            "    npt.assert_array_equal(a, [3])\n"
            "    assert_almost_equal(a, 3.0, decimal=4)\n"
            "    tm.assert_series_equal(a, a)\n"
            "    tm.assert_frame_equal(a, a)\n"
            "    tm.assert_equal(a, [3])\n\n"
            "class TestDjangoWrappers:\n"
            "    def test_seq_and_qs_wrappers(self):\n"
            "        r = compute_metric(5)\n"
            "        self.assertSequenceEqual(r, [5])\n"
            "        self.assertQuerySetEqual(r, ['5'])\n\n"
            "def test_tuple_unpack_origin():\n"
            "    first, second = compute_metric(4)\n"
            "    npt.assert_allclose(first, 4.0)\n\n"
            "def test_unlinked_other_var_no_false_conflict():\n"
            "    _ = compute_metric(2)\n"
            "    unrelated_flag = 1\n"
            "    assert unrelated_flag == 1\n\n"
            "def test_weak_int_range():\n"
            "    val = compute_metric(2)\n"
            "    assert val > 0\n\n"
            "def test_weak_raises_without_message():\n"
            "    with pytest.raises(ValueError):\n"
            "        compute_metric(-1)\n\n"
            "def test_compliant_narrower_new_behavior():\n"
            "    val = compute_metric(2)\n"
            "    assert val >= 10\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fix_a_zero_callsite_never_emits_disjoint_or_support_exclusion(self) -> None:
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C1",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "EngFormatter useLocale default changes.",
                        "provenance": {"task_quote": "EngFormatter useLocale"},
                        "target_anchor": {"symbol": "EngFormatter.__init__", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {
                            "default_change_state": "CHANGED",
                            "param_bindings": [{"param": "useLocale", "mode": "omitted"}],
                        },
                        "old_behavior": {"kind": "bool_eq", "value": False},
                        "new_behavior": {"kind": "bool_eq", "value": True},
                    }
                ]
            },
            repo_root=self.ws,
        )
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_zero_callsite_indirect_fixture"],
            contract_doc=c_doc,
        )
        tm = models["test_models"][0]
        self.assertEqual(tm["extension_role_hint"], "UNKNOWN")

        rep = run_machine_verification(contract_doc=c_doc, test_models_doc=models)
        pr = rep["pair_results"][0]
        self.assertEqual(pr["scope_status"], "UNKNOWN")
        self.assertNotEqual(pr["scope_status"], "DISJOINT_SCOPE")
        self.assertEqual(pr["four_step_trace"]["aborted_at"], "no_target_callsite_found")
        self.assertNotEqual(
            rep["per_test_summary"]["tests/test_formatter.py::test_zero_callsite_indirect_fixture"]["overall_recommendation"],
            "SUPPORT_EXCLUSION",
        )
        self.assertEqual(rep["verification_metrics"]["zero_callsite_disjoint_violation_count"], 0)
        self.assertTrue(rep["verification_funnel"]["conservation_ok"])

    def test_fix_a_constructor_vs_dunder_call_strict_separation_and_ambiguity(self) -> None:
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_init",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "EngFormatter.__init__ explicit useLocale.",
                        "provenance": {"task_quote": "EngFormatter.__init__"},
                        "target_anchor": {"symbol": "EngFormatter.__init__", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {
                            "default_change_state": "NEW_OPTIONAL",
                            "param_bindings": [{"param": "useLocale", "mode": "explicit_eq", "value": True}],
                        },
                        "new_behavior": {"kind": "no_exception"},
                    },
                    {
                        "clause_id": "C_call",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "EngFormatter.__call__ formatting change.",
                        "provenance": {"task_quote": "EngFormatter.__call__"},
                        "target_anchor": {"symbol": "EngFormatter.__call__", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "str_eq", "value": "1000Hz"},
                        "new_behavior": {"kind": "str_eq", "value": "1 kHz"},
                    },
                ]
            },
            repo_root=self.ws,
        )
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=[
                "tests/test_formatter.py::test_ctor_only",
                "tests/test_formatter.py::test_tracked_dunder_call",
                "tests/test_formatter.py::test_ambiguous_callable_param",
            ],
            contract_doc=c_doc,
        )
        rep = run_machine_verification(contract_doc=c_doc, test_models_doc=models)
        by_pair = {(p["clause_id"], p["test_id"]): p for p in rep["pair_results"]}

        # 1. `test_ctor_only` calls `EngFormatter(..., useLocale=True)`:
        #    MUST match `C_init` (`IN_SCOPE`) and MUST NOT match `C_call` (`UNKNOWN` zero callsite)!
        self.assertEqual(by_pair[("C_init", "tests/test_formatter.py::test_ctor_only")]["scope_status"], "IN_SCOPE")
        self.assertEqual(by_pair[("C_call", "tests/test_formatter.py::test_ctor_only")]["scope_status"], "UNKNOWN")
        self.assertEqual(
            by_pair[("C_call", "tests/test_formatter.py::test_ctor_only")]["four_step_trace"]["aborted_at"],
            "no_target_callsite_found",
        )

        # 2. `test_tracked_dunder_call` constructs `fmt = EngFormatter(unit='Hz')` (`useLocale` omitted -> disjoint from `C_init`)
        #    and calls `res = fmt(1000)` -> MUST match `C_call` and prove conflict `'1000Hz'` vs `'1 kHz'`!
        self.assertEqual(
            by_pair[("C_init", "tests/test_formatter.py::test_tracked_dunder_call")]["scope_status"],
            "DISJOINT_SCOPE",
        )
        # Without Z3 runtime_dir on open strings -> honest `FINITE_SAMPLE_CONFLICT_WITNESS`;
        # With Z3 runtime_dir -> bounded SMT `PROVEN_CONFLICT` (Fix D strict separation)!
        self.assertEqual(
            by_pair[("C_call", "tests/test_formatter.py::test_tracked_dunder_call")]["conflict_status"],
            "FINITE_SAMPLE_CONFLICT_WITNESS",
        )
        if FV_RUNTIME_DIR.is_dir():
            rep_z3 = run_machine_verification(
                contract_doc=c_doc,
                test_models_doc=models,
                runtime_dir=str(FV_RUNTIME_DIR),
            )
            by_pair_z3 = {(p["clause_id"], p["test_id"]): p for p in rep_z3["pair_results"]}
            self.assertEqual(
                by_pair_z3[("C_call", "tests/test_formatter.py::test_tracked_dunder_call")]["conflict_status"],
                "PROVEN_CONFLICT",
            )

        # 3. `test_ambiguous_callable_param` calls untracked fixture `maybe_fmt(1000)` -> AMBIGUOUS -> `UNKNOWN`!
        self.assertEqual(
            by_pair[("C_call", "tests/test_formatter.py::test_ambiguous_callable_param")]["scope_status"],
            "UNKNOWN",
        )
        self.assertEqual(
            by_pair[("C_call", "tests/test_formatter.py::test_ambiguous_callable_param")]["four_step_trace"]["aborted_at"],
            "ambiguous_target_binding",
        )

    def test_fix_b_wrapper_origin_binding_vs_unmodeled_tolerance_semantics(self) -> None:
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_metric",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "compute_metric returns 99.",
                        "provenance": {"task_quote": "compute_metric returns 99"},
                        "target_anchor": {"symbol": "compute_metric", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 3},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 99},
                    }
                ]
            },
            repo_root=self.ws,
        )
        tids = [
            "tests/test_formatter.py::test_all_wrapper_origins",
            "tests/test_formatter.py::TestDjangoWrappers.test_seq_and_qs_wrappers",
            "tests/test_formatter.py::test_tuple_unpack_origin",
        ]
        models = model_tests_for_contract(repo_root=self.ws, raw_test_ids=tids, contract_doc=c_doc)
        self.assertEqual(models["modeling_metrics"]["origin_bound_method_count"], 3)
        self.assertEqual(models["modeling_metrics"]["origin_semantics_modeled_method_count"], 0)

        # Verify every wrapper assertion bound `verified_origin` while keeping semantics unmodeled (`UNKNOWN`)
        tm0_asserts = models["test_models"][0]["execution_instances"][0]["assertions"]
        self.assertEqual(len(tm0_asserts), 6)
        self.assertTrue(all(a["verified_origin"] is not None for a in tm0_asserts))

        rep = run_machine_verification(contract_doc=c_doc, test_models_doc=models)
        for pr in rep["pair_results"]:
            self.assertEqual(pr["scope_status"], "IN_SCOPE")
            self.assertEqual(pr["conflict_status"], "UNKNOWN")
            self.assertEqual(pr["funnel_stage"], "5_drop_assertion_semantics_unmodeled")
            self.assertTrue(pr["four_step_trace"]["assertion_origin_bound"])
            self.assertFalse(pr["four_step_trace"]["assertion_semantics_modeled"])
        self.assertEqual(rep["verification_funnel"]["stage5_assertion_origin_bound_pairs"], 3)
        self.assertEqual(rep["verification_funnel"]["stage5b_assertion_semantics_modeled_pairs"], 0)

    def test_synthetic_weak_assertions_and_zero_false_conflict_on_compliant_or_unmodeled_old(self) -> None:
        # 1. Weak integer range `assert val > 0` when New requires `val >= 10` (`val = 1` passes old assert, violates New!)
        c_range = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_int",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "compute_metric must be >= 10.",
                        "provenance": {"task_quote": "must be >= 10"},
                        "target_anchor": {"symbol": "compute_metric", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 2},
                        "new_behavior": {"kind": "int_cmp", "op": ">=", "value": 10},
                        "bad_behaviors": [{"kind": "int_cmp", "op": "==", "value": 2}],
                    }
                ]
            },
            repo_root=self.ws,
        )
        m_weak = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=[
                "tests/test_formatter.py::test_weak_int_range",
                "tests/test_formatter.py::test_compliant_narrower_new_behavior",
                "tests/test_formatter.py::test_unlinked_other_var_no_false_conflict",
            ],
            contract_doc=c_range,
        )
        # For `test_compliant_narrower_new_behavior`, also check narrower `New: val == 15` against `assert val >= 10`
        c_narrow = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_narrow",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "compute_metric returns 15 (>= 10).",
                        "provenance": {"task_quote": "returns 15"},
                        "target_anchor": {"symbol": "compute_metric", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 12},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 15},
                    }
                ]
            },
            repo_root=self.ws,
        )
        rep_weak = run_machine_verification(contract_doc=c_range, test_models_doc=m_weak)
        by_tid = {p["test_id"]: p for p in rep_weak["pair_results"]}
        self.assertEqual(by_tid["tests/test_formatter.py::test_weak_int_range"]["weak_assertion_status"], "WEAK_ASSERTION")
        self.assertLess(
            by_tid["tests/test_formatter.py::test_weak_int_range"]["witness"]["faulty_outcome_accepted_by_old_assertion"]["value"],
            10,
        )
        # Unlinked assertion on `unrelated_flag == 1` MUST NOT be falsely proven as a conflict with `compute_metric >= 10`!
        self.assertEqual(
            by_tid["tests/test_formatter.py::test_unlinked_other_var_no_false_conflict"]["conflict_status"],
            "UNKNOWN",
        )
        self.assertEqual(rep_weak["verification_metrics"]["proven_conflict_count"], 0)

        m_comp = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_compliant_narrower_new_behavior"],
            contract_doc=c_narrow,
        )
        rep_comp = run_machine_verification(contract_doc=c_narrow, test_models_doc=m_comp)
        self.assertEqual(rep_comp["pair_results"][0]["conflict_status"], "NO_DIRECT_CONFLICT")
        self.assertEqual(rep_comp["verification_metrics"]["four_step_conflict_total_count"], 0)

        # 2. Weak `pytest.raises(ValueError)` without message check when New requires `ValueError("invalid token")`
        c_exc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_exc",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Raise ValueError with 'invalid token'.",
                        "provenance": {"task_quote": "ValueError invalid token"},
                        "target_anchor": {"symbol": "compute_metric", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "raises", "exc_type": "ValueError"},
                        "new_behavior": {
                            "kind": "raises",
                            "exc_type": "ValueError",
                            "msg_pred": {"kind": "str_contains", "value": "invalid token"},
                        },
                        "bad_behaviors": [
                            {
                                "kind": "raises",
                                "exc_type": "ValueError",
                                "msg_pred": {"kind": "str_eq", "value": "wrong legacy message"},
                            }
                        ],
                    }
                ]
            },
            repo_root=self.ws,
        )
        m_exc = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_weak_raises_without_message"],
            contract_doc=c_exc,
        )
        rep_exc = run_machine_verification(contract_doc=c_exc, test_models_doc=m_exc)
        self.assertEqual(rep_exc["pair_results"][0]["weak_assertion_status"], "WEAK_ASSERTION")

        # 3. Fix D: Unmodeled `Old(C_k)` MUST degrade to `HYPOTHETICAL_CONFLICT_NO_OLD_MODEL` (never `PROVEN_CONFLICT`!)
        c_no_old = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_no_old",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "compute_metric returns 5 without explicit old model.",
                        "provenance": {"task_quote": "returns 5"},
                        "target_anchor": {"symbol": "compute_metric", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "unmodeled"},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 5},
                    }
                ]
            },
            repo_root=self.ws,
        )
        m_no_old = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_compliant_narrower_new_behavior"],
            contract_doc=c_no_old,
        )
        rep_no_old = run_machine_verification(contract_doc=c_no_old, test_models_doc=m_no_old)
        pr_no_old = rep_no_old["pair_results"][0]
        self.assertEqual(pr_no_old["conflict_status"], "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL")
        self.assertEqual(pr_no_old["impact_state"], "UNKNOWN")
        self.assertEqual(rep_no_old["verification_metrics"]["proven_conflict_count"], 0)
        self.assertEqual(rep_no_old["verification_metrics"]["finite_sample_conflict_witness_count"], 0)
        self.assertEqual(rep_no_old["verification_metrics"]["hypothetical_conflict_no_old_model_count"], 1)

    def test_fix_c_multiround_telemetry_deduplicates_identical_report_hashes_and_reconciles(self) -> None:
        scratch = self.ws / "scratch_sim"
        scratch.mkdir()

        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C1",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "EngFormatter.__call__ returns 1 kHz.",
                        "provenance": {"task_quote": "1 kHz"},
                        "target_anchor": {"symbol": "EngFormatter.__call__", "file_path": "pkg/formatter.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "str_eq", "value": "1000Hz"},
                        "new_behavior": {"kind": "str_eq", "value": "1 kHz"},
                    }
                ]
            },
            repo_root=self.ws,
        )
        (scratch / "validated_contract.json").write_text(json.dumps(c_doc), encoding="utf-8")

        m_r1 = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_ctor_only"],
            contract_doc=c_doc,
        )
        m_r2 = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_formatter.py::test_tracked_dunder_call"],
            contract_doc=c_doc,
        )
        (scratch / "test_models_r1.json").write_text(json.dumps(m_r1), encoding="utf-8")
        (scratch / "test_models_r2.json").write_text(json.dumps(m_r2), encoding="utf-8")

        vr_r1 = run_machine_verification(
            contract_doc=c_doc,
            test_models_doc=m_r1,
            runtime_dir=str(FV_RUNTIME_DIR) if FV_RUNTIME_DIR.is_dir() else None,
        )
        vr_r2 = run_machine_verification(
            contract_doc=c_doc,
            test_models_doc=m_r2,
            runtime_dir=str(FV_RUNTIME_DIR) if FV_RUNTIME_DIR.is_dir() else None,
        )
        (scratch / "verification_report_r1.json").write_text(json.dumps(vr_r1), encoding="utf-8")
        (scratch / "verification_report.json").write_text(json.dumps(vr_r2), encoding="utf-8")
        # Save an exact duplicate copy of `vr_r2` under a 3rd filename to test SHA-256 deduplication!
        shutil.copy2(scratch / "verification_report.json", scratch / "verification_report_backup.json")

        def _compact_and_sha(vr: dict) -> tuple[list[dict], str]:
            cp = [
                {
                    "clause_id": p["clause_id"],
                    "test_id": p["test_id"],
                    "scope_status": p["scope_status"],
                    "conflict_status": p["conflict_status"],
                    "weak_assertion_status": p["weak_assertion_status"],
                    "caller_preserved_status": p["caller_preserved_status"],
                    "impact_state": p["impact_state"],
                    "extension_state": p["extension_state"],
                    "joint_decision": p["joint_decision"],
                    "funnel_stage": p.get("funnel_stage"),
                }
                for p in vr["pair_results"]
            ]
            sha = hashlib.sha256(
                json.dumps(cp, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            return cp, sha

        cp1, sha1 = _compact_and_sha(vr_r1)
        cp2, sha2 = _compact_and_sha(vr_r2)
        events = [
            {
                "event": "model_tests",
                "modeler_version": SPEC_ENGINE_VERSION,
                "modeled_test_ids": ["tests/test_formatter.py::test_ctor_only"],
                "origin_bound_test_ids": [],
            },
            {
                "event": "machine_verify_check",
                "verifier_version": VERIFY_ENGINE_VERSION,
                "report_sha256": sha1,
                "satisfiability_rate": 1.0,
                "compact_pairs": cp1,
            },
            {
                "event": "model_tests",
                "modeler_version": SPEC_ENGINE_VERSION,
                "modeled_test_ids": ["tests/test_formatter.py::test_tracked_dunder_call"],
                "origin_bound_test_ids": ["tests/test_formatter.py::test_tracked_dunder_call"],
            },
            {
                "event": "machine_verify_check",
                "verifier_version": VERIFY_ENGINE_VERSION,
                "report_sha256": sha2,
                "satisfiability_rate": 1.0,
                "compact_pairs": cp2,
            },
        ]
        (scratch / ".v53_telemetry.jsonl").write_text(
            "\n".join(json.dumps(e) for e in events) + "\n",
            encoding="utf-8",
        )

        telem = extract_v53_scratch_telemetry(scratch, ["tests/test_formatter.py::test_tracked_dunder_call"])
        self.assertEqual(telem["modeler_version"], SPEC_ENGINE_VERSION)
        self.assertEqual(telem["searched_candidate_method_count"], 2)
        self.assertEqual(telem["origin_bound_method_count"], 1)
        self.assertEqual(telem["verifier_invocation_count"], 2)
        self.assertEqual(telem["saved_verification_report_file_count"], 3)
        self.assertEqual(telem["unique_verification_report_hash_count"], 2)
        self.assertEqual(telem["duplicate_saved_report_files_deduplicated"], 1)
        self.assertTrue(telem["ledger_reconciliation"]["reconciled"])
        self.assertEqual(len(telem["per_round_verification_results"]), 2)
        self.assertEqual(telem["deduplicated_pair_summary"]["pair_count"], 2)
        if FV_RUNTIME_DIR.is_dir():
            self.assertEqual(telem["proven_conflict_formal_count"], 1)
            self.assertEqual(telem["finite_sample_conflict_witness_count"], 0)
        else:
            self.assertEqual(telem["finite_sample_conflict_witness_count"], 1)
        self.assertEqual(telem["post_verify_research_rounds"], 1)
        self.assertEqual(telem["post_verify_new_candidate_count"], 1)


if __name__ == "__main__":
    unittest.main()
