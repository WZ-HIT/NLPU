"""Tests for field-weighted BM25 scoring, B2 coordinate ascent, and G Recall@100 calibration."""
from __future__ import annotations

import math
from pathlib import Path
import tempfile
import unittest

from ti_toolkit.constants import CORE_FIELDS, WEIGHT_PRESETS
from ti_toolkit.fitting import (
    calibrate_single_field_recall,
    extract_feature_matrix,
    fit_coordinate_ascent,
    fit_leave_one_repo_out,
    fit_unified_joint,
    grouped_split,
    has_numpy,
    load_feature_cache,
    map_recalls_to_integer_weights,
    normalize_weights,
    save_feature_cache,
)
from ti_toolkit.query import extract_query_clauses, tokens
from ti_toolkit.scoring import (
    compute_statistics,
    match_document,
    rank_documents,
    score_document,
    vectorize,
)


def _make_doc(identity: str, path: str, field_pairs: list[tuple[str, str]]) -> dict:
    fields = [
        {"field": field, "ref": f"/{field.replace('.', '/')}/{i}", "text": text}
        for i, (field, text) in enumerate(field_pairs)
    ]
    return {"id": identity, "path": path, "fields": fields, "vectors": vectorize(fields)}


class TestScoringAndFitting(unittest.TestCase):
    def test_hand_calculated_bm25_and_weight_flip_example(self) -> None:
        """Reproduce the exact worked example from G_WEIGHT_CALIBRATION.md Section 6."""
        doc_a = _make_doc("tests/a.py::test_a", "tests/a.py", [("identity", "timeout")])
        doc_b = _make_doc("tests/b.py::test_b", "tests/b.py", [("facts.calls", "timeout")])
        docs = [doc_a, doc_b]
        stats = compute_statistics(docs, fields=CORE_FIELDS)

        # IDF = log(1 + (2 - 2 + 0.5) / (2 + 0.5)) = log(1 + 0.5 / 2.5) = log(1.2)
        expected_idf = math.log(1.2)
        # L=1, avgL=0.5 -> denom = 1 + 1.2*(0.25 + 0.75*2) = 3.1 -> bm25 = idf*2.2/3.1
        # plus exact match bonus = idf -> unit_score = idf * (2.2/3.1 + 1) ≈ 0.311711
        unit_score = expected_idf * (2.2 / 3.1 + 1.0)
        self.assertAlmostEqual(unit_score, 0.311711, places=5)

        # Under B0 manual weights (identity=8, facts.calls=4): A ranks ahead of B
        ranked_b0 = rank_documents(docs, stats, ["timeout"], WEIGHT_PRESETS["b0_manual"])
        self.assertEqual([d["id"] for d, _, _ in ranked_b0], ["tests/a.py::test_a", "tests/b.py::test_b"])
        self.assertAlmostEqual(ranked_b0[0][2], 8.0 * unit_score, places=10)
        self.assertAlmostEqual(ranked_b0[1][2], 4.0 * unit_score, places=10)

        # Under G calibrated weights (identity=7, facts.calls=8): B ranks ahead of A
        ranked_g = rank_documents(docs, stats, ["timeout"], WEIGHT_PRESETS["g_four_repo_recall100"])
        self.assertEqual([d["id"] for d, _, _ in ranked_g], ["tests/b.py::test_b", "tests/a.py::test_a"])
        self.assertAlmostEqual(ranked_g[0][2], 8.0 * unit_score, places=10)
        self.assertAlmostEqual(ranked_g[1][2], 7.0 * unit_score, places=10)

    def test_feature_matrix_dot_product_matches_score_document_exactly(self) -> None:
        docs = [
            _make_doc(
                "tests/t1.py::TestA.test_one",
                "tests/t1.py",
                [
                    ("identity", "tests/t1.py::TestA.test_one"),
                    ("path", "tests/t1.py"),
                    ("owner", "TestA"),
                    ("facts.calls", "HttpClient.connect_timeout"),
                    ("facts.assertions", "assert status == 200"),
                    ("facts.mock", "mock.patch('timeout')"),
                ],
            ),
            _make_doc(
                "tests/t2.py::test_two",
                "tests/t2.py",
                [
                    ("identity", "tests/t2.py::test_two"),
                    ("path", "tests/t2.py"),
                    ("facts.calls", "timeout"),
                    ("facts.parameters", "@pytest.mark.parametrize('timeout', [1, 2])"),
                ],
            ),
        ]
        stats = compute_statistics(docs, fields=CORE_FIELDS)
        queries = ["timeout", "HttpClient"]
        weights = WEIGHT_PRESETS["b2_unified_4repo"]
        w_vec = [weights[f] for f in CORE_FIELDS]

        x, eligible = extract_feature_matrix(docs, stats, queries, fields=CORE_FIELDS, use_numpy=False)
        for i, doc in enumerate(docs):
            ok, hits = match_document(doc, queries)
            self.assertEqual(eligible[i], ok)
            expected = score_document(doc, queries, hits, stats, weights, fields=CORE_FIELDS)
            dot_val = sum(a * b for a, b in zip(x[i], w_vec))
            self.assertAlmostEqual(dot_val, expected, places=11)

        # Round-trip feature cache (.json.gz universal)
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "feat.json.gz"
            save_feature_cache(cache_file, [d["id"] for d in docs], x, eligible, fields=CORE_FIELDS)
            loaded = load_feature_cache(cache_file, use_numpy=False)
            self.assertEqual(loaded["ids"], [d["id"] for d in docs])
            self.assertEqual(loaded["x"], x)
            self.assertEqual(loaded["eligible"], eligible)

            if has_numpy():
                npz_file = Path(tmp) / "feat.npz"
                x_np, e_np = extract_feature_matrix(docs, stats, queries, fields=CORE_FIELDS, use_numpy=True)
                save_feature_cache(npz_file, [d["id"] for d in docs], x_np, e_np, fields=CORE_FIELDS)
                loaded_np = load_feature_cache(npz_file, use_numpy=True)
                self.assertEqual(loaded_np["x"].tolist(), x)

    def test_query_clause_extraction_and_tokenization(self) -> None:
        self.assertEqual(tokens("HttpClient_retryTimeout2"), ["http", "client", "retry", "timeout2"])
        text = "Fix HttpClient.connect_timeout in https://github.com/org/repo/pull/1 with retry_policy"
        clauses = extract_query_clauses(text)
        self.assertIn("HttpClient.connect_timeout", clauses)
        self.assertIn("retry_policy", clauses)
        self.assertNotIn("Fix", clauses)
        self.assertNotIn("https", clauses)

    def test_g_recall_mapping_reproduces_four_repo_table(self) -> None:
        """Exact 4-repo PR-macro Recall@100 values from G_WEIGHT_CALIBRATION.md."""
        four_repo_recalls = {
            "identity": 0.43024651,
            "path": 0.23819447,
            "owner": 0.11795011,
            "dependencies": 0.30202071,
            "facts.assertions": 0.20374072,
            "facts.assignments": 0.24206682,
            "facts.calls": 0.4629078242184726,
            "facts.conditions": 0.09933903,
            "facts.mock": 0.05006614,
            "facts.parameters": 0.08993853,
        }
        mapped = map_recalls_to_integer_weights(four_repo_recalls, max_weight=8, min_weight=1)
        expected = {k: int(v) for k, v in WEIGHT_PRESETS["g_four_repo_recall100"].items()}
        self.assertEqual(mapped, expected)

    def test_b2_coordinate_ascent_and_g_calibration_on_synthetic_multi_repo_frames(self) -> None:
        # Synthetic dataset where `facts.calls` (col 6) strongly identifies gold tests
        # while `path` (col 1) is a distractor.
        frames = []
        for repo_idx, repo in enumerate(("org/alpha", "org/beta")):
            for base_idx in range(5):
                base_sha = f"{repo_idx}{base_idx}" * 20
                x = []
                field_eligible = []
                gold = []
                for doc_i in range(12):
                    row = [0.0] * len(CORE_FIELDS)
                    fe = [False] * len(CORE_FIELDS)
                    is_gold = doc_i == 11
                    if is_gold:
                        row[6] = 4.0  # facts.calls
                        fe[6] = True
                        row[1] = 0.2  # weak path
                        fe[1] = True
                    else:
                        row[1] = 6.0  # strong distractor path (beats gold under uniform weights!)
                        fe[1] = True
                        row[6] = 0.1
                        fe[6] = True
                    x.append(row)
                    field_eligible.append(fe)
                    gold.append(is_gold)
                frames.append({
                    "task_id": f"{repo}__pr{base_idx}",
                    "repo": repo,
                    "base_sha": base_sha,
                    "x": x,
                    "eligible": [True] * 12,
                    "field_eligible": field_eligible,
                    "gold": gold,
                    "gold_count": 1,
                })

        # Verify leak-free base-group split
        split = grouped_split(frames, folds=5, seed=42)
        for f_id in range(5):
            in_fold = {(d["repo"], d["base_sha"]) for d in frames if split[d["task_id"]] == f_id}
            out_fold = {(d["repo"], d["base_sha"]) for d in frames if split[d["task_id"]] != f_id}
            self.assertEqual(in_fold & out_fold, set())

        # B2 unified coordinate ascent should raise facts.calls well above path and reach Recall@8 == 1.0
        unified = fit_unified_joint(frames, folds=5, seed=42, restarts=3, sweeps=3)
        self.assertAlmostEqual(sum(unified["weight_vector"]) / len(CORE_FIELDS), 1.0, places=9)
        self.assertGreater(unified["weights"]["facts.calls"], unified["weights"]["path"])
        self.assertAlmostEqual(unified["validation_objective"][0], 1.0, places=9)

        # B2 leave-one-repo-out produces one model per repository
        loro = fit_leave_one_repo_out(frames, folds=4, seed=42, restarts=2, sweeps=2)
        self.assertEqual(set(loro.keys()), {"org/alpha", "org/beta"})
        for repo_model in loro.values():
            self.assertGreater(repo_model["weights"]["facts.calls"], repo_model["weights"]["path"])

        # G single-field calibration with cutoff=1 should assign facts.calls = 8 and path = 1
        cal = calibrate_single_field_recall(frames, cutoff=1, max_weight=8, min_weight=1)
        self.assertEqual(cal["primary_pr_macro_weights"]["facts.calls"], 8)
        self.assertEqual(cal["primary_pr_macro_weights"]["path"], 1)
        self.assertEqual(cal["secondary_repo_macro_weights"]["facts.calls"], 8)

    def test_normalize_weights_edge_cases(self) -> None:
        self.assertEqual(normalize_weights([0.0, 0.0, 0.0]), [1.0, 1.0, 1.0])
        self.assertEqual(normalize_weights([-5.0, 2.0]), [0.0, 2.0])


if __name__ == "__main__":
    unittest.main()
