"""Unit tests for v5.1.5 T3 three-way candidate drift auditor."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_candidate_drift import (
    run_candidate_drift_audit,
    run_residual_replay_audit,
)


class TestV51CandidateDrift(unittest.TestCase):
    def test_identifies_cache_explained_vs_unexplained_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            p6_root = p / "p6"
            s1_root = p / "s1"
            (p6_root / "deepseek-flash/host/trace").mkdir(parents=True, exist_ok=True)
            (s1_root / "deepseek-flash").mkdir(parents=True, exist_ok=True)

            # Task 1: P6 == Fixed != OldG1 (explained by cache fix, recovers fn1)
            # Task 2: P6 != Fixed (unexplained residual drift)
            p6_cands = [
                {"task_id": "a__b__pr1", "test_id": "t.py::fn1", "deep_rank": 1},
                {"task_id": "a__b__pr1", "test_id": "t.py::c2", "deep_rank": 2},
                {"task_id": "a__b__pr2", "test_id": "t.py::x1", "deep_rank": 1},
            ]
            (p6_root / "deepseek-flash/host/trace/candidates.jsonl").write_text(
                "\n".join(json.dumps(x) for x in p6_cands) + "\n", encoding="utf-8"
            )
            old_g1 = [
                {"model_profile": "deepseek-flash", "task_id": "a__b__pr1", "test_id": "t.py::c2", "raw_deep_rank": 1},
                {"model_profile": "deepseek-flash", "task_id": "a__b__pr2", "test_id": "t.py::x1", "raw_deep_rank": 1},
            ]
            fixed = [
                {"model_profile": "deepseek-flash", "task_id": "a__b__pr1", "test_id": "t.py::fn1", "raw_deep_rank": 1},
                {"model_profile": "deepseek-flash", "task_id": "a__b__pr1", "test_id": "t.py::c2", "raw_deep_rank": 2},
                {"model_profile": "deepseek-flash", "task_id": "a__b__pr2", "test_id": "t.py::x2", "raw_deep_rank": 1},
            ]
            old_f = p / "old.jsonl"
            fix_f = p / "fix.jsonl"
            old_f.write_text("\n".join(json.dumps(x) for x in old_g1) + "\n", encoding="utf-8")
            fix_f.write_text("\n".join(json.dumps(x) for x in fixed) + "\n", encoding="utf-8")

            seals = [
                {"task_id": "a__b__pr1", "dataset": "train_pos157", "sealed": True, "canonical_p0": []},
                {"task_id": "a__b__pr2", "dataset": "train_pos157", "sealed": True, "canonical_p0": []},
            ]
            (s1_root / "deepseek-flash/native-train-seals.jsonl").write_text(
                "\n".join(json.dumps(x) for x in seals) + "\n", encoding="utf-8"
            )
            lbl_f = p / "labels.json"
            lbl_f.write_text(
                json.dumps({"a__b__pr1": {"gold_testcases": ["t.py::fn1"]}, "a__b__pr2": {"gold_testcases": ["t.py::x1"]}}),
                encoding="utf-8",
            )

            out_d = p / "out"
            res = run_candidate_drift_audit(
                p6_root=p6_root,
                old_gate1_features=old_f,
                fixed_features=fix_f,
                stage1_root=s1_root,
                models=["deepseek-flash"],
                train_labels_path=lbl_f,
                output_dir=out_d,
            )
            ms = res["models"]["deepseek-flash"]
            self.assertEqual(ms["p6_vs_old_g1_set_diff_tasks"], 1)
            self.assertEqual(ms["explained_by_cache_fix_set_tasks"], 1)
            self.assertEqual(ms["unexplained_p6_vs_fixed_set_tasks"], 1)
            self.assertEqual(ms["fn_lost_in_old_recovered_in_fixed"], 1)
            self.assertTrue((out_d / "candidate-drift.csv").is_file())
            self.assertTrue((out_d / "drift-summary.md").is_file())

    def test_residual_replay_reproduces_2401274_warm_cache_bug(self) -> None:
        """T5a: Verify same-tree replay reproduces P6 (2401274) helper drop while fixed stays consistent."""
        from tests.test_v51_source_index_cache import _build_t1_repo

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            t1_dir = p / "s1/deepseek-flash/train157__A_stage1/tasks/org__repo__pr1"
            t2_dir = p / "s1/deepseek-flash/train157__A_stage1/tasks/org__repo__pr2"
            task_md_text = "# PR\n\nFix `target_api(mode='strict')` handling.\n"
            for td in (t1_dir, t2_dir):
                (td / "workspace").mkdir(parents=True, exist_ok=True)
                (td / "experiment-inputs").mkdir(parents=True, exist_ok=True)
                _build_t1_repo(td / "workspace")
                (td / "experiment-inputs/task.md").write_text(task_md_text, encoding="utf-8")

            # Compute fixed D list for pr2
            sys.path.insert(0, str(PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch"))
            from public_static_evidence import build_or_load_source_index, extract_task_evidence

            idx_fix = build_or_load_source_index(t2_dir / "workspace", use_disk_cache=False)
            b_fix = extract_task_evidence(
                task_id="org__repo__pr2",
                task_markdown=task_md_text,
                index=idx_fix,
                canonical_p0=["tests/test_alpha.py::test_direct_api"],
            )
            fix_ids = [g.test_id for g in b_fix.groups]
            self.assertIn("tests/test_alpha.py::test_via_helper", fix_ids)

            # Simulate P6 recorded D list (what 2401274 warm cache produced: direct tests only, helper-only tests dropped)
            p6_rec_ids = [
                mid for mid in fix_ids
                if mid in (
                    "tests/test_alpha.py::test_direct_api",
                    "tests/test_alpha.py::test_both_direct_and_helper",
                    "tests/test_alpha.py::test_no_target_call",
                )
            ]
            p6_root = p / "p6"
            (p6_root / "deepseek-flash/host/trace").mkdir(parents=True, exist_ok=True)
            (p6_root / "deepseek-flash/materials").mkdir(parents=True, exist_ok=True)
            (p6_root / "deepseek-flash/host/trace/candidates.jsonl").write_text(
                "\n".join(
                    json.dumps({"task_id": "org__repo__pr2", "test_id": mid, "deep_rank": i})
                    for i, mid in enumerate(p6_rec_ids, start=1)
                ) + "\n",
                encoding="utf-8",
            )
            plan = {
                "items": [
                    {
                        "task_id": "org__repo__pr1",
                        "dataset": "train_pos157",
                        "stage1_task_dir": str(t1_dir),
                        "tree_sha256": idx_fix.tree_sha256,
                        "canonical_p0": ["tests/test_alpha.py::test_direct_api"],
                    },
                    {
                        "task_id": "org__repo__pr2",
                        "dataset": "train_pos157",
                        "stage1_task_dir": str(t2_dir),
                        "tree_sha256": idx_fix.tree_sha256,
                        "canonical_p0": ["tests/test_alpha.py::test_direct_api"],
                    },
                ]
            }
            (p6_root / "deepseek-flash/materials/paired-plan.json").write_text(
                json.dumps(plan), encoding="utf-8"
            )

            s1_root = p / "s1"
            (s1_root / "deepseek-flash/train157__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": "org__repo__pr1"}, {"task_id": "org__repo__pr2"}]}),
                encoding="utf-8",
            )
            (s1_root / "deepseek-flash/native-train-seals.jsonl").write_text(
                "\n".join(
                    json.dumps({
                        "task_id": tid,
                        "dataset": "train_pos157",
                        "sealed": True,
                        "canonical_p0": ["tests/test_alpha.py::test_direct_api"],
                    })
                    for tid in ("org__repo__pr1", "org__repo__pr2")
                ) + "\n",
                encoding="utf-8",
            )
            fix_f = p / "fixed-features.jsonl"
            fix_f.write_text(
                "\n".join(
                    json.dumps({"model_profile": "deepseek-flash", "task_id": "org__repo__pr2", "test_id": mid, "raw_deep_rank": i})
                    for i, mid in enumerate(fix_ids, start=1)
                ) + "\n",
                encoding="utf-8",
            )
            lbl_f = p / "labels.json"
            lbl_f.write_text(
                json.dumps({
                    "org__repo__pr1": {"gold_testcases": ["tests/test_alpha.py::test_via_helper"]},
                    "org__repo__pr2": {"gold_testcases": ["tests/test_alpha.py::test_via_helper"]},
                }),
                encoding="utf-8",
            )

            out_d = p / "replay-out"
            res = run_residual_replay_audit(
                p6_root=p6_root,
                fixed_features=fix_f,
                stage1_root=s1_root,
                models=["deepseek-flash"],
                train_labels_path=lbl_f,
                output_dir=out_d,
            )
            self.assertFalse(res["any_fixed_inconsistent"])
            self.assertTrue(res["can_continue_new_batch"])
            cm = res["counts_by_model"]["deepseek-flash"]
            self.assertEqual(cm["reproducible_p6_warm_cache_bug"], 1)
            self.assertTrue((out_d / "residual-replay.csv").is_file())
            self.assertTrue((out_d / "residual-impact.md").is_file())


if __name__ == "__main__":
    unittest.main()
