"""Unit tests for v5.1.5 T8a/T8b deterministic structural facts & split audit."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = PROJECT_ROOT / "sdd-bench/scrapy-sdd"
for p in (PROJECT_ROOT, BENCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from batch.public_static_evidence import (
    FACT_RULE_VERSION,
    extract_task_structural_facts,
)
from experiment.openspec_routed.v51_structural_facts import (
    export_structural_facts,
    run_structural_facts_split_audit,
)


class TestV51StructuralFacts(unittest.TestCase):
    def test_family1_parametrize_lists_and_assertions_edge_cases(self) -> None:
        """T8b-1: 1-row multi-assert, multi-row single-assert, stacked parametrize, dynamic list."""
        src = (
            "import pytest\n\n"
            "@pytest.mark.parametrize('x', [1])\n"
            "def test_one_row_multi_assert(x):\n"
            "    assert x == 1\n"
            "    assert x != 2\n"
            "    assert isinstance(x, int)\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3, 4])\n"
            "def test_multi_row_single_assert(x):\n"
            "    assert x == x\n\n"
            "@pytest.mark.parametrize('a', [1, 2, 3])\n"
            "@pytest.mark.parametrize('b', ['u', 'v'])\n"
            "def test_stacked_parametrize(a, b):\n"
            "    assert a > 0\n\n"
            "@pytest.mark.parametrize('v', make_dynamic_cases())\n"
            "def test_dynamic_parametrize_and_loop(v):\n"
            "    for item in get_more_cases():\n"
            "        assert item in v\n\n"
            "def test_explicit_list_loop():\n"
            "    cases = ['a', 'b', 'c']\n"
            "    for c in cases:\n"
            "        assert c in 'abc'\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_cases.py").write_text(src, encoding="utf-8")

            cands = [
                "tests/test_cases.py::test_one_row_multi_assert",
                "tests/test_cases.py::test_multi_row_single_assert",
                "tests/test_cases.py::test_stacked_parametrize",
                "tests/test_cases.py::test_dynamic_parametrize_and_loop",
                "tests/test_cases.py::test_explicit_list_loop",
            ]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws,
                model_profile="deepseek-flash",
                task_id="org__repo__pr1",
                base_sha="abc123",
                candidate_test_ids=cands,
            )
            by_id = {r["test_id"]: r for r in f_rows}
            ref_by_id = {r["ref_id"]: r for r in r_rows}

            # 1) One row, multiple assertions
            r1 = by_id[cands[0]]
            self.assertEqual(r1["rule_version"], FACT_RULE_VERSION)
            self.assertEqual(r1["parametrize_max_rows_known"], 1)
            self.assertEqual(r1["assertion_count"], 3)

            # 2) Multiple rows, single assertion
            r2 = by_id[cands[1]]
            self.assertEqual(r2["parametrize_max_rows_known"], 4)
            self.assertEqual(r2["assertion_count"], 1)

            # 3) Stacked parametrize: kept separate [3, 2], NOT multiplied to 6!
            r3 = by_id[cands[2]]
            self.assertTrue(r3["parametrize_stacked"])
            self.assertEqual(r3["parametrize_decorator_count"], 2)
            self.assertEqual(r3["parametrize_row_counts"], [3, 2])
            self.assertEqual(r3["parametrize_max_rows_known"], 3)
            self.assertEqual(len(r3["parametrize_ref_ids"]), 2)
            for rid in r3["parametrize_ref_ids"]:
                self.assertIn(rid, ref_by_id)

            # 4) Dynamic parametrize + dynamic loop -> known=None, dynamic=True
            r4 = by_id[cands[3]]
            self.assertTrue(r4["parametrize_has_dynamic"])
            self.assertIsNone(r4["parametrize_max_rows_known"])
            self.assertTrue(r4["has_dynamic_input_loop"])
            self.assertIsNone(r4["explicit_list_max_len"])

            # 5) Explicit list iterated in for loop
            r5 = by_id[cands[4]]
            self.assertEqual(r5["explicit_list_count"], 1)
            self.assertEqual(r5["explicit_list_max_len"], 3)
            self.assertFalse(r5["has_dynamic_input_loop"])

    def test_family2_and_family3_assertions_helpers_and_callbacks(self) -> None:
        """T8b-2 & T8b-3: membership/exact_count/equality targets + callsite/def refs for helpers & callbacks."""
        src = (
            "def _shared_assert(res):\n"
            "    assert len(res.items) == 2\n\n"
            "def _on_done(val):\n"
            "    assert 'ok' in val\n\n"
            "class TestSuite:\n"
            "    def _check(self, x):\n"
            "        assert x == 42\n\n"
            "    def test_assertions_and_targets(self):\n"
            "        out = ['a', 'b']\n"
            "        assert 'a' in out\n"
            "        assert len(out) == 2\n"
            "        assert out[0] == 'a'\n"
            "        assert (out[0] + out[1]) == 'ab'\n\n"
            "    def test_shared_helper_only(self):\n"
            "        self._check(42)\n"
            "        _shared_assert(self)\n"
            "        self.inherited_unknown_helper()\n\n"
            "    def test_callback_only(self):\n"
            "        register(callback=_on_done)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_suite.py").write_text(src, encoding="utf-8")

            cands = [
                "tests/test_suite.py::TestSuite.test_assertions_and_targets",
                "tests/test_suite.py::TestSuite.test_shared_helper_only",
                "tests/test_suite.py::TestSuite.test_callback_only",
            ]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws,
                model_profile="deepseek-flash",
                task_id="org__repo__pr2",
                base_sha="def456",
                candidate_test_ids=cands,
            )
            by_id = {r["test_id"]: r for r in f_rows}
            ref_by_id = {r["ref_id"]: r for r in r_rows}

            # Family 2 checks
            ra = by_id[cands[0]]
            self.assertTrue(ra["has_membership_assert"])
            self.assertTrue(ra["has_exact_count_assert"])
            self.assertTrue(ra["has_equality_assert"])
            self.assertEqual(len(ra["exact_count_checks"]), 1)
            ec = ra["exact_count_checks"][0]
            self.assertEqual(ec["target"], "out")
            self.assertEqual(ec["operator"], "==")
            self.assertEqual(ec["count_value"], 2)
            self.assertIn(ec["ref_id"], ref_by_id)
            self.assertIn("out", ra["assert_direct_targets"])
            self.assertIn("out[0]", ra["assert_direct_targets"])
            # Complex expression `(out[0] + out[1])` has direct_target=None
            self.assertTrue(any(a["direct_target"] is None for a in ra["assertions"]))
            self.assertEqual(ra["ownership_mode"], "local_only")

            # Family 3 shared helper checks (BOTH callsite & definition refs required)
            rh = by_id[cands[1]]
            self.assertFalse(rh["has_local_assertion"])
            self.assertEqual(rh["ownership_mode"], "shared_helper_only")
            self.assertEqual(len(rh["shared_helpers"]), 2)
            for h in rh["shared_helpers"]:
                self.assertTrue(h["helper_has_assertion"])
                self.assertIn(h["callsite_ref_id"], ref_by_id)
                self.assertIn(h["definition_ref_id"], ref_by_id)
                self.assertEqual(ref_by_id[h["callsite_ref_id"]]["fact_kind"], "helper_callsite")
                self.assertEqual(ref_by_id[h["definition_ref_id"]]["fact_kind"], "helper_definition")
            # Unresolved inherited call is counted, NOT attributed as a resolved helper
            self.assertEqual(rh["unresolved_helper_calls"], 1)

            # Family 3 callback checks
            rc = by_id[cands[2]]
            self.assertEqual(rc["ownership_mode"], "callback_assisted")
            self.assertEqual(len(rc["callback_paths"]), 1)
            cb = rc["callback_paths"][0]
            self.assertEqual(cb["callback_name"], "_on_done")
            self.assertTrue(cb["callback_has_assertion"])
            self.assertIn(cb["callsite_ref_id"], ref_by_id)
            self.assertIn(cb["definition_ref_id"], ref_by_id)

    def test_no_hardcoded_benchmark_repos_in_structural_facts(self) -> None:
        src = (BENCH_ROOT / "batch/public_static_evidence/structural_facts.py").read_text(encoding="utf-8").lower()
        for forbidden in ("scrapy", "pandas", "django", "matplotlib", "scikit-learn", "ansible", "requests"):
            self.assertNotIn(forbidden, src)

    def test_end_to_end_export_and_split_audit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            tdir = p / "s1/deepseek-flash/train157__A_stage1/tasks/org__repo__pr1"
            (tdir / "workspace/tests").mkdir(parents=True)
            (tdir / "workspace/tests/test_a.py").write_text(
                "import pytest\n"
                "@pytest.mark.parametrize('x', [1, 2, 3])\n"
                "def test_fn(x):\n"
                "    assert x == x\n"
                "def test_ctrl():\n"
                "    assert 1 == 1\n"
                "    assert 2 == 2\n"
                "    assert 3 == 3\n",
                encoding="utf-8",
            )
            s1 = p / "s1"
            (s1 / "deepseek-flash/train157__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": "org__repo__pr1", "task_dir": str(tdir), "base_sha": "abc"}]}),
                encoding="utf-8",
            )
            (s1 / "deepseek-flash/native-train-seals.jsonl").write_text(
                json.dumps({"task_id": "org__repo__pr1", "dataset": "train_pos157", "sealed": True, "canonical_p0": []}) + "\n",
                encoding="utf-8",
            )
            pf = p / "public-features.jsonl"
            pf.write_text(
                "\n".join([
                    json.dumps({
                        "model_profile": "deepseek-flash", "task_id": "org__repo__pr1",
                        "test_id": "tests/test_a.py::test_fn", "raw_deep_rank": 1,
                        "ep_symbol_call": True, "a_target_call_match": "exact_prod_binding",
                        "a_case_table_owner": "parametrize_table", "a_case_rows_known": 3,
                    }),
                    json.dumps({
                        "model_profile": "deepseek-flash", "task_id": "org__repo__pr1",
                        "test_id": "tests/test_a.py::test_ctrl", "raw_deep_rank": 2,
                        "ep_symbol_call": True, "a_target_call_match": "exact_prod_binding",
                        "a_case_table_owner": "repeated_assertions", "a_case_rows_known": 3,
                    }),
                ]) + "\n",
                encoding="utf-8",
            )
            lbl = p / "labels.json"
            lbl.write_text(json.dumps({"org__repo__pr1": {"gold_testcases": ["tests/test_a.py::test_fn"]}}), encoding="utf-8")

            pub_out = p / "pub"
            exp_res = export_structural_facts(
                public_features_jsonl=pf,
                stage1_root=s1,
                models=["deepseek-flash"],
                output_dir=pub_out,
                workers=1,
            )
            self.assertEqual(exp_res["total_fact_rows"], 2)
            self.assertEqual(exp_res["ast_resolved_rows"], 2)

            host_out = p / "host"
            aud_res = run_structural_facts_split_audit(
                public_features_jsonl=pf,
                structural_facts_jsonl=pub_out / "structural-facts.jsonl",
                stage1_root=s1,
                models=["deepseek-flash"],
                train_labels_path=lbl,
                output_dir=host_out,
            )
            self.assertTrue((host_out / "feature-audit-split.csv").is_file())
            self.assertTrue((host_out / "feature-audit-split.md").is_file())
            self.assertEqual(aud_res["t8a_bucket_counts"]["deepseek-flash"]["ge3_total"], 2)


if __name__ == "__main__":
    unittest.main()
