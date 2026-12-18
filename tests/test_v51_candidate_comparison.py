"""Unit tests for v5.1.5 T9a candidate_comparison & testing_heuristics."""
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


class TestV51CandidateComparisonAndHeuristics(unittest.TestCase):
    def test_aligned_target_comparison_vs_disjoint_unknown_targets(self) -> None:
        """T9a: Compare assertion modes/counts ONLY on aligned shared targets; never fabricate disjoint comparisons."""
        src = (
            "import pytest\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3])\n"
            "def test_aligned_a(x):\n"
            "    out = [x]\n"
            "    assert len(out) == 1\n"
            "    assert 'k' in out\n\n"
            "def test_aligned_b():\n"
            "    out = [1, 2]\n"
            "    assert len(out) == 2\n"
            "    assert out == [1, 2]\n\n"
            "def test_disjoint_target():\n"
            "    other = [1]\n"
            "    assert other == [1]\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_cmp.py").write_text(src, encoding="utf-8")
            cands = [
                "tests/test_cmp.py::test_aligned_a",
                "tests/test_cmp.py::test_aligned_b",
                "tests/test_cmp.py::test_disjoint_target",
            ]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws,
                model_profile="deepseek-flash",
                task_id="org__repo__pr1",
                base_sha="sha_abc",
                candidate_test_ids=cands,
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}

            cmp_res = build_task_candidate_comparisons(
                model="deepseek-flash",
                task_id="org__repo__pr1",
                base_sha="sha_abc",
                displayed_candidate_ids=cands,
                facts_by_test_id=facts_by_tid,
                fact_refs_by_id=refs_by_id,
            )
            self.assertEqual(cmp_res["rule_version"], COMPARISON_RULE_VERSION)
            self.assertEqual(cmp_res["audit_errors"], [])
            self.assertEqual(len(cmp_res["single_candidate_facts"]), 3)

            kinds_by_pair = {
                (c["cand_a"], c["cand_b"], c["comparison_kind"], c["aligned_target"])
                for c in cmp_res["pairwise_comparisons"]
            }
            # Pair (1, 2) shares target `out` -> assertion mode diff + exact count diff + case org diff!
            self.assertIn((1, 2, "case_organization_diff", None), kinds_by_pair)
            self.assertIn((1, 2, "assertion_mode_same_target_diff", "out"), kinds_by_pair)
            self.assertIn((1, 2, "exact_count_same_target_diff", "out"), kinds_by_pair)
            # Pair (2, 3) has disjoint targets (`out` vs `other`) -> NO assertion_mode or exact_count diff!
            self.assertFalse(any(a == 2 and b == 3 and k in ("assertion_mode_same_target_diff", "exact_count_same_target_diff") for a, b, k, _ in kinds_by_pair))

            # Build heuristics and verify strict template/clause/fact_id/ref_id contract
            heur = build_testing_heuristics(comparison_bundle=cmp_res, fact_refs_by_id=refs_by_id)
            self.assertEqual(heur["rule_version"], HEURISTICS_RULE_VERSION)
            self.assertFalse(heur["fallback_to_previous_layer"])
            self.assertGreater(len(heur["directives"]), 0)
            for d in heur["directives"]:
                self.assertIn(d["template_id"], FROZEN_HEURISTIC_TEMPLATES)
                self.assertIn(d["clause_id"], FROZEN_HEURISTIC_TEMPLATES[d["template_id"]])
                self.assertTrue(len(d["fact_ids"]) >= 1)
                self.assertTrue(all(rid in refs_by_id for rid in d["ref_ids"]))

    def test_missing_refs_or_base_sha_mismatch_triggers_fallback(self) -> None:
        """T9a: Missing refs or base_sha mismatch MUST fail closed and fallback to previous layer."""
        src = "def test_simple():\n    assert 1 == 1\n"
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_s.py").write_text(src, encoding="utf-8")
            cands = ["tests/test_s.py::test_simple"]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws,
                model_profile="deepseek-flash",
                task_id="org__repo__pr2",
                base_sha="sha_real",
                candidate_test_ids=cands,
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}

            # 1) base_sha mismatch -> audit error + empty facts -> fallback=True
            cmp_bad_sha = build_task_candidate_comparisons(
                model="deepseek-flash",
                task_id="org__repo__pr2",
                base_sha="sha_OTHER",
                displayed_candidate_ids=cands,
                facts_by_test_id=facts_by_tid,
                fact_refs_by_id=refs_by_id,
            )
            self.assertEqual(len(cmp_bad_sha["audit_errors"]), 1)
            self.assertEqual(cmp_bad_sha["single_candidate_facts"], [])
            h_bad = build_testing_heuristics(comparison_bundle=cmp_bad_sha, fact_refs_by_id=refs_by_id)
            self.assertTrue(h_bad["fallback_to_previous_layer"])
            self.assertEqual(h_bad["directives"], [])

            # 2) Missing ref_ids -> fallback=True
            cmp_no_refs = build_task_candidate_comparisons(
                model="deepseek-flash",
                task_id="org__repo__pr2",
                base_sha="sha_real",
                displayed_candidate_ids=cands,
                facts_by_test_id=facts_by_tid,
                fact_refs_by_id={},
            )
            self.assertEqual(cmp_no_refs["single_candidate_facts"], [])
            h_no_refs = build_testing_heuristics(comparison_bundle=cmp_no_refs, fact_refs_by_id={})
            self.assertTrue(h_no_refs["fallback_to_previous_layer"])

    def test_t9a1_verifier_rejects_dangling_fact_ref_oob_and_bad_template(self) -> None:
        refs = {"fr_1": {"ref_id": "fr_1", "base_sha": "sha1"}}
        cmp_b = {
            "base_sha": "sha1",
            "audit_errors": [],
            "single_candidate_facts": [{"fact_id": "sf_1", "candidate": 1, "ref_ids": ["fr_1"]}],
            "pairwise_comparisons": [],
        }
        heur_ok = {
            "base_sha": "sha1",
            "fallback_to_previous_layer": False,
            "directives": [{
                "directive_id": "hd_1",
                "template_id": "H_CASE_ORG_COMPARE",
                "clause_id": "CLAUSE_CHECK_MULTI_CASE_COVERAGE",
                "candidate_indices": [1],
                "fact_ids": ["sf_1"],
                "ref_ids": ["fr_1"],
            }],
        }
        self.assertEqual(
            validate_comparison_and_heuristics(
                comparison_bundle=cmp_b, heuristics_bundle=heur_ok, displayed_count=1, expected_base_sha="sha1", fact_refs_by_id=refs
            ),
            [],
        )
        # Tamper: dangling fact_id
        heur_bad = {**heur_ok, "directives": [{**heur_ok["directives"][0], "fact_ids": ["sf_MISSING"]}]}
        errs = validate_comparison_and_heuristics(
            comparison_bundle=cmp_b, heuristics_bundle=heur_bad, displayed_count=1, expected_base_sha="sha1", fact_refs_by_id=refs
        )
        self.assertTrue(any("directive_dangling_fact_id" in e for e in errs))

        # Tamper: OOB candidate index
        heur_oob = {**heur_ok, "directives": [{**heur_ok["directives"][0], "candidate_indices": [9]}]}
        errs_oob = validate_comparison_and_heuristics(
            comparison_bundle=cmp_b, heuristics_bundle=heur_oob, displayed_count=1, expected_base_sha="sha1", fact_refs_by_id=refs
        )
        self.assertTrue(any("directive_oob_candidate" in e for e in errs_oob))

        # Tamper: invalid template_id
        heur_tpl = {**heur_ok, "directives": [{**heur_ok["directives"][0], "template_id": "H_FREE_TEXT"}]}
        errs_tpl = validate_comparison_and_heuristics(
            comparison_bundle=cmp_b, heuristics_bundle=heur_tpl, displayed_count=1, expected_base_sha="sha1", fact_refs_by_id=refs
        )
        self.assertTrue(any("invalid_template_or_clause" in e for e in errs_tpl))

    def test_no_hardcoded_benchmark_repos_in_t9a_modules(self) -> None:
        for rel in ("batch/public_static_evidence/candidate_comparison.py", "batch/public_static_evidence/testing_heuristics.py"):
            src = (BENCH_ROOT / rel).read_text(encoding="utf-8").lower()
            for forbidden in ("scrapy", "pandas", "django", "matplotlib", "scikit-learn", "ansible", "requests"):
                self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
