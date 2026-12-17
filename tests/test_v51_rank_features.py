"""Unit tests for v5.1.5 Gate 1 (P7.0+P7.1) deterministic AST structural features."""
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
    FEATURE_RULE_VERSION,
    build_or_load_source_index,
    extract_d_layer_structural_features,
    extract_task_evidence,
)
from experiment.openspec_routed.v51_rank_features import export_public_d_features


def _build_structural_test_repo(root: Path) -> None:
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "pkg/engine.py").write_text(
        "def run_transform(data, mode='auto', strict=False):\n"
        "    return str(data)\n",
        encoding="utf-8",
    )
    (root / "tests/test_engine.py").write_text(
        "import pytest\n"
        "from pkg.engine import run_transform\n\n"
        "def _shared_verify(val):\n"
        "    assert val is not None\n\n"
        "@pytest.mark.parametrize('inp,exp', [('a', 'a'), ('b', 'b')])\n"
        "def test_param_table_exact_count(inp, exp):\n"
        "    out = run_transform(inp, mode='fast')\n"
        "    assert out.count(exp) == 1\n\n"
        "def test_membership_check():\n"
        "    out = run_transform('hello', mode='auto')\n"
        "    assert 'hel' in out\n\n"
        "def test_multi_callsite_warnings():\n"
        "    with pytest.warns(FutureWarning):\n"
        "        r1 = run_transform('x')\n"
        "    r2 = run_transform('x', mode='strict')\n"
        "    assert r1 == r2\n\n"
        "def test_shared_helper_only():\n"
        "    out = run_transform('z')\n"
        "    _shared_verify(out)\n\n"
        "@pytest.mark.skip(reason='deprecated path')\n"
        "def test_skipped_pass_override():\n"
        "    pass\n",
        encoding="utf-8",
    )


class TestV51RankFeatures(unittest.TestCase):
    def test_pack_a_and_pack_b_deterministic_ast_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _build_structural_test_repo(root)
            idx = build_or_load_source_index(root)
            task_md = (
                "# PR\n\n"
                "Change default behavior of `run_transform(mode='auto')` and emit FutureWarning; "
                "also review skipped deprecated test `test_skipped_pass_override`.\n"
            )
            bundle = extract_task_evidence(
                task_id="synth__p7",
                task_markdown=task_md,
                index=idx,
                canonical_p0=["tests/test_engine.py::test_membership_check"],
            )
            f_rows, r_rows = extract_d_layer_structural_features(
                index=idx,
                bundle=bundle,
                task_markdown=task_md,
                canonical_p0=["tests/test_engine.py::test_membership_check"],
                model_profile="deepseek-flash",
            )
            by_id = {r["test_id"]: r for r in f_rows}
            self.assertEqual(len(f_rows), len(bundle.groups))
            self.assertTrue(all(r["rule_version"] == FEATURE_RULE_VERSION for r in f_rows))
            self.assertGreater(len(r_rows), 0)

            # 1. Parametrized table + exact_count assertion
            r_param = by_id["tests/test_engine.py::test_param_table_exact_count"]
            self.assertEqual(r_param["a_target_call_match"], "exact_prod_binding")
            self.assertEqual(r_param["a_case_table_owner"], "parametrize_table")
            self.assertEqual(r_param["a_case_rows_known"], 2)
            self.assertFalse(r_param["a_case_rows_truncated"])
            self.assertTrue(r_param["a_has_exact_count_assert"])
            self.assertTrue(r_param["a_local_assertion"])
            self.assertFalse(r_param["a_shared_check_only"])
            self.assertTrue(r_param["b_has_explicit_task_kwarg"])

            # 2. Membership assertion
            r_mem = by_id["tests/test_engine.py::test_membership_check"]
            self.assertTrue(r_mem["a_has_membership_assert"])
            self.assertTrue(r_mem["in_p0"])

            # 3. Multi-callsite mix (omitted default + explicit kwarg) + pytest.warns
            r_mix = by_id["tests/test_engine.py::test_multi_callsite_warnings"]
            self.assertTrue(r_mix["b_multi_callsite_mix"])
            self.assertTrue(r_mix["b_has_omitted_task_kwarg"])
            self.assertTrue(r_mix["b_has_explicit_task_kwarg"])
            self.assertEqual(r_mix["b_warning_capture_mode"], "pytest_warns")
            self.assertTrue(r_mix["b_nlp_clue_default_mention"])
            self.assertTrue(r_mix["b_nlp_clue_deprecation_warning"])

            # 4. Shared helper assertion only
            r_sh = by_id["tests/test_engine.py::test_shared_helper_only"]
            self.assertFalse(r_sh["a_local_assertion"])
            self.assertTrue(r_sh["a_shared_check_only"])

            # 5. Pass-only body with @skip decorator
            r_skip = by_id["tests/test_engine.py::test_skipped_pass_override"]
            self.assertTrue(r_skip["b_pass_body_with_guard"])
            self.assertEqual(r_skip["b_guard_applies"], "direct_decorator")

    def test_export_public_d_features_cli_pipeline_zero_leakage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root = tmp_p / "stage1"
            m_s1 = s1_root / "deepseek-flash"
            tid = "synth__pr1"
            t_dir = m_s1 / "train157__A_stage1/tasks" / tid
            _build_structural_test_repo(t_dir / "workspace")
            (t_dir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
            (t_dir / "experiment-inputs/task.md").write_text(
                "# PR\n\nChange `run_transform(mode='auto')` default.\n",
                encoding="utf-8",
            )
            (m_s1 / "train157__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": tid, "task_dir": str(t_dir), "base_sha": "abc"}]}),
                encoding="utf-8",
            )
            (m_s1 / "native-train-seals.jsonl").write_text(
                json.dumps({
                    "task_id": tid,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": ["tests/test_engine.py::test_membership_check"],
                }) + "\n",
                encoding="utf-8",
            )

            out_dir = tmp_p / "out"
            summary = export_public_d_features(
                stage1_root=s1_root,
                models=["deepseek-flash"],
                output_dir=out_dir,
            )
            self.assertEqual(summary["live_model_calls_made"], 0)
            self.assertGreater(summary["total_feature_rows"], 0)
            self.assertEqual(summary["models"]["deepseek-flash"]["a1_location_audit_errors"], 0)
            # Confirm zero gold/label/Q keys exist in exported rows
            forbidden = {"gold", "is_fn", "is_fp", "is_tp", "q2a", "q2b", "q3a", "fault_layer"}
            for ln in (out_dir / "public-features.jsonl").read_text(encoding="utf-8").splitlines():
                row = json.loads(ln)
                self.assertFalse(forbidden & set(row.keys()))


if __name__ == "__main__":
    unittest.main()
