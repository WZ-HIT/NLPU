"""Unit tests for v5.1.5 Gate 1 (P7.2) host-only feature discrimination auditor."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_feature_audit import run_feature_audit
from experiment.openspec_routed.v51_rank_features import export_public_d_features
from tests.test_v51_rank_features import _build_structural_test_repo


class TestV51FeatureAudit(unittest.TestCase):
    def test_within_pr_pair_discrimination_and_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root = tmp_p / "stage1"
            m_s1 = s1_root / "deepseek-flash"
            tid_pos = "orgA__repoA__pr1"
            tid_neg = "orgA__repoA__pr2"

            t_pos = m_s1 / "train157__A_stage1/tasks" / tid_pos
            _build_structural_test_repo(t_pos / "workspace")
            (t_pos / "experiment-inputs").mkdir(parents=True, exist_ok=True)
            (t_pos / "experiment-inputs/task.md").write_text(
                "# PR\n\nChange default of `run_transform(mode='auto')` and FutureWarning.\n",
                encoding="utf-8",
            )
            (m_s1 / "train157__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": tid_pos, "task_dir": str(t_pos), "base_sha": "abc"}]}),
                encoding="utf-8",
            )

            t_neg = m_s1 / "train_neg40__A_stage1/tasks" / tid_neg
            _build_structural_test_repo(t_neg / "workspace")
            (t_neg / "experiment-inputs").mkdir(parents=True, exist_ok=True)
            (t_neg / "experiment-inputs/task.md").write_text("# PR\n\nDocs fix.\n", encoding="utf-8")
            (m_s1 / "train_neg40__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": tid_neg, "task_dir": str(t_neg), "base_sha": "def"}]}),
                encoding="utf-8",
            )

            seals = [
                {
                    "task_id": tid_pos,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    # P0 has 1 TP (test_membership_check) + 1 FP (test_shared_helper_only); FN is test_multi_callsite_warnings
                    "canonical_p0": [
                        "tests/test_engine.py::test_membership_check",
                        "tests/test_engine.py::test_shared_helper_only",
                    ],
                },
                {
                    "task_id": tid_neg,
                    "dataset": "train_neg40",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": [],
                },
            ]
            (m_s1 / "native-train-seals.jsonl").write_text(
                "\n".join(json.dumps(s) for s in seals) + "\n", encoding="utf-8"
            )

            feat_dir = tmp_p / "features"
            export_public_d_features(
                stage1_root=s1_root,
                models=["deepseek-flash"],
                output_dir=feat_dir,
            )

            labels_f = tmp_p / "labels.json"
            labels_f.write_text(
                json.dumps({
                    tid_pos: {
                        "gold_testcases": [
                            "tests/test_engine.py::test_membership_check",
                            "tests/test_engine.py::test_multi_callsite_warnings",
                        ]
                    }
                }),
                encoding="utf-8",
            )

            audit_dir = tmp_p / "audit"
            summary = run_feature_audit(
                public_features_jsonl=feat_dir / "public-features.jsonl",
                stage1_root=s1_root,
                models=["deepseek-flash"],
                train_labels_path=labels_f,
                output_dir=audit_dir,
            )
            self.assertEqual(summary["live_model_calls_made"], 0)
            self.assertEqual(summary["models"]["deepseek-flash"]["unselected_comparable_prs"], 1)
            self.assertEqual(summary["models"]["deepseek-flash"]["selected_comparable_prs"], 1)

            for fn in ("feature-audit.csv", "confusion-pairs.csv", "gate1-summary.json", "gate1-report.md"):
                self.assertTrue((audit_dir / fn).is_file(), msg=f"Missing {fn}")

            with (audit_dir / "feature-audit.csv").open("r", encoding="utf-8") as fh:
                rows = {r["feature"]: r for r in csv.DictReader(fh)}
            # `b_warning_capture_any` fires ONLY on FN (`test_multi_callsite_warnings`) -> u_fn_only == 1.0
            self.assertEqual(float(rows["b_warning_capture_any"]["u_fn_only"]), 1.0)
            # `a_shared_check_only` fires ONLY on FP (`test_shared_helper_only`) vs TP (`test_membership_check`) -> s_fp_only == 1.0
            self.assertEqual(float(rows["a_shared_check_only"]["s_fp_only"]), 1.0)


if __name__ == "__main__":
    unittest.main()
