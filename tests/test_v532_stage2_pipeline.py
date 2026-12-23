"""Offline pipeline tests for v5.3.2 Stage-2 runner, per-arm ledger isolation, and scorer."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v532_stage2_runner import (
    execute_v532_stage2,
    preflight_v532_stage2,
    prepare_v532_stage2_materials,
)
from experiment.openspec_routed.v532_stage2_scoring import score_v532_stage2_runs


def _write(p: Path, txt: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(txt, encoding="utf-8")


class TestV532Stage2Pipeline(unittest.TestCase):
    def _build_fixture(self, root: Path) -> tuple[Path, Path, Path]:
        s1 = root / "s1"
        t1 = s1 / "train157__A_stage1/tasks/repo__pkg__pr1"
        _write(t1 / "workspace/tests/test_m.py", "def test_a():\n    assert 1 == 1\ndef test_b():\n    assert 2 == 2\n")
        _write(t1 / "experiment-inputs/task.md", "## Title\nFix\n\n## Body\nUpdate test_b.\n")
        t2 = s1 / "train_neg40__A_stage1/tasks/repo__pkg__pr2"
        _write(t2 / "workspace/tests/test_n.py", "def test_n():\n    assert True\n")
        _write(t2 / "experiment-inputs/task.md", "## Title\nDocs\n\n## Body\nUpdate docstring.\n")
        _write(
            s1 / "native-train-seals.jsonl",
            json.dumps({
                "task_id": "repo__pkg__pr1",
                "dataset": "train_pos157",
                "sealed": True,
                "canonical_p0": ["tests/test_m.py::test_a"],
            }) + "\n" + json.dumps({
                "task_id": "repo__pkg__pr2",
                "dataset": "train_neg40",
                "sealed": True,
                "canonical_p0": [],
            }) + "\n",
        )
        tids_p = root / "tids.json"
        _write(tids_p, json.dumps(["repo__pkg__pr1", "repo__pkg__pr2"]))
        labels_p = root / "labels.json"
        _write(
            labels_p,
            json.dumps({
                "tasks": {
                    "repo__pkg__pr1": {"gold_testcases": ["tests/test_m.py::test_a", "tests/test_m.py::test_b"]},
                    "repo__pkg__pr2": {"gold_testcases": []},
                }
            }),
        )
        return s1, tids_p, labels_p

    def test_prepare_preflight_execute_and_score_with_separate_ledgers(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1, tids_p, labels_p = self._build_fixture(root)
            mat_dir = root / "materials"
            plan_doc = prepare_v532_stage2_materials(
                stage1_model_root=s1,
                output_dir=mat_dir,
                task_ids=["repo__pkg__pr1", "repo__pkg__pr2"],
                model_profile="deepseek-flash",
                code_commit="deadbeef",
            )
            self.assertEqual(plan_doc["task_count"], 2)
            for it in plan_doc["items"]:
                self.assertEqual(it["prompt_sha256_by_arm"]["A"], it["prompt_sha256_by_arm"]["C"])
                self.assertEqual(it["prompt_sha256_by_arm"]["B"], it["prompt_sha256_by_arm"]["D"])
                self.assertNotEqual(it["physical_key_by_arm"]["A"], it["physical_key_by_arm"]["C"])
                self.assertNotEqual(it["physical_key_by_arm"]["B"], it["physical_key_by_arm"]["D"])

            out_dir = root / "run_out"
            pre = preflight_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                model_profile="deepseek-flash",
                max_runs=8,
                max_parallel=2,
                slot_base=30,
                output_dir=out_dir,
            )
            self.assertEqual(pre["status"], "PREFLIGHT_PASS")
            self.assertEqual(pre["new_unique_physical_runs"], 8)
            self.assertEqual(pre["live_model_calls_made"], 0)

            def fake_exec(job: dict) -> dict:
                if job["arm"] == "D" and job["task_id"] == "repo__pkg__pr1":
                    return {
                        "raw_response": json.dumps({
                            "add": [{
                                "test_id": "tests/test_m.py::test_b",
                                "clause_id": "C1",
                                "reason_type": "direct_behavior_or_contract_conflict",
                                "source_ref": "tests/test_m.py:L3-L4",
                                "verification_status": "PROVEN_CONFLICT",
                                "edit_location": "local_assertion",
                                "independence_from_p0": {
                                    "distinct_behavior_scenario": "Covers independent second assertion path.",
                                    "why_p0_cannot_cover": "test_a asserts only the first invariant.",
                                    "concrete_edit_required": "Update assertion on line 4.",
                                },
                                "evidence": "Directly asserts old output 2.",
                            }],
                            "remove": [],
                            "notes": "Added test_b.",
                        }),
                        "failure_reason": None,
                        "elapsed_seconds": 1.2,
                        "usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100},
                    }
                # Return empty delta with missing usage on arm A pr2 to verify `None` preservation
                return {
                    "raw_response": '{"add": [], "remove": [], "notes": "unchanged"}',
                    "failure_reason": None,
                    "elapsed_seconds": 0.5,
                    "usage": None if (job["arm"] == "A" and job["task_id"] == "repo__pkg__pr2") else {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50},
                }

            comp = execute_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                output_dir=out_dir,
                model_profile="deepseek-flash",
                max_runs=8,
                max_parallel=2,
                slot_base=30,
                authorize_live=True,
                executor_fn=fake_exec,
            )
            self.assertEqual(comp["dispatched_physical_runs"], 8)
            for a in ("A", "B", "C", "D"):
                self.assertEqual(len(list((out_dir / "physical-ledger" / f"arm_{a}").glob("phys_*.json"))), 2)

            # Scoring checks Macro, re-aggregated Micro, and missing usage count == 1 (never 0-filled!)
            score = score_v532_stage2_runs(
                runs_jsonl=Path(comp["runs_jsonl"]),
                host_labels_path=labels_p,
                n_iter=200,
            )
            self.assertEqual(score["total_missing_usage_count"], 1)
            self.assertAlmostEqual(score["arms"]["D"]["macro_f1"], 1.0, places=5)
            self.assertAlmostEqual(score["arms"]["D"]["micro_f1"], 1.0, places=5)
            self.assertEqual(score["arms"]["D"]["add_tp"], 1)
            self.assertIn("RQ3_interaction_DC_minus_BA", score["contrasts"])

            # Re-running preflight now reuses all 8 from per-arm ledgers
            pre2 = preflight_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                model_profile="deepseek-flash",
                max_runs=0,
                max_parallel=2,
                slot_base=30,
                output_dir=out_dir,
            )
            self.assertEqual(pre2["reused_from_per_arm_ledger"], 8)
            self.assertEqual(pre2["new_unique_physical_runs"], 0)

            # Tampering fingerprint in arm_A ledger MUST fail closed
            a_file = next((out_dir / "physical-ledger/arm_A").glob("phys_*.json"))
            tampered = json.loads(a_file.read_text(encoding="utf-8"))
            tampered["fingerprint"]["parser_profile"] = "v2.2"
            a_file.write_text(json.dumps(tampered), encoding="utf-8")
            with self.assertRaises(RuntimeError):
                preflight_v532_stage2(
                    plan_path=mat_dir / "stage2-plan.json",
                    task_ids_path=tids_p,
                    model_profile="deepseek-flash",
                    max_runs=0,
                    max_parallel=2,
                    slot_base=30,
                    output_dir=out_dir,
                )


if __name__ == "__main__":
    unittest.main()
