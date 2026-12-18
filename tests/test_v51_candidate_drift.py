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

from experiment.openspec_routed.v51_candidate_drift import run_candidate_drift_audit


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


if __name__ == "__main__":
    unittest.main()
