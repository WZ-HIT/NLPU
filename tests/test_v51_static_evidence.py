"""Stdlib unittest suite for v5.1 zero-oracle static evidence, isolation, and caching."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_EVIDENCE_PARENT = PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch"
if str(STATIC_EVIDENCE_PARENT) not in sys.path:
    sys.path.insert(0, str(STATIC_EVIDENCE_PARENT))

from public_static_evidence import (  # noqa: E402
    ANALYZER_VERSION,
    build_or_load_source_index,
    extract_task_clues,
    extract_task_evidence,
    render_equal_source_ls_pair,
)
from public_static_evidence.analyzers import _make_verified_span  # noqa: E402


def _build_synthetic_repo(root: Path) -> None:
    (root / "mypkg").mkdir(parents=True, exist_ok=True)
    (root / "tests/sub").mkdir(parents=True, exist_ok=True)

    (root / "mypkg/__init__.py").write_text("from .io_mod import parse_table, render_page\n", encoding="utf-8")
    (root / "mypkg/io_mod.py").write_text(
        "class LinearSVC:\n"
        "    def __init__(self, max_iter=1000, tol=1e-4):\n"
        "        self.max_iter = max_iter\n"
        "        self.tol = tol\n\n"
        "def parse_table(stream, dtype=None, engine='c', strict_header=False):\n"
        "    return stream\n\n"
        "def render_page(html_bytes, callback=None):\n"
        "    return True\n",
        encoding="utf-8",
    )
    # Intentionally include one broken syntax file to ensure graceful resilience
    (root / "mypkg/broken_template.py").write_text("def broken(:\n    pass\n", encoding="utf-8")

    # Root conftest vs nested conftest shadowing
    (root / "tests/conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def arrow_guard(request):\n"
        "    if 'root_only' in request.fixturenames:\n"
        "        pytest.skip(reason='root guard')\n",
        encoding="utf-8",
    )
    (root / "tests/sub/conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def arrow_guard(request):\n"
        "    if 'all_engines' in request.fixturenames:\n"
        "        eng = request.getfixturevalue('all_engines')\n"
        "        if eng.engine == 'pyarrow':\n"
        "            pytest.skip(reason='arrow single line issue')\n",
        encoding="utf-8",
    )
    (root / "tests/sub/test_table.py").write_text(
        "from io import StringIO\n"
        "import pytest\n"
        "from mypkg.io_mod import LinearSVC, parse_table, render_page\n\n"
        "skip_arrow = pytest.mark.usefixtures('arrow_guard')\n\n"
        "@skip_arrow\n"
        "def test_single_line_dup_cols(all_engines):\n"
        "    raw = 'col,col'\n"
        "    out1 = parse_table(StringIO(raw), dtype={'col': 'u1', 'col.1': 'f'})\n"
        "    out2 = parse_table(StringIO(raw))\n"
        "    assert out1 is not None and out2 is not None\n\n"
        "def test_multiline_with_newline(all_engines):\n"
        "    raw = 'col1,col2\\n1,2\\n'\n"
        "    out = parse_table(StringIO(raw))\n"
        "    assert len(str(out)) > 0\n\n"
        "def test_nested_float_param_validation():\n"
        "    cfg = {'estimators': [('clf', LinearSVC(max_iter=5e4))]}\n"
        "    clf = LinearSVC(**{'tol': 1e-3})\n"
        "    assert cfg and clf\n\n"
        "def test_render_page_html_callback():\n"
        "    def check_cb(path):\n"
        "        content = '<base href=\"x\">'\n"
        "        assert '<base' in content\n"
        "    assert render_page(b'<html></html>', callback=check_cb)\n\n"
        "def test_render_page_timing_only():\n"
        "    import time\n"
        "    t0 = time.perf_counter()\n"
        "    def noop_cb(path):\n"
        "        return True\n"
        "    render_page(b'<html></html>', callback=noop_cb)\n"
        "    elapsed = time.perf_counter() - t0\n"
        "    assert elapsed < 5.0\n",
        encoding="utf-8",
    )


class TestV51StaticEvidence(unittest.TestCase):
    def test_no_hardcoded_benchmark_repos_or_pr_numbers(self) -> None:
        """Section 6.5 anti-overfitting rule: zero benchmark repo names or PR numbers in analyzer code."""
        pkg_dir = STATIC_EVIDENCE_PARENT / "public_static_evidence"
        forbidden = [
            "scrapy", "pandas", "matplotlib", "ansible", "django",
            "scikit-learn", "sklearn", "fastapi", "networkx",
            "70593", "23686", "7459", "3525", "5413", "66625",
        ]
        for py_f in sorted(pkg_dir.glob("*.py")):
            txt = py_f.read_text(encoding="utf-8").lower()
            for tok in forbidden:
                self.assertNotIn(tok, txt, f"Forbidden benchmark-specific token {tok!r} found in {py_f}")

    def test_v5_frozen_modules_untouched(self) -> None:
        """Verify frozen v5 SHA-256 locks remain 100% intact."""
        freeze_f = Path("/data2/wangzuohit/NLPU-experiments/v5-dev-suite-20261215-v1/v5-final-freeze.json")
        if not freeze_f.is_file():
            self.skipTest("Host v5 freeze manifest not mounted")
        doc = json.loads(freeze_f.read_text(encoding="utf-8"))
        locks = doc["locked_module_sha256"]
        paths = {
            "identity_resolver.py": PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch/public_v5/identity_resolver.py",
            "verify_draft.py": PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch/public_v5/verify_draft.py",
            "v5_verify_pipeline.py": PROJECT_ROOT / "experiment/openspec_routed/v5_verify_pipeline.py",
        }
        for name, expected_sha in locks.items():
            actual = hashlib.sha256(paths[name].read_bytes()).hexdigest()
            self.assertEqual(actual, expected_sha, f"Frozen v5 file {name} modified!")

    def test_cache_invalidation_on_same_path_and_file_count(self) -> None:
        """Section 6.5: same directory path and exact same file count/names must invalidate cache on 1-byte edit."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "repo"
            cache_dir = tmp_path / "cache"
            _build_synthetic_repo(repo)

            idx1 = build_or_load_source_index(repo, cache_dir=cache_dir, use_disk_cache=True)
            self.assertEqual(idx1.analyzer_version, ANALYZER_VERSION)

            cf = repo / "tests/sub/conftest.py"
            cf.write_text(cf.read_text(encoding="utf-8").replace("pyarrow", "fastparquet"), encoding="utf-8")

            idx2 = build_or_load_source_index(repo, cache_dir=cache_dir, use_disk_cache=True)
            self.assertNotEqual(idx2.tree_sha256, idx1.tree_sha256)
            st, fx_defs = idx2.resolve_fixture_for_test_file("tests/sub/test_table.py", "arrow_guard")
            self.assertEqual(st, "resolved")
            self.assertIn("fastparquet", fx_defs[0]["guards"][0]["condition"])

    def test_p0_four_categories_and_ls_equal_source_contract(self) -> None:
        """Verify 01-04 extraction, multi-callsite retention, conftest shadowing, and L/S equal source blocks."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _build_synthetic_repo(repo)
            idx = build_or_load_source_index(repo, use_disk_cache=False)

            task_md = (
                "# Pull request task\n\n"
                "## Title\n\n"
                "BUG: `parse_table(engine=\"pyarrow\")` fails on a single line without a trailing newline\n\n"
                "## Body\n\n"
                "Fixes parsing of mangled column headers on single-line inputs missing trailing newline.\n"
            )
            bundle = extract_task_evidence(task_id="synth__pr1", task_markdown=task_md, index=idx)
            top_grp = bundle.groups[0]
            self.assertEqual(top_grp.test_id, "tests/sub/test_table.py::test_single_line_dup_cols")
            self.assertTrue({"01_CALL_ARGS", "03_BOUNDARY_INPUT", "04_BYPASS_ENV_GUARD"}.issubset(set(top_grp.matched_categories)))

            # Verify BOTH callsites to parse_table are retained (not collapsed to 1)
            call_facts = [f for f in top_grp.facts if f.category == "01_CALL_ARGS" and f.relation.get("callee") == "parse_table"]
            self.assertEqual(len(call_facts), 2)
            self.assertIn("strict_header", call_facts[0].relation["omitted_defaults"])
            self.assertIn("dtype", call_facts[1].relation["omitted_defaults"])

            # Verify nearest conftest shadowing chose tests/sub/conftest.py (not tests/conftest.py)
            guard_facts = [f for f in top_grp.facts if f.category == "04_BYPASS_ENV_GUARD"]
            self.assertGreaterEqual(len(guard_facts), 1)
            self.assertIn("tests/sub/conftest.py", guard_facts[0].relation["fixture_definition"])
            self.assertIn("eng.engine == 'pyarrow'", guard_facts[0].relation["fixture_guards"][0]["condition"])

            # Verify L/S equal-source contract and 8 KiB cap
            pair = render_equal_source_ls_pair(index=idx, bundle=bundle, canonical_p0=[], max_groups=4, max_bytes=8192)
            self.assertLessEqual(pair.s_bytes, 8192)
            self.assertLessEqual(pair.l_bytes, pair.s_bytes)
            self.assertEqual(pair.displayed_candidate_ids[0], "tests/sub/test_table.py::test_single_line_dup_cols")
            self.assertIn("[tests/sub/conftest.py:", pair.l_text)
            self.assertIn("[tests/sub/conftest.py:", pair.s_text)
            self.assertNotIn("建议命中", pair.s_text)
            self.assertTrue(pair.trigger_decision["should_trigger"])

            # 2. Nested container float literal (`LinearSVM` -> inferred stem `linearsv` -> `LinearSVC(max_iter=5e4)`)
            task_md_svm = (
                "# Pull request task\n\n## Title\n\n"
                "Add parameter validation for LinearSVM `max_iter`\n"
            )
            clues_svm = extract_task_clues(task_md_svm)
            self.assertTrue(any(x["stem"] == "linearsv" for x in clues_svm.inferred_symbol_stems))
            b_svm = extract_task_evidence(task_id="synth__pr2", task_markdown=task_md_svm, index=idx)
            g_svm = next(g for g in b_svm.groups if g.test_id.endswith("test_nested_float_param_validation"))
            self.assertTrue(
                any(f.category == "01_CALL_ARGS" and f.relation.get("has_float_for_integral_literal") for f in g_svm.facts)
            )

            # 3. Callback output assertion vs timing-only contrastive sibling
            task_md_cb = (
                "# Pull request task\n\n## Title\n\n"
                "Fix HTML `<base>` tag replacement in `render_page`\n"
            )
            b_cb = extract_task_evidence(task_id="synth__pr3", task_markdown=task_md_cb, index=idx)
            self.assertEqual(b_cb.groups[0].test_id, "tests/sub/test_table.py::test_render_page_html_callback")
            self.assertIsNotNone(b_cb.groups[0].contrastive_sibling)
            self.assertTrue(b_cb.groups[0].contrastive_sibling["sibling_test_id"].endswith("test_render_page_timing_only"))

            # 4. Out-of-bounds span must fail closed (return None)
            bad_span = _make_verified_span(idx, {}, "tests/sub/test_table.py", 1, 99999)
            self.assertIsNone(bad_span)

    def test_zero_leakage_invariance_on_real_pandas_70593(self) -> None:
        """Section 6.5: isolated base copy with zero host labels/cards produces identical hash & finds target."""
        src_ws = Path(
            "/data2/wangzuohit/NLPU-experiments/v2.4-train157-baseline-20261204-v1/"
            "tasks/pandas-dev__pandas__pr70593/workspace"
        )
        src_task = Path(
            "/data2/wangzuohit/NLPU-experiments/v2.4-train157-baseline-20261204-v1/"
            "tasks/pandas-dev__pandas__pr70593/experiment-inputs/task.md"
        )
        if not src_ws.is_dir() or not src_task.is_file():
            self.skipTest("Local pandas #70593 base workspace not mounted")

        task_md = src_task.read_text(encoding="utf-8")
        idx_orig = build_or_load_source_index(src_ws, use_disk_cache=False)
        b_orig = extract_task_evidence(task_id="pandas-dev__pandas__pr70593", task_markdown=task_md, index=idx_orig)
        p_orig = render_equal_source_ls_pair(index=idx_orig, bundle=b_orig)

        target_id = "pandas/tests/io/parser/dtypes/test_empty.py::test_empty_with_mangled_column_pass_dtype_by_names"
        self.assertIn(
            target_id,
            p_orig.displayed_candidate_ids,
            f"Expected {target_id} in top-4 displayed candidates, got {p_orig.displayed_candidate_ids}",
        )
        self.assertIn("conftest.py", p_orig.s_text)
        self.assertIn("conftest.py", p_orig.l_text)
        self.assertIn("pyarrow", p_orig.s_text)

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            iso_root = tmp_path / "isolated_clean_copy"
            for sub in ("pandas/tests/io/parser", "pandas/io/parsers"):
                shutil.copytree(src_ws / sub, iso_root / sub)
            idx_iso1 = build_or_load_source_index(iso_root, use_disk_cache=False)
            b_iso1 = extract_task_evidence(task_id="clean_task", task_markdown=task_md, index=idx_iso1)
            p_iso1 = render_equal_source_ls_pair(index=idx_iso1, bundle=b_iso1)

            (tmp_path / "HOST-labels.json").write_text('{"clean_task": ["fake/path.py::test_fake"]}', encoding="utf-8")
            idx_iso2 = build_or_load_source_index(iso_root, use_disk_cache=False)
            b_iso2 = extract_task_evidence(task_id="clean_task", task_markdown=task_md, index=idx_iso2)
            p_iso2 = render_equal_source_ls_pair(index=idx_iso2, bundle=b_iso2)

            self.assertEqual(p_iso1.displayed_candidate_ids, p_iso2.displayed_candidate_ids)
            self.assertEqual(p_iso1.shared_source_sha256, p_iso2.shared_source_sha256)
            self.assertEqual(p_iso1.s_text, p_iso2.s_text)
            self.assertEqual(p_iso1.l_text, p_iso2.l_text)


class TestV51PipelineOrchestrator(unittest.TestCase):
    def test_stage1_live_model_safety_gate_refuses_without_explicit_flag(self) -> None:
        """run_v51_train_stage1 must fail closed unless authorize_live=True."""
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from experiment.openspec_routed.v51_static_evidence_pipeline import (
            _audit_single_fact_against_base,
            _equal_budget_bm25_retrieve,
            _normalize_title_stem,
            run_v51_train_stage1,
        )

        with self.assertRaises(RuntimeError):
            run_v51_train_stage1(authorize_live=False)

        self.assertEqual(
            _normalize_title_stem("[Backport 2.x] Fix #12345: handle empty CSV line"),
            _normalize_title_stem("BUG: handle empty CSV line (#12345)"),
        )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _build_synthetic_repo(repo)
            idx = build_or_load_source_index(repo, use_disk_cache=False)
            task_md = "## Title\n\nFix `parse_table` single line without trailing newline\n"
            pool, disp = _equal_budget_bm25_retrieve(idx, task_md, max_groups=4, max_bytes=8192)
            self.assertGreaterEqual(len(pool), 1)
            self.assertLessEqual(len(disp), 4)

            bundle = extract_task_evidence(task_id="t1", task_markdown=task_md, index=idx)
            fact_dict = bundle.groups[0].facts[0].to_dict()
            ok, code, _ = _audit_single_fact_against_base(fact_dict, repo)
            self.assertTrue(ok, f"Expected audit pass, got {code}")

    def test_seal_v51_train_stage1_outputs_reads_contract_draft_and_resolves_ids(self) -> None:
        """seal_v51_train_stage1_outputs reads planning-artifacts/detection-draft.json & seal.json via resolve_test_identity_list."""
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from experiment.openspec_routed.v51_static_evidence_pipeline import seal_v51_train_stage1_outputs

        with tempfile.TemporaryDirectory() as tmp:
            suite_root = Path(tmp) / "suite"
            for split_dir, tid, cands in (
                (
                    "train157__A_stage1",
                    "synth__pr1",
                    [{"path": "tests/sub/test_table.py", "symbols": ["test_single_line_dup_cols", "nonexistent_fn"]}],
                ),
                ("train_neg40__A_stage1", "synth__neg1", []),
            ):
                s1 = suite_root / "deepseek-flash" / split_dir
                t_dir = s1 / "tasks" / tid
                _build_synthetic_repo(t_dir / "workspace")
                (t_dir / "planning-artifacts").mkdir(parents=True, exist_ok=True)
                (t_dir / "planning-artifacts/detection-draft.json").write_text(
                    json.dumps({"candidates": cands}), encoding="utf-8"
                )
                (t_dir / "seal.json").write_text(
                    json.dumps({"state": "DETECT_SEALED", "task_id": tid}), encoding="utf-8"
                )
                (s1 / "plan.json").write_text(
                    json.dumps({"targets": [{"task_id": tid, "task_dir": str(t_dir)}]}), encoding="utf-8"
                )

            out = seal_v51_train_stage1_outputs(suite_root=suite_root, model_profile="deepseek-flash")
            self.assertEqual(out["sealed_count"], 2)
            self.assertEqual(out["pos_sealed_count"], 1)
            self.assertEqual(out["neg_sealed_count"], 1)
            rows = [json.loads(ln) for ln in Path(out["seals_jsonl"]).read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["canonical_p0"], ["tests/sub/test_table.py::test_single_line_dup_cols"])
            self.assertEqual(rows[1]["canonical_p0"], [])

    def test_native_visibility_classifier_and_stage2_rls_delta_merge(self) -> None:
        """Verify true output visibility classification, v5.1.3 P0 anchor expansion, and Stage-2 R/L/S delta/eval."""
        if str(PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(PROJECT_ROOT))
        from experiment.openspec_routed.v51_native_review import evaluate_method_visibility
        from experiment.openspec_routed.v51_paired_stage2 import (
            apply_stage2_delta,
            evaluate_paired_runs,
            parse_stage2_delta,
            render_stage2_rls_prompt,
        )

        # 1. Visibility distinction: command mention only vs returned file vs method def visible
        events = [
            {"command": "ls tests/sub/test_table.py", "output": "tests/sub/test_table.py\n", "exit_code": 0},
            {"command": "sed -n '1,20p' tests/sub/test_table.py", "output": "def test_single_line_dup_cols(all_engines):\n    pass\n", "exit_code": 0},
        ]
        self.assertEqual(
            evaluate_method_visibility(events, "tests/sub/test_table.py::test_single_line_dup_cols")["status"],
            "METHOD_DEF_VISIBLE",
        )
        self.assertEqual(
            evaluate_method_visibility(events, "tests/sub/test_table.py::test_render_page_timing_only")["status"],
            "FILE_RETURNED_METHOD_NOT_SHOWN",
        )
        self.assertEqual(
            evaluate_method_visibility(events, "tests/other/test_unseen.py::test_x")["status"],
            "NOT_SEEN",
        )

        # 2. v5.1.3 P0-conditioned reverse anchor expansion + Stage-2 delta parsing & conflict cancellation
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _build_synthetic_repo(repo)
            idx = build_or_load_source_index(repo, use_disk_cache=False)

            # Pure prose task with NO backticks: BM25 hybrid channel + P0 anchor finds related method
            b_p0 = extract_task_evidence(
                task_id="prose_p0",
                task_markdown="## Title\n\nFix table column header bug\n",
                index=idx,
                canonical_p0=["tests/sub/test_table.py::test_multiline_with_newline"],
            )
            self.assertIn("tests/sub/test_table.py::test_single_line_dup_cols", b_p0.candidate_pool_ids)

            delta, err = parse_stage2_delta(
                '```json\n{"add": ["tests/sub/test_table.py::test_single_line_dup_cols", "tests/sub/test_table.py::fake_fn", "tests/sub/test_table.py::test_multiline_with_newline"], '
                '"remove": ["tests/sub/test_table.py::test_multiline_with_newline"], "notes": "ok"}\n```'
            )
            self.assertIsNone(err)
            merged = apply_stage2_delta(
                repo_root=repo,
                canonical_p0=["tests/sub/test_table.py::test_multiline_with_newline"],
                delta=delta,
            )
            # test_multiline_with_newline was in both add & remove -> conflict canceled (kept in P0); fake_fn dropped; valid add kept
            self.assertFalse(merged["fallback_to_p0"])
            self.assertEqual(merged["conflict_canceled"], ["tests/sub/test_table.py::test_multiline_with_newline"])
            self.assertEqual(merged["dropped_invalid_add"], ["tests/sub/test_table.py::fake_fn"])
            self.assertEqual(
                merged["p1"],
                [
                    "tests/sub/test_table.py::test_multiline_with_newline",
                    "tests/sub/test_table.py::test_single_line_dup_cols",
                ],
            )
            # Safe fallback on None delta
            fb = apply_stage2_delta(repo_root=repo, canonical_p0=["tests/sub/test_table.py::test_multiline_with_newline"], delta=None)
            self.assertTrue(fb["fallback_to_p0"])
            self.assertEqual(fb["p1"], ["tests/sub/test_table.py::test_multiline_with_newline"])

            # Verify R/L/S prompt rendering & paired evaluation
            p_s = render_stage2_rls_prompt(arm="S", task_markdown="Fix bug", canonical_p0=[], evidence_markdown="REL")
            self.assertIn("Additional Static Candidate Relations", p_s)

            runs_f = Path(tmp) / "paired-runs.jsonl"
            lbl_f = Path(tmp) / "labels.json"
            lbl_f.write_text(json.dumps({"labels": {"t1": {"gold_testcases": ["a.py::test_1", "a.py::test_2"]}}}), encoding="utf-8")
            runs_f.write_text(
                json.dumps({
                    "task_id": "t1", "dataset": "train_pos157", "canonical_p0": ["a.py::test_1"],
                    "arms": {
                        "R": {"p1": ["a.py::test_1"]},
                        "L": {"p1": ["a.py::test_1"]},
                        "S": {"p1": ["a.py::test_1", "a.py::test_2"]},
                    },
                }) + "\n" + json.dumps({
                    "task_id": "n1", "dataset": "train_neg40", "canonical_p0": [],
                    "arms": {"R": {"p1": []}, "L": {"p1": []}, "S": {"p1": []}},
                }) + "\n",
                encoding="utf-8",
            )
            ev = evaluate_paired_runs(paired_runs_jsonl=runs_f, pos_labels_json=lbl_f)
            self.assertEqual(ev["macro_f1_by_arm"]["S"], 1.0)
            self.assertGreater(ev["macro_f1_by_arm"]["S"], ev["macro_f1_by_arm"]["L"])
            self.assertEqual(ev["negative_specificity"]["S"]["specificity"], 1.0)


if __name__ == "__main__":
    unittest.main()
