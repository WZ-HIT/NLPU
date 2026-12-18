"""Unit & fault-injection tests for v5.1.5 T9a.2 candidate_comparison & testing_heuristics (v2)."""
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
    COMPARISON_RULE_VERSION,
    FROZEN_HEURISTIC_TEMPLATES,
    HEURISTICS_RULE_VERSION,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    extract_task_structural_facts,
    validate_comparison_and_heuristics,
)


class TestV51CandidateComparisonV2(unittest.TestCase):
    def test_fault1_and_fault2_two_static_tables_and_dynamic_input_never_claim_single_case(self) -> None:
        """T9a.2 Fault 1 & 2: two static parametrize tables of different sizes + dynamic input -> exact v2 clauses."""
        src = (
            "import pytest\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3])\n"
            "def test_param_3(x):\n"
            "    assert x > 0\n\n"
            "@pytest.mark.parametrize('x', [1, 2])\n"
            "def test_param_2(x):\n"
            "    assert x > 0\n\n"
            "@pytest.mark.parametrize('x', build_cases())\n"
            "def test_dynamic_param(x):\n"
            "    assert x > 0\n\n"
            "def test_plain():\n"
            "    assert 1 == 1\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_org.py").write_text(src, encoding="utf-8")
            cands = [
                "tests/test_org.py::test_param_3",
                "tests/test_org.py::test_param_2",
                "tests/test_org.py::test_dynamic_param",
                "tests/test_org.py::test_plain",
            ]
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
            self.assertEqual(cmp_b["rule_version"], COMPARISON_RULE_VERSION)
            self.assertEqual(heur_b["rule_version"], HEURISTICS_RULE_VERSION)
            self.assertEqual(
                validate_comparison_and_heuristics(
                    comparison_bundle=cmp_b, heuristics_bundle=heur_b, displayed_count=4, expected_base_sha="sha1",
                    fact_refs_by_id=refs_by_id, expected_model="deepseek-flash", expected_task_id="org__repo__pr1", displayed_candidate_ids=cands,
                ),
                [],
            )

            rels = {(c["cand_a"], c["cand_b"]): c["case_org_relation"] for c in cmp_b["pairwise_comparisons"] if c["comparison_kind"] == "case_organization_diff"}
            self.assertEqual(rels[(1, 2)], "both_static_parametrize_diff_rows")
            self.assertEqual(rels[(1, 3)], "static_parametrize_vs_dynamic_or_loop")
            self.assertEqual(rels[(1, 4)], "static_parametrize_vs_unparametrized_body")
            # Zero legacy "SINGLE" clause!
            for d in heur_b["directives"]:
                self.assertNotIn("SINGLE", d["clause_id"])

    def test_fault3_same_var_name_without_verified_origin_never_emits_same_target_diff(self) -> None:
        """T9a.2 Fault 3: Two methods both using `result` without verified call origin MUST NOT emit same-object diff."""
        src = (
            "def test_a():\n"
            "    result = [1]\n"
            "    assert len(result) == 1\n"
            "    assert 1 in result\n\n"
            "def test_b():\n"
            "    result = [1, 2]\n"
            "    assert len(result) == 2\n"
            "    assert result == [1, 2]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_same_name.py").write_text(src, encoding="utf-8")
            cands = ["tests/test_same_name.py::test_a", "tests/test_same_name.py::test_b"]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws, model_profile="deepseek-flash", task_id="org__repo__pr2", base_sha="sha2", candidate_test_ids=cands
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}

            # Without verified_call_origins -> ZERO assertion_mode/exact_count same-object comparisons!
            cmp_no_orig = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr2", base_sha="sha2",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
            )
            self.assertEqual(cmp_no_orig["pairwise_comparisons"], [])
            heur_no_orig = build_testing_heuristics(comparison_bundle=cmp_no_orig, fact_refs_by_id=refs_by_id)
            self.assertTrue(heur_no_orig["fallback_to_previous_layer"])
            self.assertFalse(heur_no_orig["blocked_by_audit_errors"])

            # With verified_call_origins on BOTH sides -> emits verified_origin comparisons cleanly!
            ref_a = next(r["ref_id"] for r in r_rows if r["test_id"] == cands[0])
            ref_b = next(r["ref_id"] for r in r_rows if r["test_id"] == cands[1])
            cmp_with_orig = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr2", base_sha="sha2",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
                verified_call_origins_by_test_id={
                    cands[0]: {"result": {"origin_callee": "pkg.compute", "ref_id": ref_a}},
                    cands[1]: {"result": {"origin_callee": "pkg.compute", "ref_id": ref_b}},
                },
            )
            kinds = {c["comparison_kind"] for c in cmp_with_orig["pairwise_comparisons"]}
            self.assertIn("assertion_mode_verified_origin_diff", kinds)
            self.assertIn("exact_count_verified_origin_diff", kinds)

    def test_fault4_fault5_fault6_swapped_refs_mixed_bad_cand_and_mismatched_helper_pair(self) -> None:
        """T9a.2 Faults 4, 5, 6: swapped method refs, mixed good/bad candidate blocks publication, mismatched helper callsite/def."""
        src = (
            "def _helper_a(x):\n"
            "    assert x == 1\n\n"
            "def _helper_b(x):\n"
            "    assert x == 2\n\n"
            "def test_local():\n"
            "    assert 1 == 1\n\n"
            "def test_shared():\n"
            "    _helper_a(1)\n"
            "    _helper_b(2)\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_own.py").write_text(src, encoding="utf-8")
            cands = ["tests/test_own.py::test_local", "tests/test_own.py::test_shared"]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws, model_profile="deepseek-flash", task_id="org__repo__pr3", base_sha="sha3", candidate_test_ids=cands
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}

            # Clean build: check_ownership_diff MUST carry BOTH callsite + def refs of asserting helper AND local assert ref!
            cmp_clean = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr3", base_sha="sha3",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
            )
            heur_clean = build_testing_heuristics(comparison_bundle=cmp_clean, fact_refs_by_id=refs_by_id)
            self.assertEqual(cmp_clean["audit_errors"], [])
            self.assertEqual(
                validate_comparison_and_heuristics(
                    comparison_bundle=cmp_clean, heuristics_bundle=heur_clean, displayed_count=2, expected_base_sha="sha3",
                    fact_refs_by_id=refs_by_id, expected_model="deepseek-flash", expected_task_id="org__repo__pr3", displayed_candidate_ids=cands,
                ),
                [],
            )
            own_cmps = [c for c in cmp_clean["pairwise_comparisons"] if c["comparison_kind"] == "check_ownership_diff"]
            self.assertEqual(len(own_cmps), 1)
            self.assertGreaterEqual(len(own_cmps[0]["ref_ids"]), 3)  # local assert + helper callsite + helper def!

            # Fault 4: Swapped method ref (attach test_shared's ref to test_local) -> audit error blocks publication!
            bad_facts_swap = {k: dict(v) for k, v in facts_by_tid.items()}
            shared_ref = next(r["ref_id"] for r in r_rows if r["test_id"] == cands[1])
            bad_facts_swap[cands[0]]["assertions"] = [{**bad_facts_swap[cands[0]]["assertions"][0], "ref_id": shared_ref}]
            cmp_swap = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr3", base_sha="sha3",
                displayed_candidate_ids=cands, facts_by_test_id=bad_facts_swap, fact_refs_by_id=refs_by_id,
            )
            self.assertTrue(len(cmp_swap["audit_errors"]) >= 1)
            heur_swap = build_testing_heuristics(comparison_bundle=cmp_swap, fact_refs_by_id=refs_by_id)
            self.assertTrue(heur_swap["blocked_by_audit_errors"])
            self.assertEqual(heur_swap["directives"], [])

            # Fault 6: Mismatched helper callsite (_helper_a) paired with definition (_helper_b) -> audit error!
            bad_facts_mismatch = {k: dict(v) for k, v in facts_by_tid.items()}
            h_list = list(bad_facts_mismatch[cands[1]]["shared_helpers"])
            self.assertEqual(len(h_list), 2)
            bad_facts_mismatch[cands[1]]["shared_helpers"] = [{
                **h_list[0],
                "definition_ref_id": h_list[1]["definition_ref_id"],
            }]
            cmp_mm = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr3", base_sha="sha3",
                displayed_candidate_ids=cands, facts_by_test_id=bad_facts_mismatch, fact_refs_by_id=refs_by_id,
            )
            self.assertTrue(any("mismatched_helper_callsite_def" in e["error"] for e in cmp_mm["audit_errors"]))
            heur_mm = build_testing_heuristics(comparison_bundle=cmp_mm, fact_refs_by_id=refs_by_id)
            self.assertTrue(heur_mm["blocked_by_audit_errors"])

            # Fault 5: Mixed good + bad candidate (one candidate has base_sha mismatch) -> blocks entire package!
            bad_facts_mixed = {k: dict(v) for k, v in facts_by_tid.items()}
            bad_facts_mixed[cands[1]]["base_sha"] = "WRONG_SHA"
            cmp_mix = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr3", base_sha="sha3",
                displayed_candidate_ids=cands, facts_by_test_id=bad_facts_mixed, fact_refs_by_id=refs_by_id,
            )
            self.assertTrue(any("base_sha_mismatch" in e["error"] for e in cmp_mix["audit_errors"]))
            heur_mix = build_testing_heuristics(comparison_bundle=cmp_mix, fact_refs_by_id=refs_by_id)
            self.assertTrue(heur_mix["blocked_by_audit_errors"])
            self.assertEqual(heur_mix["directives"], [])

    def test_no_hardcoded_benchmark_repos_in_t9a2_modules(self) -> None:
        for rel in ("batch/public_static_evidence/candidate_comparison.py", "batch/public_static_evidence/testing_heuristics.py"):
            src = (BENCH_ROOT / rel).read_text(encoding="utf-8").lower()
            for forbidden in ("scrapy", "pandas", "django", "matplotlib", "scikit-learn", "ansible", "requests"):
                self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
