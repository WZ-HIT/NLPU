"""Unit tests for v5.3.2 Phase 3.6 offline G0/G1/G2 re-evaluator."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.multirepo_runner import sha256_file
from experiment.openspec_routed.v532_phase36_offline_reeval import run_phase36_offline_reeval
from experiment.openspec_routed.v532_selective_contract import parse_and_apply_v532_structured_delta


def _write(p: Path, txt: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(txt, encoding="utf-8")


class TestV532Phase36OfflineReeval(unittest.TestCase):
    def _build_fixture(self, root: Path, *, tamper_g0: bool = False) -> dict[str, Path]:
        s1 = root / "s1"
        ws1 = s1 / "train157__A_stage1/tasks/repo__t1/workspace"
        _write(
            ws1 / "tests/test_a.py",
            "def test_gold():\n    assert 1 == 1\n"
            "def test_bad_span():\n    assert 2 == 2\n",
        )
        ws2 = s1 / "train_neg40__A_stage1/tasks/repo__n1/workspace"
        _write(ws2 / "tests/test_n.py", "def test_neg_fp():\n    assert 3 == 3\n")

        exec_dir = root / "execution"
        runs_dir = exec_dir / "runs"

        raw_d_t1 = json.dumps({
            "add": [
                {
                    "test_id": "tests/test_a.py::test_gold",
                    "clause_id": "C1",
                    "reason_type": "direct_behavior_or_contract_conflict",
                    "source_ref": "tests/test_a.py:L1-L2",
                    "verification_status": "MANUAL_SPEC_ANALYSIS",
                    "edit_location": "baseline_artifact",
                    "evidence": "Must update expected baseline artifact output.",
                },
                {
                    "test_id": "tests/test_a.py::test_bad_span",
                    "clause_id": "C1",
                    "reason_type": "direct_behavior_or_contract_conflict",
                    "source_ref": "tests/test_a.py:L1-L2,L3-L4",
                    "verification_status": "MANUAL_SPEC_ANALYSIS",
                    "edit_location": "multi_span_tag",
                    "evidence": "Multi-range source_ref stays blocked in G1.",
                },
            ],
            "remove": [],
        })
        raw_b_n1 = json.dumps({
            "add": [{
                "test_id": "tests/test_n.py::test_neg_fp",
                "clause_id": "C1",
                "reason_type": "direct_behavior_or_contract_conflict",
                "source_ref": "tests/test_n.py:L1-L2",
                "verification_status": "MANUAL_SPEC_ANALYSIS",
                "edit_location": "test_case",
                "evidence": "Negative task FP released once enum check is removed.",
            }],
            "remove": [],
        })
        raw_empty = '{"add": [], "remove": []}'

        def _arm_rec(ws: Path, p0: list[str], raw: str) -> dict:
            res = parse_and_apply_v532_structured_delta(
                repo_root=ws, canonical_p0=p0, raw_text=raw, gate_policy="G0"
            )
            return {
                "status": "OK",
                "has_failure": False,
                "execution_failed": False,
                "parse_failed": False,
                "fallback_to_p0": False,
                "final_pred": res["p1"],
                "p1_unfiltered_ids": res["p1_unfiltered_ids"],
                "valid_add": res["valid_add"],
                "valid_remove": res["valid_remove"],
                "quarantined_add": res["quarantined_add"],
                "quarantined_remove": res["quarantined_remove"],
                "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20},
                "telemetry": {},
            }

        row_t1_arms = {}
        row_n1_arms = {}
        for arm in ("A", "B", "C", "D"):
            r1 = raw_d_t1 if arm == "D" else raw_empty
            r2 = raw_b_n1 if arm == "B" else raw_empty
            _write(runs_dir / "repo__t1" / arm / "output/final-response.txt", r1)
            _write(runs_dir / "repo__n1" / arm / "output/final-response.txt", r2)
            row_t1_arms[arm] = _arm_rec(ws1, [], r1)
            row_n1_arms[arm] = _arm_rec(ws2, [], r2)

        if tamper_g0:
            row_t1_arms["D"]["final_pred"] = ["tests/test_a.py::test_gold"]

        ctrl_base = {
            "status": "OK",
            "has_failure": False,
            "execution_failed": False,
            "parse_failed": False,
            "fallback_to_p0": False,
            "final_pred": [],
            "p1_unfiltered_ids": [],
            "usage": {"input_tokens": 100, "cached_input_tokens": 0, "output_tokens": 20},
            "telemetry": {},
        }
        row_t1_arms["F1_plus_v21_ctrl"] = dict(ctrl_base)
        row_n1_arms["F1_plus_v21_ctrl"] = dict(ctrl_base)

        sealed_jsonl = exec_dir / "stage2-runs.jsonl"
        _write(
            sealed_jsonl,
            json.dumps({"task_id": "repo__t1", "canonical_p0": [], "arms": row_t1_arms}) + "\n"
            + json.dumps({"task_id": "repo__n1", "canonical_p0": [], "arms": row_n1_arms}) + "\n",
        )
        labels = root / "labels.json"
        _write(
            labels,
            json.dumps({
                "tasks": {
                    "repo__t1": {"gold_testcases": ["tests/test_a.py::test_gold"]},
                    "repo__n1": {"gold_testcases": []},
                }
            }),
        )
        return {
            "sealed_jsonl": sealed_jsonl,
            "s1": s1,
            "labels": labels,
            "host_eval_dir": root / "host-eval",
        }

    def test_reeval_preserves_sealed_ledger_and_tracks_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx = self._build_fixture(Path(td))
            sha_orig = sha256_file(fx["sealed_jsonl"])
            rep = run_phase36_offline_reeval(
                sealed_runs_jsonl=fx["sealed_jsonl"],
                stage1_root=fx["s1"],
                host_labels_path=fx["labels"],
                historical_phase3_jsonl=None,
                host_eval_dir=fx["host_eval_dir"],
                expected_sealed_sha256=sha_orig,
                n_iter=100,
            )
            self.assertTrue(rep["sealed_unchanged"])
            self.assertEqual(sha256_file(fx["sealed_jsonl"]), sha_orig)
            self.assertEqual(rep["g0_parity_checked_runs"], 8)
            self.assertEqual(rep["g0_parity_mismatch_count"], 0)
            self.assertEqual(rep["quarantine_summary"]["q1_gold_tp_recovery"]["recovered_in_g1_count"], 1)
            self.assertEqual(rep["quarantine_summary"]["q2_fp_release"]["released_in_g1_count"], 1)
            self.assertEqual(rep["quarantine_summary"]["q2_fp_release"]["still_blocked_in_g1_count"], 1)
            self.assertEqual(
                rep["quarantine_summary"]["q2_fp_release"]["still_blocked_in_g1_reasons"],
                {"invalid_source_ref_format": 1},
            )
            self.assertEqual(rep["arm_comparison"]["G0"]["D"]["macro_f1"], 0.0)
            self.assertEqual(rep["arm_comparison"]["G1"]["D"]["macro_f1"], 1.0)
            self.assertEqual(rep["arm_comparison"]["G2"]["D"]["macro_f1"], 0.666667)

    def test_g0_parity_mismatch_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fx = self._build_fixture(Path(td), tamper_g0=True)
            with self.assertRaisesRegex(RuntimeError, "G0 exact parity FAILED"):
                run_phase36_offline_reeval(
                    sealed_runs_jsonl=fx["sealed_jsonl"],
                    stage1_root=fx["s1"],
                    host_labels_path=fx["labels"],
                    historical_phase3_jsonl=None,
                    host_eval_dir=fx["host_eval_dir"],
                    expected_sealed_sha256=None,
                    n_iter=50,
                )


if __name__ == "__main__":
    unittest.main()
