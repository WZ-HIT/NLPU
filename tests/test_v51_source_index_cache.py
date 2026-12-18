"""Regression tests for T1: source_index cold-build vs warm-cache helper callsite parity."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = PROJECT_ROOT / "sdd-bench/scrapy-sdd"
for p in (PROJECT_ROOT, BENCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import batch.public_static_evidence.source_index as si
from batch.public_static_evidence import (
    build_or_load_source_index,
    extract_d_layer_structural_features,
    extract_task_evidence,
)

LONG_TEST_NAME = (
    "test_with_very_long_name_exceeding_sixty_four_characters_calling_same_file_helper_for_t1_parity"
)


def _build_t1_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)

    (root / "pkg/core.py").write_text(
        "def target_api(x, mode='default'):\n"
        "    return x\n",
        encoding="utf-8",
    )
    (root / "tests/test_empty.py").write_text("", encoding="utf-8")
    (root / "tests/test_alpha.py").write_text(
        "from pkg.core import target_api\n\n"
        "def helper(val):\n"
        "    return target_api(val, mode='strict')\n\n"
        "def test_via_helper():\n"
        "    res = helper('a')\n"
        "    assert res == 'a'\n\n"
        "def test_direct_api():\n"
        "    res = target_api('b')\n"
        "    assert res == 'b'\n\n"
        "def test_both_direct_and_helper():\n"
        "    r1 = target_api('c')\n"
        "    r2 = helper('c')\n"
        "    assert r1 == r2\n\n"
        "def test_no_target_call():\n"
        "    assert 1 + 1 == 2\n\n"
        f"def {LONG_TEST_NAME}():\n"
        "    assert helper('long') == 'long'\n\n"
        "class TestWithClassHelper:\n"
        "    def _cls_helper(self, v):\n"
        "        return target_api(v)\n\n"
        "    def test_via_cls_helper(self):\n"
        "        assert self._cls_helper('k') == 'k'\n",
        encoding="utf-8",
    )
    # Different file with same-named UNRELATED helper (must NOT inherit test_alpha's target_api!)
    (root / "tests/test_beta.py").write_text(
        "def helper(val):\n"
        "    return str(val)\n\n"
        "def test_other_file_same_helper():\n"
        "    assert helper(123) == '123'\n",
        encoding="utf-8",
    )


def _snapshot_pipeline(repo: Path, cache_dir: Path | None, use_disk_cache: bool) -> dict:
    task_md = "# PR\n\nFix `target_api(mode='strict')` handling.\n"
    idx = build_or_load_source_index(repo, cache_dir=cache_dir, use_disk_cache=use_disk_cache)
    bundle = extract_task_evidence(
        task_id="t1__synth",
        task_markdown=task_md,
        index=idx,
        canonical_p0=["tests/test_alpha.py::test_direct_api"],
    )
    f_rows, r_rows = extract_d_layer_structural_features(
        index=idx,
        bundle=bundle,
        task_markdown=task_md,
        canonical_p0=["tests/test_alpha.py::test_direct_api"],
        model_profile="deepseek-flash",
    )
    return {
        "tree_sha256": idx.tree_sha256,
        "cache_hit": getattr(idx, "cache_hit", None),
        "target_api_callers": list(idx.tests_by_called_leaf_lower.get("target_api", [])),
        "tests_by_called_leaf_lower": idx.tests_by_called_leaf_lower,
        "pool_ids": bundle.candidate_pool_ids,
        "deep_order": [[g.test_id, g.score, g.entry_paths] for g in bundle.groups],
        "top4": [g.test_id for g in bundle.groups[:4]],
        "top6": [g.test_id for g in bundle.groups[:6]],
        "top8": [g.test_id for g in bundle.groups[:8]],
        "top12": [g.test_id for g in bundle.groups[:12]],
        "features": f_rows,
        "refs": r_rows,
    }


class TestV51SourceIndexCache(unittest.TestCase):
    def test_no_cache_cold_build_and_warm_cache_hit_are_identical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            repo = tmp_p / "repo"
            cache_dir = tmp_p / "cache"
            _build_t1_repo(repo)

            # Clear in-memory per-file cache to guarantee clean cold build
            si._PER_FILE_CACHE.clear()
            snap_nocache = _snapshot_pipeline(repo, cache_dir=None, use_disk_cache=False)

            si._PER_FILE_CACHE.clear()
            snap_cold = _snapshot_pipeline(repo, cache_dir=cache_dir, use_disk_cache=True)

            # Verify expected callers on cold build:
            callers = snap_cold["target_api_callers"]
            self.assertIn("tests/test_alpha.py::test_via_helper", callers)
            self.assertIn("tests/test_alpha.py::test_direct_api", callers)
            self.assertIn("tests/test_alpha.py::test_both_direct_and_helper", callers)
            self.assertIn(f"tests/test_alpha.py::{LONG_TEST_NAME}", callers)
            self.assertIn("tests/test_alpha.py::TestWithClassHelper.test_via_cls_helper", callers)
            # Test C appears ONLY once (deduplicated)
            self.assertEqual(callers.count("tests/test_alpha.py::test_both_direct_and_helper"), 1)
            # Test D in another file must NOT inherit test_alpha's helper -> target_api
            self.assertNotIn("tests/test_beta.py::test_other_file_same_helper", callers)
            self.assertNotIn("tests/test_alpha.py::test_no_target_call", callers)

            # Warm cache hit in-process with AST summarizers patched to RAISE on any re-parse (proves cache hit!)
            si._PER_FILE_CACHE.clear()
            with mock.patch.object(si, "_summarize_prod_file", side_effect=AssertionError("Unexpected prod re-parse on warm cache")):
                with mock.patch.object(si, "_summarize_test_or_conftest_file", side_effect=AssertionError("Unexpected test re-parse on warm cache")):
                    snap_warm_inproc = _snapshot_pipeline(repo, cache_dir=cache_dir, use_disk_cache=True)

            # Warm cache hit in a SECOND Python process
            sub_code = (
                "import json, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(PROJECT_ROOT)!r}); sys.path.insert(0, {str(BENCH_ROOT)!r}); "
                "from tests.test_v51_source_index_cache import _snapshot_pipeline; "
                f"out = _snapshot_pipeline(Path({str(repo)!r}), Path({str(cache_dir)!r}), True); "
                "print(json.dumps(out, sort_keys=True))"
            )
            cp = subprocess.run([sys.executable, "-c", sub_code], capture_output=True, text=True, check=True, timeout=30)
            snap_warm_subproc = json.loads(cp.stdout)

            self.assertFalse(snap_cold["cache_hit"])
            self.assertTrue(snap_warm_inproc["cache_hit"])
            self.assertTrue(snap_warm_subproc["cache_hit"])

            # Compare all 4 paths on every structural output
            for label, other in (
                ("cold_vs_nocache", snap_cold),
                ("warm_inproc_vs_nocache", snap_warm_inproc),
                ("warm_subproc_vs_nocache", snap_warm_subproc),
            ):
                self.assertEqual(snap_nocache["tree_sha256"], other["tree_sha256"], msg=label)
                self.assertEqual(snap_nocache["tests_by_called_leaf_lower"], other["tests_by_called_leaf_lower"], msg=label)
                self.assertEqual(snap_nocache["pool_ids"], other["pool_ids"], msg=label)
                self.assertEqual(snap_nocache["deep_order"], other["deep_order"], msg=label)
                self.assertEqual(snap_nocache["top4"], other["top4"], msg=label)
                self.assertEqual(snap_nocache["top6"], other["top6"], msg=label)
                self.assertEqual(snap_nocache["top8"], other["top8"], msg=label)
                self.assertEqual(snap_nocache["top12"], other["top12"], msg=label)
                self.assertEqual(snap_nocache["features"], other["features"], msg=label)
                self.assertEqual(snap_nocache["refs"], other["refs"], msg=label)

            # Edit 1 test file -> tree_sha256 must invalidate cache and reflect new call
            (repo / "tests/test_alpha.py").write_text(
                (repo / "tests/test_alpha.py").read_text(encoding="utf-8") + "\n# 1-line edit\n",
                encoding="utf-8",
            )
            snap_edited = _snapshot_pipeline(repo, cache_dir=cache_dir, use_disk_cache=True)
            self.assertNotEqual(snap_edited["tree_sha256"], snap_cold["tree_sha256"])


if __name__ == "__main__":
    unittest.main()
