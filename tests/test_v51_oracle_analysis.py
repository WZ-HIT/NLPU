"""Unit tests for P6 host-only coverage & 5-Oracle analysis (`v51_oracle_analysis.py`)."""
from __future__ import annotations

from fractions import Fraction
import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_oracle_analysis import (
    ORACLE_OPS,
    compute_five_oracles,
    compute_five_oracles_count_formula,
    run_oracle_analysis,
)
from experiment.openspec_routed.v51_paired_stage2 import (
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    prepare_paired_stage2_arms,
)
from tests.test_v51_static_evidence import _build_synthetic_repo


class TestV51OracleAnalysis(unittest.TestCase):
    def test_blueprint_section_5_3_exact_hand_check_and_dual_path(self) -> None:
        def f1(p: set[str], g: set[str]) -> Fraction:
            return Fraction(2 * len(p & g), len(p) + len(g))

        p, g = set("ab"), set("acd")
        ordered = ["b", "c"]
        res = compute_five_oracles(p, g, ordered)
        cnt = compute_five_oracles_count_formula(p, g, ordered)

        self.assertEqual(f1(p, g), Fraction(2, 5))
        self.assertEqual(
            [f1(res[op], g) for op in ORACLE_OPS],
            [Fraction(2, 3), Fraction(1, 2), Fraction(4, 5), Fraction(2, 5), Fraction(4, 5)],
        )
        for op in ORACLE_OPS:
            tp_s, fp_s, fn_s = len(res[op] & g), len(res[op] - g), len(g - res[op])
            tp_c, fp_c, fn_c, f1_c = cnt[op]
            self.assertEqual((tp_s, fp_s, fn_s), (tp_c, fp_c, fn_c))
            self.assertLessEqual(abs(float(f1(res[op], g)) - f1_c), 1e-10)

        self.assertTrue(all(v == p for v in compute_five_oracles(p, g, []).values()))
        self.assertEqual(compute_five_oracles(set(), g, ["d", "c"])["First-hit"], {"d"})
        self.assertEqual(compute_five_oracles({"b"}, set(), ["b"])["Remove"], set())
        self.assertTrue(all(v == g for v in compute_five_oracles(g, g, ["a", "b", "c"]).values()))

    def test_end_to_end_synthetic_oracle_with_unsealed_zero_target_and_neg(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root = tmp_p / "stage1"
            m_s1 = s1_root / "deepseek-flash"

            # Create 3 Train-157 tasks (1 sealed pos, 1 unsealed pos, 1 zero-target) + 1 Neg-40 task
            t_pos = "org__repo__pr1"
            t_unsealed = "org__repo__pr2"
            t_zero = "org__repo__pr3"
            t_neg = "org__repo__pr4"

            pos_targets = []
            for tid in (t_pos, t_unsealed, t_zero):
                t_dir = m_s1 / "train157__A_stage1/tasks" / tid
                _build_synthetic_repo(t_dir / "workspace")
                (t_dir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
                (t_dir / "experiment-inputs/task.md").write_text(
                    "# PR\n\nBUG: `parse_table(engine=\"pyarrow\")` fails on single line without trailing newline\n",
                    encoding="utf-8",
                )
                pos_targets.append({"task_id": tid, "task_dir": str(t_dir), "base_sha": "abc"})
            (m_s1 / "train157__A_stage1").mkdir(parents=True, exist_ok=True)
            (m_s1 / "train157__A_stage1/plan.json").write_text(json.dumps({"targets": pos_targets}), encoding="utf-8")

            neg_dir = m_s1 / "train_neg40__A_stage1/tasks" / t_neg
            _build_synthetic_repo(neg_dir / "workspace")
            (neg_dir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
            (neg_dir / "experiment-inputs/task.md").write_text("# PR\n\nDocs typo fix.\n", encoding="utf-8")
            (m_s1 / "train_neg40__A_stage1").mkdir(parents=True, exist_ok=True)
            (m_s1 / "train_neg40__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": t_neg, "task_dir": str(neg_dir), "base_sha": "def"}]}),
                encoding="utf-8",
            )

            seals = [
                {
                    "task_id": t_pos,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": ["tests/sub/test_table.py::test_multiline_with_newline"],
                },
                {
                    "task_id": t_unsealed,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": False,
                    "canonical_p0": [],
                },
                {
                    "task_id": t_zero,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": [],
                },
                {
                    "task_id": t_neg,
                    "dataset": "train_neg40",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": [],
                },
            ]
            (m_s1 / "native-train-seals.jsonl").write_text(
                "\n".join(json.dumps(s) for s in seals) + "\n", encoding="utf-8"
            )

            # Prepare v2 materials only for the 3 sealed tasks
            batch_root = tmp_p / "batch"
            prepare_paired_stage2_arms(
                stage1_model_root=m_s1,
                output_dir=batch_root / "deepseek-flash/materials",
                task_ids=[t_pos, t_zero, t_neg],
                model_profile="deepseek-flash",
                evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
                diagnostics_dir=batch_root / "deepseek-flash/host/trace",
            )

            labels_f = tmp_p / "labels.json"
            labels_f.write_text(
                json.dumps({
                    t_pos: {"gold_testcases": ["tests/sub/test_table.py::test_single_line_dup_cols"]},
                    t_unsealed: {"gold_testcases": ["tests/sub/test_table.py::test_single_line_dup_cols"]},
                    t_zero: {"gold_testcases": []},
                }),
                encoding="utf-8",
            )

            out_dir = batch_root / "host/oracle"
            summary = run_oracle_analysis(
                batch_root=batch_root,
                stage1_root=s1_root,
                models=["deepseek-flash"],
                train_labels_path=labels_f,
                review_dir=None,
                output_dir=out_dir,
            )
            self.assertTrue(summary["all_checks_passed"])
            for fn in ("methods.csv", "coverage.csv", "oracle-by-task.csv", "oracle-summary.json", "checks.json", "decision.md"):
                self.assertTrue((out_dir / fn).is_file(), msg=f"Missing {fn}")

            denom = summary["models"]["deepseek-flash"]["denominators"]
            self.assertEqual(denom["positive_tasks"], 2)
            self.assertEqual(denom["sealed_positive_tasks"], 1)
            self.assertEqual(denom["unsealed_positive_tasks"], [t_unsealed])
            self.assertEqual(denom["unsealed_fn_count"], 1)
            self.assertEqual(denom["zero_target_train157_tasks"], [t_zero])
            self.assertEqual(denom["negative_40_tasks"], 1)

            # Missing Train-157 label key must raise KeyError (never default to empty)
            bad_labels_f = tmp_p / "bad_labels.json"
            bad_labels_f.write_text(json.dumps({t_pos: {"gold_testcases": []}}), encoding="utf-8")
            with self.assertRaises(KeyError):
                run_oracle_analysis(
                    batch_root=batch_root,
                    stage1_root=s1_root,
                    models=["deepseek-flash"],
                    train_labels_path=bad_labels_f,
                    review_dir=None,
                    output_dir=tmp_p / "out_bad",
                )


if __name__ == "__main__":
    unittest.main()
