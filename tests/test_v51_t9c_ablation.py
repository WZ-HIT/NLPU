"""Unit tests for v5.1.5 T9c question-selection policy ablation (`Q0 / Q1 / Q2 / Q3`)."""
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
    build_task_candidate_comparisons,
    build_testing_heuristics,
    extract_task_structural_facts,
    render_five_arm_evidence_blocks,
)


class TestV51T9cAblation(unittest.TestCase):
    def test_q0_q1_q2_q3_shared_s_repo_bytes_p0_balance_and_uncapped_directives(self) -> None:
        """Verify Q0/Q1/Q2/Q3 share byte-identical R/L/S/S+Repo, Q1 splits cap vs budget, Q2 balances P0 in/out, Q3 uncapped."""
        src = (
            "import pytest\n\n"
            "def _h(v):\n"
            "    assert v > 0\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3, 4])\n"
            "def test_c1(x):\n"
            "    assert x > 0\n\n"
            "@pytest.mark.parametrize('x', [1, 2, 3, 4, 5, 6])\n"
            "def test_c2(x):\n"
            "    _h(x)\n\n"
            "def test_c3():\n"
            "    assert 1 == 1\n\n"
            "def test_c4():\n"
            "    _h(2)\n\n"
            "def test_c5():\n"
            "    items = [1, 2, 3, 4]\n"
            "    for i in items:\n"
            "        assert i > 0\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_q.py").write_text(src, encoding="utf-8")
            cands = [f"tests/test_q.py::test_c{i}" for i in range(1, 6)]
            f_rows, r_rows = extract_task_structural_facts(
                workspace_dir=ws, model_profile="deepseek-flash", task_id="org__repo__pr1", base_sha="sha1", candidate_test_ids=cands
            )
            facts_by_tid = {r["test_id"]: r for r in f_rows}
            refs_by_id = {r["ref_id"]: r for r in r_rows}
            cmp_b = build_task_candidate_comparisons(
                model="deepseek-flash", task_id="org__repo__pr1", base_sha="sha1",
                displayed_candidate_ids=cands, facts_by_test_id=facts_by_tid, fact_refs_by_id=refs_by_id,
            )
            heur_8 = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id, max_directives=8)
            heur_uncapped = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id, max_directives=None)
            self.assertEqual(len(heur_8["directives"]), 8)
            self.assertGreater(len(heur_uncapped["directives"]), 8)

            locs = [
                {"path": "tests/test_q.py", "qualified_name": f"test_c{i}", "start_line": i * 3, "end_line": i * 3 + 2}
                for i in range(1, 6)
            ]
            # Suppose candidate 3 is in P0, others are outside P0; give cand 5 high public clue relevance
            p0_idx = {3}
            pub_scores = {1: 0.5, 2: 0.6, 3: 0.8, 4: 0.4, 5: 2.0}

            r_q0 = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr1", ranker="B0", k=8,
                locations=locs, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_8,
                fact_refs_by_id=refs_by_id, max_questions=2, question_policy="q0_rotate_2",
            )
            r_q1 = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr1", ranker="B0", k=8,
                locations=locs, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_8,
                fact_refs_by_id=refs_by_id, max_questions=4, question_policy="q1_rotate_4",
            )
            r_q2 = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr1", ranker="B0", k=8,
                locations=locs, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_8,
                fact_refs_by_id=refs_by_id, max_questions=2, question_policy="q2_public_balanced_2",
                public_cand_scores=pub_scores, p0_candidate_indices=p0_idx,
            )
            r_q3 = render_five_arm_evidence_blocks(
                model="deepseek-flash", task_id="org__repo__pr1", ranker="B0", k=8,
                locations=locs, base_relations=[], comparison_bundle=cmp_b, heuristics_bundle=heur_uncapped,
                fact_refs_by_id=refs_by_id, max_questions=2, question_policy="q3_public_balanced_2_uncapped",
                public_cand_scores=pub_scores, p0_candidate_indices=p0_idx,
            )

            # Byte-for-byte identical R / L / S / S+Repo across ALL 4 policies!
            for r_other in (r_q1, r_q2, r_q3):
                self.assertEqual(r_other.audit_errors, [])
                for arm in ("R", "L", "S", "S+Repo"):
                    self.assertEqual(r_other.arm_sha256[arm], r_q0.arm_sha256[arm])

            # Q1 renders up to 4 questions and tracks count-cap omission separately from budget omission
            self.assertEqual(len(r_q1.rendered_cs_questions), 4)
            self.assertEqual(r_q1.omitted_cs_by_count_cap + r_q1.omitted_cs_by_budget, r_q1.omitted_cs_questions_count)

            # Q2 covers BOTH in-P0 (cand 3) and out-of-P0 candidates!
            q2_cands = {c for q in r_q2.rendered_cs_questions for c in q["candidate_indices"]}
            self.assertIn(3, q2_cands)
            self.assertTrue(any(c not in p0_idx for c in q2_cands))

            # Q3 uncapped can reach candidate 5 (which had highest public score and was behind the 8-directive cap!)
            self.assertGreater(r_q3.available_cs_questions_count, r_q2.available_cs_questions_count)


if __name__ == "__main__":
    unittest.main()
