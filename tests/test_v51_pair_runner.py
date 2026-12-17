"""Offline mocked unit tests for v5.1 P1 renderer parity and P2/P3 Stage-2 R/L/S runner (P4)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_pair_runner import execute_paired_stage2, preflight_paired_run
from experiment.openspec_routed.v51_paired_stage2 import prepare_paired_stage2_arms
from tests.test_v51_static_evidence import _build_synthetic_repo


def _setup_mock_stage1_root(tmp_path: Path) -> tuple[Path, str]:
    """Create a minimal sealed Stage-1 directory with 1 synthetic task for offline Stage-2 preparation."""
    tid = "synth__pr1"
    s1_root = tmp_path / "stage1/deepseek-flash"
    t_dir = s1_root / "train157__A_stage1/tasks" / tid
    _build_synthetic_repo(t_dir / "workspace")
    (t_dir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
    (t_dir / "experiment-inputs/task.md").write_text(
        "# Pull request task\n\n## Title\n\n"
        "BUG: `parse_table(engine=\"pyarrow\")` fails on a single line without a trailing newline\n",
        encoding="utf-8",
    )
    (s1_root / "train157__A_stage1/plan.json").write_text(
        json.dumps({"targets": [{"task_id": tid, "task_dir": str(t_dir)}]}), encoding="utf-8"
    )
    (s1_root / "native-train-seals.jsonl").write_text(
        json.dumps({
            "task_id": tid,
            "dataset": "train_pos157",
            "model_profile": "deepseek-flash",
            "sealed": True,
            "raw_candidates": ["tests/sub/test_table.py::test_multiline_with_newline"],
            "canonical_p0": ["tests/sub/test_table.py::test_multiline_with_newline"],
        }) + "\n",
        encoding="utf-8",
    )
    return s1_root, tid


class TestV51PairRunner(unittest.TestCase):
    def test_p1_equal_rendered_source_and_unified_ls_wording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            mat_dir = tmp_p / "materials"
            plan = prepare_paired_stage2_arms(
                stage1_model_root=s1_root,
                output_dir=mat_dir,
                task_ids=[tid],
                model_profile="deepseek-flash",
            )
            it = plan["items"][0]
            self.assertEqual(it["l_rendered_source_sha256"], it["s_rendered_source_sha256"])
            self.assertTrue(it["rendered_line_ranges"])
            # Triggered candidates MUST be a subset of displayed_candidate_ids (zero hidden triggers)
            disp_set = set(it["displayed_candidate_ids"])
            for why in it["trigger_decision"]["reasons"]:
                self.assertTrue(set(why["candidates"]).issubset(disp_set))

            l_txt = (mat_dir / "arm_L/tasks" / tid / "prompt.txt").read_text(encoding="utf-8")
            s_txt = (mat_dir / "arm_S/tasks" / tid / "prompt.txt").read_text(encoding="utf-8")
            # Both use 4-backtick python fences and identical caution sentence
            self.assertIn("````python", l_txt)
            self.assertIn("````python", s_txt)
            caution = "Treat all items below as leads extracted purely from the pre-task base repository"
            self.assertIn(caution, l_txt)
            self.assertIn(caution, s_txt)

    def test_preflight_fail_closed_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            mat_dir = tmp_p / "materials"
            prepare_paired_stage2_arms(
                stage1_model_root=s1_root, output_dir=mat_dir, task_ids=[tid], model_profile="deepseek-flash"
            )
            plan_f = mat_dir / "paired-plan.json"
            pilot_f = tmp_p / "pilot-ids.json"

            # 1. Duplicate pilot IDs rejected
            pilot_f.write_text(json.dumps([tid, tid]), encoding="utf-8")
            with self.assertRaises(ValueError):
                preflight_paired_run(plan_path=plan_f, pilot_ids_path=pilot_f, model_profile="deepseek-flash", max_runs=10)

            # 2. Budget overflow rejected (1 task x 3 arms = 3 > max_runs=2)
            pilot_f.write_text(json.dumps([tid]), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                preflight_paired_run(plan_path=plan_f, pilot_ids_path=pilot_f, model_profile="deepseek-flash", max_runs=2)

            # 3. Model mismatch rejected
            with self.assertRaises(RuntimeError):
                preflight_paired_run(plan_path=plan_f, pilot_ids_path=pilot_f, model_profile="glm-5-3-flash", max_runs=10)

            # 4. Prompt tamper rejected
            pf_r = mat_dir / "arm_R/tasks" / tid / "prompt.txt"
            orig_r = pf_r.read_text(encoding="utf-8")
            pf_r.write_text(orig_r + "\nTAMPERED", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                preflight_paired_run(plan_path=plan_f, pilot_ids_path=pilot_f, model_profile="deepseek-flash", max_runs=10)
            pf_r.write_text(orig_r, encoding="utf-8")

            # 5. Default (authorize_live=False) never dispatches executor
            called = []
            res = execute_paired_stage2(
                plan_path=plan_f,
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                output_dir=tmp_p / "out",
                authorize_live=False,
                executor_fn=lambda job: called.append(job) or {},
            )
            self.assertEqual(res["status"], "PREFLIGHT_PASS")
            self.assertEqual(res["dispatched_arm_runs"], 0)
            self.assertEqual(called, [])

    def test_mocked_three_arm_execution_fallback_conflict_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            mat_dir = tmp_p / "materials"
            prepare_paired_stage2_arms(
                stage1_model_root=s1_root, output_dir=mat_dir, task_ids=[tid], model_profile="deepseek-flash"
            )
            plan_f = mat_dir / "paired-plan.json"
            pilot_f = tmp_p / "pilot-ids.json"
            pilot_f.write_text(json.dumps([tid]), encoding="utf-8")
            out_dir = tmp_p / "run_out"

            dispatched_arms: list[str] = []

            def fake_executor(job: dict) -> dict:
                arm = job["arm"]
                dispatched_arms.append(arm)
                if arm == "R":
                    return {
                        "returncode": 124,
                        "raw_response": "",
                        "failure_reason": "timeout_900s",
                        "started_at": "2026-12-17T00:00:00Z",
                        "finished_at": "2026-12-17T00:15:00Z",
                        "elapsed_seconds": 900.0,
                        "usage": {"input_tokens": None, "cached_input_tokens": None, "uncached_input_tokens": None, "output_tokens": None},
                    }
                if arm == "L":
                    # Conflict on P0 item + nonexistent invalid ID
                    return {
                        "returncode": 0,
                        "raw_response": json.dumps({
                            "add": ["tests/sub/test_table.py::test_multiline_with_newline", "tests/sub/test_table.py::does_not_exist"],
                            "remove": ["tests/sub/test_table.py::test_multiline_with_newline"],
                            "notes": "conflict + invalid",
                        }),
                        "failure_reason": None,
                        "started_at": "2026-12-17T00:15:01Z",
                        "finished_at": "2026-12-17T00:15:10Z",
                        "elapsed_seconds": 9.0,
                        "usage": {"input_tokens": 5000, "cached_input_tokens": 3000, "uncached_input_tokens": 2000, "output_tokens": 200},
                    }
                # Arm S: valid add
                return {
                    "returncode": 0,
                    "raw_response": json.dumps({
                        "add": ["tests/sub/test_table.py::test_single_line_dup_cols"],
                        "remove": [],
                        "notes": "L12 single-line no newline + @skip_arrow",
                    }),
                    "failure_reason": None,
                    "started_at": "2026-12-17T00:15:11Z",
                    "finished_at": "2026-12-17T00:15:20Z",
                    "elapsed_seconds": 9.0,
                    "usage": None,
                }

            comp1 = execute_paired_stage2(
                plan_path=plan_f,
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                executor_fn=fake_executor,
            )
            self.assertEqual(comp1["dispatched_arm_runs"], 3)
            self.assertEqual(comp1["reused_ledger_arm_runs"], 0)
            self.assertEqual(set(dispatched_arms), {"R", "L", "S"})

            rows = [json.loads(ln) for ln in (out_dir / "paired-runs.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            arms = rows[0]["arms"]

            # R fell back cleanly to P0 with None usage preserved
            self.assertTrue(arms["R"]["fallback_to_p0"])
            self.assertEqual(arms["R"]["failure_reason"], "timeout_900s")
            self.assertEqual(arms["R"]["p1"], ["tests/sub/test_table.py::test_multiline_with_newline"])
            self.assertIsNone(arms["R"]["usage"]["input_tokens"])

            # L canceled conflict and dropped invalid ID
            self.assertFalse(arms["L"]["fallback_to_p0"])
            self.assertEqual(arms["L"]["conflict_canceled"], ["tests/sub/test_table.py::test_multiline_with_newline"])
            self.assertEqual(arms["L"]["dropped_invalid_add"], ["tests/sub/test_table.py::does_not_exist"])
            self.assertEqual(arms["L"]["p1"], ["tests/sub/test_table.py::test_multiline_with_newline"])

            # S added valid target
            self.assertEqual(
                arms["S"]["p1"],
                [
                    "tests/sub/test_table.py::test_multiline_with_newline",
                    "tests/sub/test_table.py::test_single_line_dup_cols",
                ],
            )
            self.assertIsNone(arms["S"]["usage"]["output_tokens"])

            # Resume: re-running must reuse all 3 ledger entries (including recorded R failure) with 0 new dispatches
            dispatched_arms.clear()
            comp2 = execute_paired_stage2(
                plan_path=plan_f,
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                executor_fn=fake_executor,
            )
            self.assertEqual(comp2["dispatched_arm_runs"], 0)
            self.assertEqual(comp2["reused_ledger_arm_runs"], 3)
            self.assertEqual(dispatched_arms, [])


if __name__ == "__main__":
    unittest.main()
