"""Unit tests for deterministic deep-leaf AST edit-mechanism & responsibility-allocation classifiers."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v52_responsibility_reverse_analysis import (
    _analyze_method_name_granularity,
    _auroc_mann_whitney,
    _compute_file_convention_profile,
    classify_modified_test_ast,
)


class TestV52ResponsibilityReverseAnalysis(unittest.TestCase):
    def test_m1_direct_and_indirect_assertion_conflict(self) -> None:
        old_s = "def test_calc():\n    res = calc(-1)\n    assert res == -1\n"
        new_s = "def test_calc():\n    with pytest.raises(ValueError):\n        calc(-1)\n"
        res = classify_modified_test_ast(old_s, new_s)
        self.assertEqual(res["mechanism"], "M1_EXISTING_ASSERTION_CONFLICT")
        self.assertFalse(res["old_assertions_preserved"])

        # Indirect expected-value variable conflict (`expected_hash` referenced in `assert`)
        old_ind = "def test_schema():\n    expected_hash = 'aaa'\n    assert get_hash() == expected_hash\n"
        new_ind = "def test_schema():\n    expected_hash = 'bbb'\n    assert get_hash() == expected_hash\n"
        res_ind = classify_modified_test_ast(old_ind, new_ind)
        self.assertEqual(res_ind["mechanism"], "M1_EXISTING_ASSERTION_CONFLICT")
        self.assertEqual(res_ind["sub_mechanism"], "M1b_indirect_expected_var_conflict")

    def test_m2_call_or_mock_migration_with_preserved_assertions(self) -> None:
        old_s = "def test_req(self):\n    r = FormRequest('http://a.com')\n    assert r.url == 'http://a.com'\n"
        new_s = "def test_req(self):\n    r = CustomRequest('http://a.com')\n    assert r.url == 'http://a.com'\n"
        res = classify_modified_test_ast(old_s, new_s)
        self.assertEqual(res["mechanism"], "M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION")
        self.assertTrue(res["old_assertions_preserved"])

    def test_m3_parametrize_table_append(self) -> None:
        old_s = "@pytest.mark.parametrize('x', [1, 2])\ndef test_p(x):\n    assert f(x) == x\n"
        new_s = "@pytest.mark.parametrize('x', [1, 2, 3])\ndef test_p(x):\n    assert f(x) == x\n"
        res = classify_modified_test_ast(old_s, new_s)
        self.assertEqual(res["mechanism"], "M3_PARAM_OR_CASE_TABLE_APPEND")
        self.assertTrue(res["old_assertions_preserved"])

    def test_m4_nested_and_instrumented_inplace_assertion_append(self) -> None:
        # Nested loop pure append (M4a)
        old_loop = "def test_fmt():\n    for x in items:\n        assert fmt(x) == '1'\n"
        new_loop = "def test_fmt():\n    for x in items:\n        assert fmt(x) == '1'\n        assert fmt_data(x) == '1'\n"
        res1 = classify_modified_test_ast(old_loop, new_loop)
        self.assertEqual(res1["mechanism"], "M4_INPLACE_ASSERTION_OR_STANZA_APPEND")
        self.assertEqual(res1["sub_mechanism"], "M4a_same_call_postcondition_assert_append")

        # New sub-call + assert stanza append (M4b)
        old_st = "def test_inherited(self):\n    reqs = self.conman.from_spider(s)\n    assert reqs\n"
        new_st = (
            "def test_inherited(self):\n"
            "    reqs = self.conman.from_spider(s)\n"
            "    assert reqs\n"
            "    reqs_empty = self.conman.from_spider(empty_s)\n"
            "    assert reqs_empty == []\n"
        )
        res2 = classify_modified_test_ast(old_st, new_st)
        self.assertEqual(res2["mechanism"], "M4_INPLACE_ASSERTION_OR_STANZA_APPEND")
        self.assertEqual(res2["sub_mechanism"], "M4b_new_subcall_and_assert_stanza_append")

        # Instrumented call capture + new assertion append (M4c)
        old_inst = "def test_cmd(self):\n    call_command('squash', verbosity=0)\n    assert os.path.exists(f)\n"
        new_inst = (
            "def test_cmd(self):\n"
            "    out = StringIO()\n"
            "    call_command('squash', stdout=out)\n"
            "    assert os.path.exists(f)\n"
            "    assert 'Optimized' in out.getvalue()\n"
        )
        res3 = classify_modified_test_ast(old_inst, new_inst)
        self.assertEqual(res3["mechanism"], "M4_INPLACE_ASSERTION_OR_STANZA_APPEND")
        self.assertEqual(res3["sub_mechanism"], "M4c_instrumented_call_postcondition_append")

    def test_naming_granularity_file_profile_and_auroc(self) -> None:
        u = _analyze_method_name_granularity("test_inject_base_url", ["inject_base_url"])
        self.assertEqual(u["is_api_umbrella_name"], 1)
        self.assertEqual(u["is_issue_or_ticket_named"], 0)

        sc = _analyze_method_name_granularity("test_gh24891_raises_when_missing", ["parse_table"])
        self.assertEqual(sc["is_api_umbrella_name"], 0)
        self.assertEqual(sc["is_issue_or_ticket_named"], 1)

        fprof = _compute_file_convention_profile([
            {"leaf": "test_inject_base_url", "called_leaves": ["inject_base_url"], "class_name": "", "decorators": ["pytest.mark.parametrize"], "lineno": 1, "end_lineno": 15},
            {"leaf": "test_gh9999_crash", "called_leaves": ["foo"], "class_name": "TestReg", "decorators": [], "lineno": 20, "end_lineno": 25},
        ])
        self.assertEqual(fprof["file_umbrella_named_ratio"], 0.5)
        self.assertEqual(fprof["file_issue_named_ratio"], 0.5)
        self.assertEqual(fprof["file_parametrize_ratio"], 0.5)
        self.assertEqual(_auroc_mann_whitney([3.0, 4.0], [1.0, 2.0]), 1.0)


if __name__ == "__main__":
    unittest.main()
