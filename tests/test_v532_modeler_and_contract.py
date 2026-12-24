"""Unit tests for v5.3.2 `public_v532`, `public_v532_verify`, and `v532_selective_contract`."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_v53.contracts import validate_contract_document  # type: ignore
from public_v532 import model_tests_for_profile  # type: ignore
from public_v532.unknown_taxonomy import ALLOWED_UNKNOWN_TYPES  # type: ignore
from public_v532_verify import run_machine_verification_for_profile  # type: ignore

from experiment.openspec_routed.v532_selective_contract import (
    ALLOWED_EDIT_LOCATIONS,
    V532_RULES_V1,
    V532_RULES_V2,
    audit_v532_prompt_symmetry,
    parse_and_apply_v532_structured_delta,
    render_v532_stage2_prompt,
)


def _write(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


class TestV532ModelerAndVerifier(unittest.TestCase):
    def test_p01_import_alias_and_shadowing_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "pkg/__init__.py", "")
            _write(root, "pkg/api.py", "def parse_item(val='a'):\n    return val\n")
            _write(root, "pkg/other.py", "def parse_item(val='x'):\n    return val\n")
            _write(
                root,
                "tests/test_alias.py",
                "from pkg.api import parse_item as pi\n"
                "from pkg import other as oth\n"
                "def test_ok():\n"
                "    out = pi('abc')\n"
                "    assert out == 'abc'\n"
                "def test_wrong_mod():\n"
                "    out = oth.parse_item('abc')\n"
                "    assert out == 'abc'\n"
                "def test_shadowed():\n"
                "    def pi(x):\n"
                "        return x\n"
                "    out = pi('abc')\n"
                "    assert out == 'abc'\n",
            )
            c_doc = validate_contract_document({
                "clauses": [{
                    "clause_id": "C1",
                    "source_kind": "NL_EXPLICIT",
                    "summary": "Change return value for abc",
                    "provenance": {"task_quote": "Change return value"},
                    "target_anchor": {"symbol": "parse_item", "file_path": "pkg/api.py"},
                    "scope_predicate": {"default_change_state": "CHANGED"},
                    "old_behavior": {"kind": "str_eq", "value": "abc"},
                    "new_behavior": {"kind": "str_eq", "value": "ABC"},
                }]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=[
                    "tests/test_alias.py::test_ok",
                    "tests/test_alias.py::test_wrong_mod",
                    "tests/test_alias.py::test_shadowed",
                ],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            by_id = {m["test_id"]: m for m in m22["test_models"]}
            cs_ok = by_id["tests/test_alias.py::test_ok"]["execution_instances"][0]["target_callsites"]
            self.assertTrue(cs_ok, "alias import `pi` should resolve to pkg/api.py::parse_item")
            self.assertEqual(cs_ok[0].get("resolution_source"), "import_alias")

            cs_wrong = by_id["tests/test_alias.py::test_wrong_mod"]["execution_instances"][0]["target_callsites"]
            self.assertEqual(cs_wrong, [], "wrong module `oth.parse_item` must not falsely match pkg/api.py")

            cs_shad = by_id["tests/test_alias.py::test_shadowed"]["execution_instances"][0]["target_callsites"]
            self.assertEqual(cs_shad, [], "shadowed local `def pi` must not falsely resolve to import alias")

    def test_p02_cross_file_helper_and_p13_derived_attr_safety(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "pkg/api.py", "def target(value):\n    return value\n")
            _write(
                root,
                "tests/helpers.py",
                "from pkg.api import target\n"
                "def build_result(value):\n"
                "    return target(value)\n"
                "def multi_return(value, flag=False):\n"
                "    if flag:\n"
                "        return target(value)\n"
                "    return None\n",
            )
            _write(
                root,
                "tests/test_api.py",
                "from tests.helpers import build_result, multi_return\n"
                "def test_result_attr():\n"
                "    result = build_result('abc')\n"
                "    assert result.status == 200\n"
                "def test_multi():\n"
                "    result = multi_return('abc')\n"
                "    assert result == 'abc'\n",
            )
            c_doc = validate_contract_document({
                "clauses": [{
                    "clause_id": "C1",
                    "source_kind": "NL_EXPLICIT",
                    "summary": "target('abc') returns 404 instead of 200",
                    "provenance": {"task_quote": "returns 404"},
                    "target_anchor": {"symbol": "target", "file_path": "pkg/api.py"},
                    "scope_predicate": {"default_change_state": "CHANGED"},
                    "old_behavior": {"kind": "int_cmp", "op": "==", "value": 200},
                    "new_behavior": {"kind": "int_cmp", "op": "==", "value": 404},
                }]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=["tests/test_api.py::test_result_attr", "tests/test_api.py::test_multi"],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            by_id = {m["test_id"]: m for m in m22["test_models"]}
            tm_attr = by_id["tests/test_api.py::test_result_attr"]
            self.assertTrue(tm_attr["execution_instances"][0]["target_callsites"])
            self.assertTrue(tm_attr["has_verified_call_origin"], "derived attr assertion keeps origin binding")
            self.assertFalse(tm_attr["has_modeled_origin_semantics"], "derived attr must NOT conflate with direct eq")

            rep = run_machine_verification_for_profile(
                contract_doc=c_doc,
                test_models_doc=m22,
                parser_profile="v2.2",
            )
            pr_map = {p["test_id"]: p for p in rep["pair_results"]}
            pr_attr = pr_map["tests/test_api.py::test_result_attr"]
            self.assertEqual(pr_attr["conflict_status"], "UNKNOWN", "result.status == 200 MUST NOT prove conflict vs result == 404")
            self.assertEqual(pr_attr["unknown_type"], "UNKNOWN_ASSERTION")
            self.assertIn(pr_attr["unknown_type"], ALLOWED_UNKNOWN_TYPES)

            cs_multi = by_id["tests/test_api.py::test_multi"]["execution_instances"][0]["target_callsites"]
            self.assertEqual(cs_multi, [], "multi-return helper must NOT claim unique target provenance")

    def test_p03_conftest_fixture_and_p11_inherited_setup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "pkg/svc.py", "class Client:\n    def fetch(self, mode='v1'):\n        return mode\n")
            _write(
                root,
                "tests/conftest.py",
                "import pytest\n"
                "from pkg.svc import Client\n"
                "@pytest.fixture\n"
                "def client():\n"
                "    c = Client()\n"
                "    yield c\n",
            )
            _write(
                root,
                "tests/base_case.py",
                "from pkg.svc import Client\n"
                "class BaseSvcTest:\n"
                "    def setUp(self):\n"
                "        self.cli = Client()\n",
            )
            _write(
                root,
                "tests/test_svc.py",
                "from tests.base_case import BaseSvcTest\n"
                "def test_via_fixture(client):\n"
                "    assert client.fetch('v1') == 'v1'\n"
                "class ChildSvcTest(BaseSvcTest):\n"
                "    def test_via_setup(self):\n"
                "        assert self.cli.fetch('v1') == 'v1'\n",
            )
            c_doc = validate_contract_document({
                "clauses": [{
                    "clause_id": "C1",
                    "source_kind": "NL_EXPLICIT",
                    "summary": "fetch returns v2",
                    "provenance": {"task_quote": "fetch returns v2"},
                    "target_anchor": {"symbol": "Client.fetch", "file_path": "pkg/svc.py"},
                    "scope_predicate": {"default_change_state": "CHANGED"},
                    "old_behavior": {"kind": "str_eq", "value": "v1"},
                    "new_behavior": {"kind": "str_eq", "value": "v2"},
                }]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=[
                    "tests/test_svc.py::test_via_fixture",
                    "tests/test_svc.py::ChildSvcTest.test_via_setup",
                ],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            by_id = {m["test_id"]: m for m in m22["test_models"]}
            cs_fix = by_id["tests/test_svc.py::test_via_fixture"]["execution_instances"][0]["target_callsites"]
            self.assertTrue(cs_fix, "conftest yield fixture should bind `client.fetch`")
            cs_sup = by_id["tests/test_svc.py::ChildSvcTest.test_via_setup"]["execution_instances"][0]["target_callsites"]
            self.assertTrue(cs_sup, "inherited setUp self.cli should bind `self.cli.fetch`")

    def test_p12_constant_parametrize_and_reassignment_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "pkg/fn.py", "def handle(mode):\n    return mode\n")
            _write(
                root,
                "tests/test_const.py",
                "import pytest\n"
                "MODES = ['a', 'b']\n"
                "@pytest.mark.parametrize('m', MODES)\n"
                "def test_param(m):\n"
                "    assert handle(m) == m\n"
                "def test_reassigned():\n"
                "    x = 'a'\n"
                "    x = 'b'\n"
                "    assert handle(x) == 'b'\n",
            )
            c_doc = validate_contract_document({
                "clauses": [{
                    "clause_id": "C1",
                    "source_kind": "NL_EXPLICIT",
                    "summary": "handle mode a changed",
                    "provenance": {"task_quote": "handle mode a"},
                    "target_anchor": {"symbol": "handle", "file_path": "pkg/fn.py"},
                    "scope_predicate": {"param_bindings": [{"param": "mode", "mode": "explicit_eq", "value": "a"}]},
                    "old_behavior": {"kind": "str_eq", "value": "a"},
                    "new_behavior": {"kind": "str_eq", "value": "A"},
                }]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=[
                    "tests/test_const.py::test_param",
                    "tests/test_const.py::test_reassigned",
                ],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            by_id = {m["test_id"]: m for m in m22["test_models"]}
            self.assertEqual(by_id["tests/test_const.py::test_param"]["input_organization"]["parametrize_row_count"], 2)
            # Reassigned local `x` must not leak stale constant 'a'
            re_inst = by_id["tests/test_const.py::test_reassigned"]["execution_instances"][0]
            self.assertNotIn("x", re_inst["env_bindings"])

    def test_zero_callsite_and_non_py_and_cartesian_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "src/ext.c", "int foo() { return 0; }\n")
            _write(root, "tests/test_a.py", "def test_alpha():\n    assert 1 == 1\n")
            _write(root, "tests/test_b.py", "def test_beta():\n    assert 2 == 2\n")
            c_doc = validate_contract_document({
                "clauses": [
                    {
                        "clause_id": "C_NONPY",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "C ext change",
                        "provenance": {"task_quote": "C ext"},
                        "target_anchor": {"symbol": "foo", "file_path": "src/ext.c"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 0},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 1},
                    },
                    {
                        "clause_id": "C_TEST",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Update test_alpha",
                        "provenance": {"task_quote": "test_alpha"},
                        "target_anchor": {"symbol": "test_alpha", "file_path": "tests/test_a.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "int_cmp", "op": "==", "value": 1},
                        "new_behavior": {"kind": "int_cmp", "op": "==", "value": 2},
                    },
                ]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=["tests/test_b.py::test_beta"],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            rep = run_machine_verification_for_profile(contract_doc=c_doc, test_models_doc=m22, parser_profile="v2.2")
            self.assertEqual(rep["verification_metrics"]["zero_callsite_disjoint_violation_count"], 0)
            by_cid = {p["clause_id"]: p for p in rep["pair_results"]}
            self.assertEqual(by_cid["C_NONPY"]["unknown_type"], "UNKNOWN_DEPENDENCY")
            self.assertEqual(by_cid["C_TEST"]["unknown_type"], "UNKNOWN_TARGET")
            self.assertEqual(by_cid["C_TEST"]["four_step_trace"]["aborted_at"], "cartesian_other_test_anchor")
            self.assertNotEqual(rep["per_test_summary"]["tests/test_b.py::test_beta"]["overall_recommendation"], "SUPPORT_EXCLUSION")

    def test_step1_fixes_nested_class_unqual_method_regex_and_conftest_ctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(root, "pkg/settings.py", "class BaseSettings:\n    def getwithbase(self, key, default=None):\n        return default\n")
            _write(root, "pkg/frame.py", "class DataFrame:\n    def __init__(self, data=None):\n        self.data = data\n    def set_x(self, val):\n        return val\n")
            _write(
                root,
                "tests/conftest.py",
                "import pytest\n"
                "from pkg.frame import DataFrame\n"
                "@pytest.fixture\n"
                "def df_fixture():\n"
                "    return DataFrame([1, 2])\n",
            )
            _write(
                root,
                "tests/test_regressions.py",
                "import pytest\n"
                "from pkg.settings import BaseSettings\n"
                "class Base:\n"
                "    class TestNested:\n"
                "        def test_nested_get(self):\n"
                "            s = BaseSettings()\n"
                "            assert s.getwithbase('a') == 'a'\n"
                "def test_regex_match():\n"
                "    pat = r'bad \\(value\\)'\n"
                "    s = BaseSettings()\n"
                "    with pytest.raises(ValueError, match=pat):\n"
                "        s.getwithbase('bad')\n"
                "def test_conftest_ctor(df_fixture):\n"
                "    assert df_fixture.set_x('v') == 'v'\n",
            )
            _write(root, "tests/test_other.py", "def _helper():\n    pass\n")
            _write(root, "src/native.c", "int f() { return 0; }\n")

            c_doc = validate_contract_document({
                "clauses": [
                    {
                        "clause_id": "C_UNQUAL",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "getwithbase changes",
                        "provenance": {"task_quote": "getwithbase changes"},
                        "target_anchor": {"symbol": "getwithbase", "file_path": "pkg/settings.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "str_eq", "value": "a"},
                        "new_behavior": {"kind": "str_eq", "value": "b"},
                    },
                    {
                        "clause_id": "C_CTOR",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "DataFrame warns",
                        "provenance": {"task_quote": "DataFrame warns"},
                        "target_anchor": {"symbol": "DataFrame.__init__", "file_path": "pkg/frame.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                        "old_behavior": {"kind": "no_warning"},
                        "new_behavior": {"kind": "warns", "warn_type": "UserWarning"},
                    },
                    {
                        "clause_id": "C_UNMOD_NONPY",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Unmodeled C change",
                        "provenance": {"task_quote": "Unmodeled C"},
                        "target_anchor": {"symbol": "f", "file_path": "src/native.c"},
                        "old_behavior": {"kind": "unmodeled"},
                        "new_behavior": {"kind": "unmodeled"},
                    },
                    {
                        "clause_id": "C_TEST_HELPER",
                        "source_kind": "NL_EXPLICIT",
                        "summary": "Test helper clause",
                        "provenance": {"task_quote": "Test helper"},
                        "target_anchor": {"symbol": "_helper", "file_path": "tests/test_other.py"},
                        "scope_predicate": {"default_change_state": "CHANGED"},
                    },
                ]
            })
            m22 = model_tests_for_profile(
                repo_root=root,
                raw_test_ids=[
                    "tests/test_regressions.py::Base.TestNested.test_nested_get",
                    "tests/test_regressions.py::test_regex_match",
                    "tests/test_regressions.py::test_conftest_ctor",
                ],
                contract_doc=c_doc,
                parser_profile="v2.2",
            )
            by_id = {m["test_id"]: m for m in m22["test_models"]}
            # 1. Nested test class modeled & unqualified single-class method resolved
            self.assertIn("tests/test_regressions.py::Base.TestNested.test_nested_get", by_id)
            nested_cs = by_id["tests/test_regressions.py::Base.TestNested.test_nested_get"]["execution_instances"][0]["target_callsites"]
            self.assertTrue(any(cs["target_symbol"] == "getwithbase" for cs in nested_cs))
            self.assertIn("getwithbase", m22["production_signatures_found"])

            # 2. Regex metacharacter match= stays msg_pred=None
            rx_asserts = by_id["tests/test_regressions.py::test_regex_match"]["execution_instances"][0]["assertions"]
            raises_preds = [a["predicate"] for a in rx_asserts if a["predicate"].get("kind") == "raises"]
            self.assertTrue(raises_preds)
            self.assertIsNone(raises_preds[0]["msg_pred"])

            # 3. Shared conftest.py constructor fixture does NOT inject DataFrame.__init__ callsite
            ctor_cs = by_id["tests/test_regressions.py::test_conftest_ctor"]["execution_instances"][0]["target_callsites"]
            self.assertEqual(ctor_cs, [])

            # 4. Stage-1 gate precedes non-Python guard; helper anchor in test file not tagged cartesian_other_test_anchor
            rep = run_machine_verification_for_profile(contract_doc=c_doc, test_models_doc=m22, parser_profile="v2.2")
            unmod = [p for p in rep["pair_results"] if p["clause_id"] == "C_UNMOD_NONPY"]
            self.assertTrue(all(p["funnel_stage"] == "1_drop_unformalizable_clause" for p in unmod))
            hlp = [p for p in rep["pair_results"] if p["clause_id"] == "C_TEST_HELPER"]
            self.assertTrue(all((p.get("four_step_trace") or {}).get("aborted_at") != "cartesian_other_test_anchor" for p in hlp))


class TestV532SelectiveContract(unittest.TestCase):
    def test_prompt_byte_symmetry_and_zero_leakage(self) -> None:
        for p0 in ([], ["tests/t.py::test_one"], ["tests/t.py::test_one", "tests/t.py::test_two"]):
            audit = audit_v532_prompt_symmetry(
                task_markdown="Update foo() to reject negative inputs with ValueError.",
                canonical_p0=p0,
            )
            self.assertTrue(audit["ok"], f"symmetry failed for p0={p0}: {audit}")
            self.assertTrue(audit["a_eq_c"])
            self.assertTrue(audit["b_eq_d"])
            self.assertEqual(audit["forbidden_terms_found"], [])

        p_single = render_v532_stage2_prompt(arm="B", task_markdown="Fix foo", canonical_p0=["tests/t.py::test_one"])
        self.assertIn("independence_from_p0", p_single)

    def test_structured_delta_gates_and_source_ref_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(
                root,
                "tests/test_sample.py",
                "def test_p0():\n"
                "    assert True\n"
                "def test_extra():\n"
                "    assert 1 == 1\n"
                "def test_third():\n"
                "    assert 2 == 2\n",
            )
            raw_missing_indep = (
                '```json\n'
                '{"add": [{"test_id": "tests/test_sample.py::test_extra", "clause_id": "C1", '
                '"reason_type": "direct_behavior_or_contract_conflict", '
                '"source_ref": "tests/test_sample.py:L3-L4", '
                '"verification_status": "PROVEN_CONFLICT", '
                '"edit_location": "local_assertion", '
                '"evidence": "Asserts old value 1 instead of 2."}], '
                '"remove": [{"test_id": "tests/test_sample.py::test_p0", "clause_id": "C1", '
                '"counterevidence_type": "scope_or_target_mismatch", '
                '"source_ref": "tests/test_sample.py:L1-L2", '
                '"extension_duty_excluded": false, '
                '"counterevidence": "Calls a different code path altogether."}]}\n'
                '```'
            )
            res = parse_and_apply_v532_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_sample.py::test_p0"],
                raw_text=raw_missing_indep,
            )
            self.assertEqual(res["valid_add"], [], "|P0|==1 missing independence_from_p0 must quarantine add")
            self.assertEqual(res["valid_remove"], [], "extension_duty_excluded=false must quarantine remove")
            self.assertEqual(res["p1"], ["tests/test_sample.py::test_p0"])
            self.assertEqual(res["p1_unfiltered_ids"], ["tests/test_sample.py::test_extra"])

            raw_valid = (
                '{"add": [{"test_id": "tests/test_sample.py::test_extra", "clause_id": "C1", '
                '"reason_type": "direct_behavior_or_contract_conflict", '
                '"source_ref": "tests/test_sample.py:L3-L4", '
                '"verification_status": "PROVEN_CONFLICT", '
                '"edit_location": "local_assertion", '
                '"independence_from_p0": {'
                '"distinct_behavior_scenario": "Covers independent negative edge case path.", '
                '"why_p0_cannot_cover": "test_p0 only checks positive baseline behavior.", '
                '"concrete_edit_required": "Update assertion on line 4 to expect 2."}, '
                '"evidence": "Asserts old value 1 instead of 2."}], '
                '"remove": [{"test_id": "tests/test_sample.py::test_p0", "clause_id": "C1", '
                '"counterevidence_type": "scope_or_target_mismatch", '
                '"source_ref": "tests/test_sample.py:L1-L99", '
                '"extension_duty_excluded": true, '
                '"counterevidence": "Out of range line ref must be rejected."}]}'
            )
            res2 = parse_and_apply_v532_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_sample.py::test_p0"],
                raw_text=raw_valid,
            )
            self.assertEqual(res2["valid_add"], ["tests/test_sample.py::test_extra"])
            self.assertEqual(res2["valid_remove"], [], "out-of-range source_ref line must quarantine remove")

    def test_shared_edit_locations_prompt_and_v1_compat(self) -> None:
        audit_v2 = audit_v532_prompt_symmetry(
            task_markdown="Fix foo",
            canonical_p0=["tests/t.py::test_one"],
            rules_version=V532_RULES_V2,
        )
        self.assertTrue(audit_v2["ok"])
        self.assertTrue(audit_v2["a_eq_c"])
        self.assertTrue(audit_v2["b_eq_d"])
        self.assertEqual(audit_v2["missing_edit_locations"], [])
        self.assertEqual(audit_v2["forbidden_terms_found"], [])

        for arm in ("A", "B", "C", "D"):
            p_v2 = render_v532_stage2_prompt(
                arm=arm,
                task_markdown="Fix foo",
                canonical_p0=[],
                rules_version=V532_RULES_V2,
            )
            for loc in ALLOWED_EDIT_LOCATIONS:
                self.assertIn(f"`{loc}`", p_v2)

        p_v1 = render_v532_stage2_prompt(
            arm="A",
            task_markdown="Fix foo",
            canonical_p0=[],
            rules_version=V532_RULES_V1,
        )
        self.assertNotIn("Edit location tag (`edit_location`)", p_v1)

    def test_gate_policies_g0_g1_g2_decouple_edit_location_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            _write(
                root,
                "tests/test_sample.py",
                "def test_p0():\n"
                "    assert True\n"
                "def test_valid_non_enum():\n"
                "    assert 1 == 1\n"
                "def test_bad_ref():\n"
                "    assert 2 == 2\n"
                "def test_no_indep():\n"
                "    assert 3 == 3\n",
            )
            raw = json.dumps({
                "add": [
                    {
                        "test_id": "tests/test_sample.py::test_valid_non_enum",
                        "clause_id": "C1",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "tests/test_sample.py:L3-L4",
                        "verification_status": "MANUAL_SPEC_ANALYSIS",
                        "edit_location": "baseline_artifact",
                        "independence_from_p0": {
                            "distinct_behavior_scenario": "Covers independent image alpha compositing case.",
                            "why_p0_cannot_cover": "test_p0 only tests basic default path.",
                            "concrete_edit_required": "Regenerate baseline assertion on lines 3-4.",
                        },
                        "evidence": "Asserts old baseline artifact output.",
                    },
                    {
                        "test_id": "tests/test_sample.py::test_bad_ref",
                        "clause_id": "C1",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "tests/test_sample.py:L1-L2,L5-L6",
                        "verification_status": "MANUAL_SPEC_ANALYSIS",
                        "edit_location": "custom_multi_span",
                        "independence_from_p0": {
                            "distinct_behavior_scenario": "Covers independent multi-line behavior path.",
                            "why_p0_cannot_cover": "test_p0 does not call this helper branch.",
                            "concrete_edit_required": "Update assertion on lines 5-6.",
                        },
                        "evidence": "Multi-range source_ref must remain blocked in G1.",
                    },
                    {
                        "test_id": "tests/test_sample.py::test_no_indep",
                        "clause_id": "C1",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "tests/test_sample.py:L7-L8",
                        "verification_status": "MANUAL_SPEC_ANALYSIS",
                        "edit_location": "custom_missing_indep",
                        "evidence": "Missing independence_from_p0 must remain blocked in G1.",
                    },
                ],
                "remove": [],
            })

            g0 = parse_and_apply_v532_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_sample.py::test_p0"],
                raw_text=raw,
                gate_policy="G0",
            )
            self.assertEqual(g0["valid_add"], [])
            self.assertEqual(len(g0["quarantined_add"]), 3)
            self.assertTrue(all(q["reason"].startswith("invalid_edit_location:") for q in g0["quarantined_add"]))

            g1 = parse_and_apply_v532_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_sample.py::test_p0"],
                raw_text=raw,
                gate_policy="G1",
            )
            self.assertEqual(g1["valid_add"], ["tests/test_sample.py::test_valid_non_enum"])
            self.assertEqual(len(g1["non_canonical_edit_locations"]), 1)
            self.assertEqual(g1["non_canonical_edit_locations"][0]["edit_location"], "baseline_artifact")
            rec = g1["valid_add_records"][0]
            self.assertEqual(rec["edit_location"], "baseline_artifact")
            self.assertIsNone(rec["edit_location_canonical"])
            self.assertFalse(rec["edit_location_in_enum"])
            q1_reasons = {q["test_id"]: q["reason"] for q in g1["quarantined_add"]}
            self.assertEqual(q1_reasons["tests/test_sample.py::test_bad_ref"], "invalid_source_ref_format")
            self.assertEqual(
                q1_reasons["tests/test_sample.py::test_no_indep"],
                "missing_independence_from_p0_for_single_p0",
            )

            g2 = parse_and_apply_v532_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_sample.py::test_p0"],
                raw_text=raw,
                gate_policy="G2",
            )
            self.assertEqual(g2["p1"], g2["p1_unfiltered_ids"])
            self.assertEqual(g0["p1_unfiltered_ids"], g1["p1_unfiltered_ids"])
            self.assertEqual(g1["p1_unfiltered_ids"], g2["p1_unfiltered_ids"])
            self.assertEqual(
                sorted(g2["valid_add"]),
                [
                    "tests/test_sample.py::test_bad_ref",
                    "tests/test_sample.py::test_no_indep",
                    "tests/test_sample.py::test_valid_non_enum",
                ],
            )


if __name__ == "__main__":
    unittest.main()
