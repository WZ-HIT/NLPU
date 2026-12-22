"""Offline unit tests for `public_v53` (contracts, modeler, identity, obligations) and `public_v53_verify` (4-step verifier)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
PUBLIC_V5_DIR = BATCH_DIR / "public_v5"
for _p in (str(BATCH_DIR), str(PUBLIC_V5_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as v5_id_res  # type: ignore
from public_v53 import (  # type: ignore
    init_obligation_matrix,
    model_tests_for_contract,
    resolve_test_identities,
    update_obligation_matrix,
    validate_contract_document,
)
from public_v53_verify import run_machine_verification  # type: ignore


class TestV53SpecAndVerifier(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-v53-spec-")
        self.ws = Path(self._tmp.name)
        (self.ws / "pkg").mkdir()
        (self.ws / "tests").mkdir()

        # Production module with default argument, warning/string function, and parser
        (self.ws / "pkg/core.py").write_text(
            "def parse(value, strict=False):\n"
            "    return 1 if value == 'a' else 2\n\n"
            "def format_warn(db_alias='default'):\n"
            "    return f'Could not connect to {db_alias}.'\n",
            encoding="utf-8",
        )
        # Cross-file base test class + subclass + parametrized owner + downstream caller
        (self.ws / "tests/base_suite.py").write_text(
            "class BaseParserSuite:\n"
            "    def _check_val(self, res, exp):\n"
            "        assert res == exp\n\n"
            "    def test_inherited_contract(self):\n"
            "        out = parse('a')\n"
            "        self._check_val(out, 1)\n",
            encoding="utf-8",
        )
        (self.ws / "tests/test_core.py").write_text(
            "import pytest\n"
            "from pkg.core import parse, format_warn\n"
            "from tests.base_suite import BaseParserSuite\n\n"
            "class TestConcreteParser(BaseParserSuite):\n"
            "    pass\n\n"
            "@pytest.mark.parametrize('value, expected', [('a', 1), ('b', 2)])\n"
            "def test_parse(value, expected):\n"
            "    res = parse(value)\n"
            "    assert res == expected\n\n"
            "def test_downstream_report():\n"
            "    res = parse('a')\n"
            "    assert res == 1\n\n"
            "def test_warn_substring():\n"
            "    msg = format_warn()\n"
            "    assert 'Could not connect to default' in msg\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_identity_resolver_matches_public_v5_including_cross_file_mro(self) -> None:
        raw = [
            "tests/test_core.py::TestConcreteParser.test_inherited_contract",
            "tests/test_core.py::test_parse[a-1]",
            "tests/base_suite.py::BaseParserSuite._check_val",
            "tests/nonexistent.py::test_x",
        ]
        v53_res = resolve_test_identities(self.ws, raw)
        self.assertEqual(
            v53_res["canonical_ids"],
            [
                "tests/base_suite.py::BaseParserSuite.test_inherited_contract",
                "tests/test_core.py::test_parse",
            ],
        )
        # Check parity on clean non-bracket raw list against `public_v5/identity_resolver.py`
        raw_clean = [
            "tests/test_core.py::TestConcreteParser.test_inherited_contract",
            "tests/test_core.py::test_parse",
            "tests/base_suite.py::BaseParserSuite._check_val",
        ]
        v5_res = v5_id_res.resolve_test_identity_list(self.ws, raw_clean)
        self.assertEqual(
            resolve_test_identities(self.ws, raw_clean)["canonical_ids"],
            v5_res["canonical_p0"],
        )

    def test_four_step_conflict_blocks_contradictory_new_spec_vacuity(self) -> None:
        """Problem 3 Fix: `New(x) = (x > 10) ^ (x < 5)` MUST return `UNKNOWN`, never `PROVEN_CONFLICT`."""
        contradictory_contract = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_bad",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Contradictory numeric spec.",
                        "provenance": {"task_quote": "return >10 and <5", "workspace_file": "pkg/core.py", "start_line": 1, "end_line": 2},
                        "target_anchor": {"symbol": "parse", "file_path": "pkg/core.py"},
                        "scope_predicate": {
                            "default_change_state": "PRESERVED",
                            "param_bindings": [{"param": "value", "mode": "explicit_eq", "value": "a"}],
                        },
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 1},
                        "new_behavior": {
                            "kind": "all_of",
                            "predicates": [
                                {"kind": "int_cmp", "op": ">", "value": 10},
                                {"kind": "int_cmp", "op": "<", "value": 5},
                            ],
                        },
                    }
                ]
            },
            repo_root=self.ws,
        )
        self.assertTrue(contradictory_contract["ok"])
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_core.py::test_downstream_report"],
            contract_doc=contradictory_contract,
        )
        rep = run_machine_verification(contract_doc=contradictory_contract, test_models_doc=models)
        pr = rep["pair_results"][0]
        self.assertEqual(pr["conflict_status"], "UNKNOWN")
        self.assertEqual(pr["four_step_trace"]["aborted_at"], "step3_unsatisfiable_new_spec")
        self.assertEqual(rep["verification_metrics"]["proven_conflict_count"], 0)

    def test_four_step_conflict_proves_genuine_conflict_including_1hop_helper(self) -> None:
        valid_contract = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C1",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "parse('a') now returns 99 instead of 1.",
                        "provenance": {"task_quote": "parse('a') returns 99"},
                        "target_anchor": {"symbol": "parse", "file_path": "pkg/core.py"},
                        "scope_predicate": {
                            "default_change_state": "PRESERVED",
                            "param_bindings": [{"param": "value", "mode": "explicit_eq", "value": "a"}],
                        },
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 1},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 99},
                    }
                ]
            },
            repo_root=self.ws,
        )
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_core.py::TestConcreteParser.test_inherited_contract"],
            contract_doc=valid_contract,
        )
        self.assertEqual(models["modeling_metrics"]["origin_bound_method_count"], 1)
        rep = run_machine_verification(contract_doc=valid_contract, test_models_doc=models)
        pr = rep["pair_results"][0]
        self.assertIn(pr["conflict_status"], {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"})
        self.assertEqual(pr["impact_state"], "CONFLICT")
        self.assertEqual(pr["joint_decision"], "HIGH_PRIORITY_LOCALIZE_AND_PROTECT")

    def test_weak_assertion_generates_replay_verified_counterexample(self) -> None:
        """Django #13032 pattern: `assertIn` without trailing dot accepts faulty string ending in `.`."""
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_dot",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Remove trailing period from format_warn.",
                        "provenance": {"task_quote": "Remove trailing period"},
                        "target_anchor": {"symbol": "format_warn", "file_path": "pkg/core.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "str_endswith", "value": "."},
                        "new_behavior": {
                            "kind": "all_of",
                            "predicates": [
                                {"kind": "str_contains", "value": "Could not connect to default"},
                                {"kind": "str_not_endswith", "value": "."},
                            ],
                        },
                    }
                ]
            },
            repo_root=self.ws,
        )
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_core.py::test_warn_substring"],
            contract_doc=c_doc,
        )
        rep = run_machine_verification(contract_doc=c_doc, test_models_doc=models)
        pr = rep["pair_results"][0]
        self.assertEqual(pr["conflict_status"], "NO_DIRECT_CONFLICT")
        self.assertEqual(pr["weak_assertion_status"], "WEAK_ASSERTION")
        bad_val = pr["witness"]["faulty_outcome_accepted_by_old_assertion"]["value"]
        self.assertIn("Could not connect to default", bad_val)
        self.assertTrue(bad_val.endswith("."))

    def test_2d_impact_extension_protects_parametrize_owner_when_existing_rows_preserved(self) -> None:
        """Problem 4 Fix: `parse('c') == 3` leaves `('a', 1), ('b', 2)` preserved, yet NEVER excludes `test_parse`!"""
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C_ext",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Support parse('c') == 3.",
                        "provenance": {"task_quote": "parse('c') == 3"},
                        "target_anchor": {"symbol": "parse", "file_path": "pkg/core.py"},
                        "scope_predicate": {
                            "default_change_state": "PRESERVED",
                            "param_bindings": [{"param": "value", "mode": "explicit_eq", "value": "c"}],
                        },
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 3},
                    }
                ]
            },
            repo_root=self.ws,
        )
        models = model_tests_for_contract(
            repo_root=self.ws,
            raw_test_ids=["tests/test_core.py::test_parse"],
            contract_doc=c_doc,
        )
        rep = run_machine_verification(contract_doc=c_doc, test_models_doc=models)
        pr = rep["pair_results"][0]
        self.assertEqual(pr["scope_status"], "DISJOINT_SCOPE")
        self.assertEqual(pr["impact_state"], "EXISTING_INPUTS_PRESERVED")
        self.assertEqual(pr["extension_state"], "CLEAR_OWNER")
        self.assertEqual(pr["caller_preserved_status"], "EXISTING_ROWS_PRESERVED_BUT_EXTENSION_OWNER")
        self.assertEqual(pr["joint_decision"], "RETAIN_AND_CHECK_IN_PLACE_EXTENSION")
        self.assertNotEqual(rep["per_test_summary"]["tests/test_core.py::test_parse"]["overall_recommendation"], "SUPPORT_EXCLUSION")

    def test_obligation_matrix_enforces_max_3_iterations_and_terminal_states(self) -> None:
        c_doc = validate_contract_document(
            {
                "clauses": [
                    {
                        "clause_id": "C1",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Add parse('c').",
                        "provenance": {"task_quote": "Add parse('c')"},
                        "target_anchor": {"symbol": "parse"},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 3},
                    }
                ]
            }
        )
        mat = init_obligation_matrix(validated_contract=c_doc, initial_p0=[])
        for _ in range(3):
            r = update_obligation_matrix(mat, advance_iteration=True)
            self.assertTrue(r["ok"])
            mat = r["matrix"]
        # 4th iteration advance MUST fail closed
        r4 = update_obligation_matrix(mat, advance_iteration=True)
        self.assertFalse(r4["ok"])
        self.assertTrue(r4["summary"]["ready_to_finalize"])


if __name__ == "__main__":
    unittest.main()
