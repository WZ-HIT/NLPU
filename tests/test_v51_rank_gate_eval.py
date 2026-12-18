"""Unit tests for v5.1.5 Gate 2 (P10) 7-repo nested LORO rank & gate evaluator."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_rank_gate_eval import run_gate2_rank_gate_eval
from tests.test_v51_ranker import _dummy_row


class TestV51RankGateEval(unittest.TestCase):
    def test_nested_loro_eval_end_to_end_multi_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root = tmp_p / "stage1"
            m_s1 = s1_root / "deepseek-flash"
            (m_s1 / "train157__A_stage1").mkdir(parents=True, exist_ok=True)
            (m_s1 / "train_neg40__A_stage1").mkdir(parents=True, exist_ok=True)

            repos = ["orgA__r1", "orgB__r2", "orgC__r3"]
            pos_targets = []
            neg_targets = []
            seals = []
            labels = {}
            feat_rows = []

            for r_idx, rp in enumerate(repos):
                tid_p = f"{rp}__pr{r_idx + 1}"
                tid_n = f"{rp}__pr{r_idx + 100}"
                pos_targets.append({"task_id": tid_p, "task_dir": str(tmp_p / tid_p)})
                neg_targets.append({"task_id": tid_n, "task_dir": str(tmp_p / tid_n)})

                seals.append({
                    "task_id": tid_p,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": ["t.py::tp_item"],
                })
                seals.append({
                    "task_id": tid_n,
                    "dataset": "train_neg40",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": [],
                })
                labels[tid_p] = {"gold_testcases": ["t.py::tp_item", "t.py::fn_param"]}

                # Positive task D rows: FN has parametrize table at deep_rank=7, distractors at ranks 1..6
                rows_p = [
                    {**_dummy_row(f"t.py::dist_{i}", deep_rank=i, in_p0=False, param_table=False), "model_profile": "deepseek-flash", "task_id": tid_p}
                    for i in range(1, 7)
                ]
                rows_p.append(
                    {**_dummy_row("t.py::fn_param", deep_rank=7, in_p0=False, param_table=True), "model_profile": "deepseek-flash", "task_id": tid_p}
                )
                rows_p.append(
                    {**_dummy_row("t.py::tp_item", deep_rank=8, in_p0=True, param_table=False), "model_profile": "deepseek-flash", "task_id": tid_p}
                )
                feat_rows.extend(rows_p)

                # Negative task D rows: weak lexical distractors
                rows_n = [
                    {**_dummy_row(f"t.py::neg_{i}", deep_rank=i, in_p0=False, param_table=False), "model_profile": "deepseek-flash", "task_id": tid_n, "a_target_call_match": "lexical_only"}
                    for i in range(1, 5)
                ]
                feat_rows.extend(rows_n)

            (m_s1 / "train157__A_stage1/plan.json").write_text(json.dumps({"targets": pos_targets}), encoding="utf-8")
            (m_s1 / "train_neg40__A_stage1/plan.json").write_text(json.dumps({"targets": neg_targets}), encoding="utf-8")
            (m_s1 / "native-train-seals.jsonl").write_text("\n".join(json.dumps(s) for s in seals) + "\n", encoding="utf-8")

            feat_f = tmp_p / "public-features.jsonl"
            feat_f.write_text("\n".join(json.dumps(r) for r in feat_rows) + "\n", encoding="utf-8")
            lbl_f = tmp_p / "labels.json"
            lbl_f.write_text(json.dumps(labels), encoding="utf-8")

            out_dir = tmp_p / "out"
            res = run_gate2_rank_gate_eval(
                public_features_jsonl=feat_f,
                stage1_root=s1_root,
                models=["deepseek-flash"],
                train_labels_path=lbl_f,
                output_dir=out_dir,
            )
            self.assertTrue(res["passed"])
            self.assertEqual(res["live_model_calls_made"], 0)
            for fn in ("folds.json", "rank-width.csv", "gate-frontier.csv", "per-task-oof.csv", "checks.json", "decision.md"):
                self.assertTrue((out_dir / fn).is_file(), msg=f"Missing {fn}")


if __name__ == "__main__":
    unittest.main()
