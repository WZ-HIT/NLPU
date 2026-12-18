"""Unit & hand-written expected-output tests for v5.1.5 T9b five-arm constraint_renderer."""
from __future__ import annotations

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
    CONSTRAINT_RENDERER_VERSION,
    FIVE_ARMS,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    extract_task_structural_facts,
    render_five_arm_evidence_blocks,
)


class TestV51ConstraintRenderer(unittest.TestCase):
    def test_five_arm_shared_prefixes_hand_written_expected_lines_and_budget(self) -> None:
        """T9b: Verify exact byte-prefix sharing (S -> S+Repo -> S+Repo+CS), hand-written expected template lines, and <=8192 bytes."""
        src = (
            "import pytest\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3, 4])\n"
            "def test_table(x):\n"
            "    assert x == x\n\n"
            "def test_plain():\n"
            "    assert 1 == 1\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_demo.py").write_text(src, encoding="utf-8")
            cands = ["tests/test_demo.py::test_table", "tests/test_demo.py::test_plain"]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws, model_profile="deepseek-flash", task_id="org__repo__pr1", base_sha="sha1", candidate_test_ids=cands
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}

            cmp_b = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr1", base_sha="sha1",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
            )
            heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)

            locations = [
                {"path": "tests/test_demo.py", "qualified_name": "test_table", "start_line": 3, "end_line": 5},
                {"path": "tests/test_demo.py", "qualified_name": "test_plain", "start_line": 7, "end_line": 8},
            ]
            base_relations = [
                {"candidate": 1, "category": "02_RESULT_ASSERTION", "observed_dimensions": ["VALUE_OR_CONTENT_ASSERTION"], "assert_kinds": ["assert"], "exception_types": [], "traces_to_call": False, "resolution": "resolved", "refs": [{"path": "tests/test_demo.py", "start_line": 5, "end_line": 5}]}
            ]

            res = render_five_arm_evidence_blocks(
                model="deepseek-flash",
                task_id="org__repo__pr1",
                ranker="B0",
                k=8,
                locations=locations,
                base_relations=base_relations,
                comparison_bundle=cmp_b,
                heuristics_bundle=heur_b,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=8192,
                base_s_max_bytes=5120,
                max_questions=2,
            )
            self.assertEqual(res.audit_errors, [])
            self.assertEqual(set(res.arm_texts.keys()), set(FIVE_ARMS))
            self.assertEqual(res.arm_texts["R"], "")
            self.assertGreater(res.arm_bytes["L"], 0)
            self.assertGreater(res.arm_bytes["S"], res.arm_bytes["L"])
            self.assertGreater(res.arm_bytes["S+Repo"], res.arm_bytes["S"])
            self.assertGreater(res.arm_bytes["S+Repo+CS"], res.arm_bytes["S+Repo"])
            for arm in FIVE_ARMS:
                self.assertLessEqual(res.arm_bytes[arm], 8192)

            # Exact byte-prefix sharing invariant!
            self.assertTrue(res.arm_texts["S+Repo"].startswith(res.arm_texts["S"]))
            self.assertTrue(res.arm_texts["S+Repo+CS"].startswith(res.arm_texts["S+Repo"]))

            # Hand-written expected template line checks
            self.assertIn(
                "F1. Candidate 1 has 1 static parameter table(s) with up to 4 row(s). [L1, line 3]",
                res.arm_texts["S+Repo"],
            )
            self.assertIn("### Repository Structural Facts", res.arm_texts["S+Repo"])
            self.assertIn("### Conditional Verification Questions", res.arm_texts["S+Repo+CS"])
            self.assertLessEqual(len(res.rendered_cs_questions), 2)
            # Zero legacy "single-case" fabrication
            self.assertNotIn("single-case", res.arm_texts["S+Repo+CS"].lower())

    def test_t9b1_counterexamples_helper_vs_dynamic_param_cropped_f_explicit_list_and_incomplete_helper(self) -> None:
        """T9b.1 Counterexamples 1–5:
        1) Same source_fact_id with dynamic parametrize F1 + shared helper F2 -> helper question links to F2, NOT F1!
        2) Budget crops F2 (helper) -> helper question MUST be omitted (never relinked to F1!).
        3) Helper missing callsite (definition only) -> question omitted!
        4) Dynamic loop -> NEVER receives 'table' wording!
        5) Explicit list -> receives 'explicit input list' wording, NEVER 'expected-output' or 'table'!
        """
        src = (
            "import pytest\n\n"
            "def _check(v):\n"
            "    assert v == 1\n\n"
            "@pytest.mark.parametrize('x', get_dynamic_cases())\n"
            "def test_dyn_and_helper(x):\n"
            "    _check(x)\n\n"
            "def test_explicit_list():\n"
            "    cases = [1, 2, 3]\n"
            "    for c in cases:\n"
            "        assert c > 0\n\n"
            "def test_dynamic_loop():\n"
            "    for c in build_items():\n"
            "        assert c > 0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_ce.py").write_text(src, encoding="utf-8")
            cands = [
                "tests/test_ce.py::test_dyn_and_helper",
                "tests/test_ce.py::test_explicit_list",
                "tests/test_ce.py::test_dynamic_loop",
            ]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws, model_profile="deepseek-flash", task_id="org__repo__pr9", base_sha="sha9", candidate_test_ids=cands
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}
            cmp_b = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr9", base_sha="sha9",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
            )
            heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
            locations = [
                {"path": "tests/test_ce.py", "qualified_name": "test_dyn_and_helper", "start_line": 6, "end_line": 8},
                {"path": "tests/test_ce.py", "qualified_name": "test_explicit_list", "start_line": 10, "end_line": 13},
                {"path": "tests/test_ce.py", "qualified_name": "test_dynamic_loop", "start_line": 15, "end_line": 17},
            ]

            res = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr9", ranker="B0", k=8,
                locations=locations, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_b,
                fact_refs_by_id=refs_by_id, max_questions=4,
            )
            self.assertEqual(res.audit_errors, [])
            f_by_label = {e["f_label"]: e for e in res.rendered_repo_facts}

            # Counterexample 1: helper question MUST link to F_OWNERSHIP_SHARED, NEVER F_INPUT_DYNAMIC_PARAM!
            helper_qs = [q for q in res.rendered_cs_questions if q["clause_id"] == "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP"]
            self.assertEqual(len(helper_qs), 1)
            for fl in helper_qs[0]["f_labels"]:
                self.assertEqual(f_by_label[fl]["template_id"], "F_OWNERSHIP_SHARED")
            # Minimal necessary refs MUST be subset of referenced F line refs!
            f_refs = {r for fl in helper_qs[0]["f_labels"] for r in f_by_label[fl]["ref_ids"]}
            self.assertTrue(set(helper_qs[0]["ref_ids"]).issubset(f_refs))

            # Counterexample 4 & 5: explicit list uses explicit input list wording (no "table" / "expected-output"), dynamic loop has NO table question!
            list_qs = [q for q in res.rendered_cs_questions if q["clause_id"] == "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE"]
            self.assertEqual(len(list_qs), 1)
            self.assertIn("explicit input list", list_qs[0]["rendered_line"])
            self.assertNotIn("table", list_qs[0]["rendered_line"].lower())
            self.assertNotIn("expected-output", list_qs[0]["rendered_line"].lower())
            self.assertFalse(any(q["candidate_indices"] == [3] for q in res.rendered_cs_questions))

            # Counterexample 2: tight budget crops F_OWNERSHIP_SHARED -> helper question MUST be omitted (never linked to F1)!
            s_bytes = res.arm_bytes["S"]
            # Allow only enough room for F1 (dynamic param) + CS reserve, cropping F2 (shared helper)
            res_tight = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr9", ranker="B0", k=8,
                locations=locations, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_b,
                fact_refs_by_id=refs_by_id, total_max_bytes=s_bytes + 620, base_s_max_bytes=s_bytes, max_questions=4,
            )
            self.assertFalse(any(q["clause_id"] == "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP" for q in res_tight.rendered_cs_questions))

            # Counterexample 3: helper with definition-only ref (missing callsite) -> omitted!
            def_only_refs = {k: v for k, v in refs_by_id.items() if v["fact_kind"] != "helper_callsite"}
            res_no_cs = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr9", ranker="B0", k=8,
                locations=locations, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_b,
                fact_refs_by_id=def_only_refs, max_questions=4,
            )
            self.assertFalse(any(q["clause_id"] == "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP" for q in res_no_cs.rendered_cs_questions))

    def test_disabled_round1_template_rejected_by_renderer(self) -> None:
        locations = [{"path": "tests/a.py", "qualified_name": "test_a", "start_line": 1, "end_line": 2}]
        heur_bad = {
            "blocked_by_audit_errors": False,
            "fallback_to_previous_layer": False,
            "directives": [{
                "directive_id": "hd_bad",
                "template_id": "H_ASSERT_MODE_VERIFIED_ORIGIN",
                "clause_id": "CLAUSE_COMPARE_ASSERT_STRENGTH_VERIFIED_ORIGIN",
                "candidate_indices": [1, 2],
                "fact_ids": ["cmp_1"],
                "ref_ids": ["fr_1"],
            }],
        }
        res = render_five_arm_evidence_blocks(
            model="deepseek-flash", task_id="t1", ranker="B0", k=8,
            locations=locations, base_relations=[],
            comparison_bundle={"single_candidate_facts": [], "pairwise_comparisons": [], "audit_errors": []},
            heuristics_bundle=heur_bad, fact_refs_by_id={},
        )
        self.assertTrue(any("disabled_round1_template_encountered" in e for e in res.audit_errors))

    def test_no_hardcoded_benchmark_repos_in_constraint_renderer(self) -> None:
        src = (BENCH_ROOT / "batch/public_static_evidence/constraint_renderer.py").read_text(encoding="utf-8").lower()
        for forbidden in ("scrapy", "pandas", "django", "matplotlib", "scikit-learn", "ansible", "requests"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
