"""Offline unit tests for v5.3 2x2 factorial prompts, physical dedup runner, unsealed-P0 independence, and scoring."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v53_factorial_prompts import (
    FACTORIAL_ARMS,
    audit_four_arm_prompt_symmetry,
    prepare_phase45_timing_ablation_materials,
    prepare_v53_factorial_materials,
    render_v53_arm_prompt,
)
from experiment.openspec_routed.v53_factorial_runner import execute_v53_factorial_arms
from experiment.openspec_routed.v53_factorial_scoring import (
    evaluate_v53_factorial_suite,
    holm_bonferroni_adjust,
    micro_paired_bootstrap,
)


class TestV53FactorialPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="test-v53-pipe-")
        self.root = Path(self._tmp.name)
        self.s1_root = self.root / "stage1/deepseek-flash"
        (self.s1_root / "train157__A_stage1").mkdir(parents=True)
        (self.s1_root / "train_neg40__A_stage1").mkdir(parents=True)

        self.tasks_info = [
            ("org__repo__pr1", "train_pos157", True, ["tests/test_m.py::test_fp"]),
            ("org__repo__pr2_unsealed", "train_pos157", False, []),
            ("org__repo__pr3_neg", "train_neg40", True, []),
        ]
        pos_targets = []
        neg_targets = []
        seals_lines = []
        t10b_lines = []

        for tid, dset, sealed_flag, p0 in self.tasks_info:
            tdir = self.s1_root / ("train157__A_stage1" if dset == "train_pos157" else "train_neg40__A_stage1") / "tasks" / tid
            (tdir / "workspace/tests").mkdir(parents=True)
            (tdir / "experiment-inputs").mkdir(parents=True)
            (tdir / "workspace/tests/test_m.py").write_text(
                "def test_tp1():\n    assert 1 == 1\n\ndef test_tp2():\n    assert 2 == 2\n\ndef test_fp():\n    assert 3 == 3\n",
                encoding="utf-8",
            )
            tmd = tdir / "experiment-inputs/task.md"
            tmd.write_text(f"## Title\nTask {tid}\n\n## Body\nUpdate behavior.\n", encoding="utf-8")
            import hashlib

            tsha = hashlib.sha256(tmd.read_bytes()).hexdigest()
            tgt_obj = {"task_id": tid, "base_sha": f"sha_{tid}", "task_dir": str(tdir), "task_md_sha256": tsha}
            if dset == "train_pos157":
                pos_targets.append(tgt_obj)
            else:
                neg_targets.append(tgt_obj)

            seals_lines.append(
                json.dumps({"task_id": tid, "dataset": dset, "model_profile": "deepseek-flash", "sealed": sealed_flag, "canonical_p0": p0})
            )
            if sealed_flag:
                t10b_lines.append(
                    json.dumps({
                        "task_id": tid,
                        "dataset": dset,
                        "canonical_p0": p0,
                        "arms": {"R": {"p1": p0, "fallback_to_p0": False}},
                    })
                )

        (self.s1_root / "train157__A_stage1/plan.json").write_text(json.dumps({"targets": pos_targets}), encoding="utf-8")
        (self.s1_root / "train_neg40__A_stage1/plan.json").write_text(json.dumps({"targets": neg_targets}), encoding="utf-8")
        (self.s1_root / "native-train-seals.jsonl").write_text("\n".join(seals_lines) + "\n", encoding="utf-8")

        self.t10b_jsonl = self.root / "t10b_paired_runs.jsonl"
        self.t10b_jsonl.write_text("\n".join(t10b_lines) + "\n", encoding="utf-8")

        self.labels_json = self.root / "labels.json"
        self.labels_json.write_text(
            json.dumps({
                "labels": {
                    "org__repo__pr1": {"gold_testcases": ["tests/test_m.py::test_tp1"]},
                    "org__repo__pr2_unsealed": {"gold_testcases": ["tests/test_m.py::test_tp1", "tests/test_m.py::test_tp2"]},
                }
            }),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_prompt_symmetry_auditor_catches_asymmetry_and_host_terms(self) -> None:
        prompts = {
            arm: render_v53_arm_prompt(arm=arm, task_markdown="## Title\nFix bug\n", canonical_p0=["tests/test_m.py::test_fp"])
            for arm in FACTORIAL_ARMS
        }
        ok_res = audit_four_arm_prompt_symmetry(prompts)
        self.assertTrue(ok_res["ok"], ok_res["errors"])

        # Inject unilateral guidance into F0_plus -> MUST fail symmetry check
        tampered = dict(prompts)
        tampered["F0_plus"] = tampered["F0_plus"] + "\nExtra search hint!"
        bad_res = audit_four_arm_prompt_symmetry(tampered)
        self.assertFalse(bad_res["ok"])
        self.assertIn("stage1_asymmetry:F0_and_F0_plus_differ_outside_Step2B", bad_res["errors"])

        # Inject forbidden host-label term -> MUST fail
        tampered2 = dict(prompts)
        tampered2["F1_plus"] = tampered2["F1_plus"].replace("verifiable direct conflict", "真实 TP")
        bad_res2 = audit_four_arm_prompt_symmetry(tampered2)
        self.assertFalse(bad_res2["ok"])

    def test_end_to_end_mock_execution_unsealed_p0_independence_dedup_and_scoring(self) -> None:
        all_ids = [t[0] for t in self.tasks_info]
        ids_path = self.root / "task-ids.json"
        ids_path.write_text(json.dumps(all_ids), encoding="utf-8")

        mat_370 = self.root / "mat_370k"
        mat_250 = self.root / "mat_250k"
        prepare_v53_factorial_materials(
            stage1_model_root=self.s1_root,
            output_dir=mat_370,
            task_ids=all_ids,
            model_profile="deepseek-flash",
            budget_regime="equal_370k",
        )
        prepare_v53_factorial_materials(
            stage1_model_root=self.s1_root,
            output_dir=mat_250,
            task_ids=all_ids,
            model_profile="deepseek-flash",
            budget_regime="deployed_250k",
        )

        # Mock executor writing `/scratch/validated_contract.json` telemetry and returning arm predictions
        call_counter = {"count": 0}

        def _mock_exec(job: dict) -> dict:
            call_counter["count"] += 1
            sc = Path(job["scratch_dir"])
            (sc / "validated_contract.json").write_text(
                json.dumps({
                    "ok": True,
                    "quality_metrics": {
                        "clause_total_count": 2,
                        "clause_formalized_p0_p1_count": 2,
                        "formalizability_rate": 1.0,
                        "unsupported_assumption_count": 0,
                        "unsupported_assumption_rate": 0.0,
                    },
                }),
                encoding="utf-8",
            )
            tid = job["task_id"]
            arm = job["arm"]
            if tid == "org__repo__pr3_neg":
                resp = '{"testcases": []}' if job["stage"] == "stage1" else '{"add": [], "remove": [], "notes": "ok"}'
            elif job["stage"] == "stage1":
                if arm == "F0_plus":
                    resp = '{"testcases": ["tests/test_m.py::test_tp1", "tests/test_m.py::test_tp2"]}' if "pr2" in tid else '{"testcases": ["tests/test_m.py::test_tp1"]}'
                else:
                    resp = '{"testcases": ["tests/test_m.py::test_tp1"]}'
            else:
                if arm == "F1_plus":
                    resp = '{"add": ["tests/test_m.py::test_tp1"], "remove": ["tests/test_m.py::test_fp"], "notes": "verified"}'
                else:
                    resp = '{"add": ["tests/test_m.py::test_tp1"], "remove": [], "notes": "spec"}'
            return {
                "raw_response": resp,
                "failure_reason": None,
                "started_at": "2026-12-22T09:00:00Z",
                "finished_at": "2026-12-22T09:00:01Z",
                "elapsed_seconds": 1.0,
                "usage": {"input_tokens": 1000, "cached_input_tokens": 800, "output_tokens": 200},
            }

        # 3 tasks x 4 arms = 12 logical arms, but `pr2_unsealed` skips F1 & F1_plus (2 skipped) -> 10 physical dispatches!
        out_370 = self.root / "out_370k"
        comp_370 = execute_v53_factorial_arms(
            plan_path=mat_370 / "factorial-plan.json",
            task_ids_path=ids_path,
            model_profile="deepseek-flash",
            output_dir=out_370,
            max_runs=10,
            authorize_live=True,
            executor_fn=_mock_exec,
        )
        self.assertEqual(comp_370["dispatched_physical_runs"], 10)
        self.assertEqual(call_counter["count"], 10)

        # Now run `deployed_250k` sharing `out_370k/physical-ledger` -> F1 & F1_plus deduplicate (0 new runs),
        # only F0@250k & F0_plus@250k on 3 tasks = 6 new physical dispatches!
        out_250 = self.root / "out_250k"
        comp_250 = execute_v53_factorial_arms(
            plan_path=mat_250 / "factorial-plan.json",
            task_ids_path=ids_path,
            model_profile="deepseek-flash",
            output_dir=out_250,
            max_runs=6,
            authorize_live=True,
            shared_physical_ledger_dir=out_370 / "physical-ledger",
            executor_fn=_mock_exec,
        )
        self.assertEqual(comp_250["dispatched_physical_runs"], 6)
        self.assertEqual(call_counter["count"], 16)

        # Also test Phase 4.5 two-stage timing ablation preparation & execution (`E`, `E_plus`)
        mat_p45 = self.root / "mat_p45"
        prepare_phase45_timing_ablation_materials(
            stage1_model_root=self.s1_root,
            f0_250k_runs_jsonl=out_250 / "factorial-runs.jsonl",
            output_dir=mat_p45,
            task_ids=all_ids,
            model_profile="deepseek-flash",
        )
        out_p45 = self.root / "out_p45"
        comp_p45 = execute_v53_factorial_arms(
            plan_path=mat_p45 / "phase45-timing-plan.json",
            task_ids_path=ids_path,
            model_profile="deepseek-flash",
            output_dir=out_p45,
            max_runs=6,
            authorize_live=True,
            executor_fn=_mock_exec,
        )
        # On pr1 and pr3_neg, F0@250k and F0_plus@250k yielded identical Stage-1 drafts,
        # so E and E_plus share identical physical_key (1+1+2 = 4 unique runs for 6 logical arms)!
        self.assertEqual(comp_p45["dispatched_physical_runs"], 4)

        # Evaluate full suite and verify `pr2_unsealed` scored > 0 on F0/F0_plus!
        eval_rep = evaluate_v53_factorial_suite(
            stage1_model_root=self.s1_root,
            t10b_paired_runs_jsonl=self.t10b_jsonl,
            pos_labels_json=self.labels_json,
            equal_370k_runs_jsonl=out_370 / "factorial-runs.jsonl",
            deployed_250k_runs_jsonl=out_250 / "factorial-runs.jsonl",
            phase45_timing_runs_jsonl=out_p45 / "factorial-runs.jsonl",
        )
        self.assertEqual(eval_rep["task_counts"]["positive_policy_denominator"], 2)
        self.assertEqual(eval_rep["task_counts"]["positive_common_executable_stage"], 1)
        # F0_plus_370k gets 1.0 on BOTH pr1 and pr2_unsealed (never zeroed by Native unsealed!)
        self.assertAlmostEqual(eval_rep["arm_summaries"]["F0_plus_370k"]["macro_f1"], 1.0)
        # F1_plus_370k gets 1.0 on pr1 and 0.0 on pr2_unsealed -> policy macro_f1 = 0.5
        self.assertAlmostEqual(eval_rep["arm_summaries"]["F1_plus_370k"]["macro_f1"], 0.5)
        self.assertIn("RQ1_equal_250k", eval_rep["contrasts"])
        self.assertIn("RQ5_interaction_370k", eval_rep["contrasts"])
        self.assertIn("Phase45_timing_interaction", eval_rep["contrasts"])

    def test_micro_paired_bootstrap_differs_from_macro_mean_and_holm_is_monotonic(self) -> None:
        # Task 1 has 10 gold methods; Task 2 has 1 gold method
        # Arm A hits 10/10 on Task 1 and 0/1 on Task 2 -> Macro F1 = 0.5, Global Micro F1 = 20 / (20 + 0 + 1) = 20/21
        # Arm B hits 0/10 on Task 1 and 1/1 on Task 2 -> Macro F1 = 0.5, Global Micro F1 = 2 / (2 + 0 + 10) = 2/12
        arm_a = [(10, 0, 0), (0, 0, 1)]
        arm_b = [(0, 0, 10), (1, 0, 0)]
        m_res = micro_paired_bootstrap(arm_a_counts=arm_a, arm_b_counts=arm_b, n_iter=200)
        expected_micro_delta = (20.0 / 21.0) - (2.0 / 12.0)
        self.assertAlmostEqual(m_res["observed_micro_delta"], expected_micro_delta, places=5)

        adj = holm_bonferroni_adjust({"c1": 0.005, "c2": 0.02, "c3": 0.015, "c4": 0.40})
        self.assertAlmostEqual(adj["c1"], 0.005 * 4)
        self.assertAlmostEqual(adj["c3"], 0.015 * 3)
        self.assertLessEqual(adj["c1"], adj["c3"])
        self.assertLessEqual(adj["c3"], adj["c2"])
        self.assertLessEqual(adj["c2"], adj["c4"])

    def test_physical_ledger_rejects_stale_v1_and_supports_wave_zero_api_assembly(self) -> None:
        mat_dir = self.root / "mat_wave"
        prepare_v53_factorial_materials(
            stage1_model_root=self.s1_root,
            output_dir=mat_dir,
            task_ids=["org__repo__pr1", "org__repo__pr3_neg"],
            model_profile="deepseek-flash",
            budget_regime="equal_370k",
        )
        w1_ids = self.root / "w1.json"
        w2_ids = self.root / "w2.json"
        all_ids = self.root / "all2.json"
        w1_ids.write_text(json.dumps(["org__repo__pr1"]), encoding="utf-8")
        w2_ids.write_text(json.dumps(["org__repo__pr3_neg"]), encoding="utf-8")
        all_ids.write_text(json.dumps(["org__repo__pr1", "org__repo__pr3_neg"]), encoding="utf-8")

        def _fake_exec(job: dict) -> dict:
            raw = json.dumps({"testcases": ["tests/test_a.py::test_x"]}) if job["stage"] == "stage1" else json.dumps({"add": [], "remove": []})
            return {"raw_response": raw, "failure_reason": None, "started_at": "2026-12-23T00:00:00Z", "finished_at": "2026-12-23T00:00:01Z", "elapsed_seconds": 1.0, "usage": None}

        out_dir = self.root / "exec_wave"
        # Wave 1: 1 task = 4 runs
        c1 = execute_v53_factorial_arms(
            plan_path=mat_dir / "factorial-plan.json",
            task_ids_path=w1_ids,
            model_profile="deepseek-flash",
            output_dir=out_dir,
            max_runs=4,
            max_parallel=2,
            authorize_live=True,
            executor_fn=_fake_exec,
        )
        self.assertEqual(c1["dispatched_physical_runs"], 4)

        # Wave 2 into SAME `output_dir` with `max_runs=4`: must NOT count Wave 1's 4 runs against Wave 2's cap!
        c2 = execute_v53_factorial_arms(
            plan_path=mat_dir / "factorial-plan.json",
            task_ids_path=w2_ids,
            model_profile="deepseek-flash",
            output_dir=out_dir,
            max_runs=4,
            max_parallel=2,
            authorize_live=True,
            executor_fn=_fake_exec,
        )
        self.assertEqual(c2["dispatched_physical_runs"], 4)

        # Final 0-API assembly over both tasks (`max_runs=0`): must reuse all 8 runs with 0 dispatches!
        c_all = execute_v53_factorial_arms(
            plan_path=mat_dir / "factorial-plan.json",
            task_ids_path=all_ids,
            model_profile="deepseek-flash",
            output_dir=out_dir,
            max_runs=0,
            max_parallel=2,
            authorize_live=True,
            executor_fn=_fake_exec,
        )
        self.assertEqual(c_all["dispatched_physical_runs"], 0)
        self.assertEqual(c_all["task_count"], 2)

        # Poison all shared ledger records to simulate pre-v2.1 (`Phase 2`) missing `ledger_reconciliation` -> MUST fail closed!
        stale_dir = self.root / "stale_v1_ledger"
        stale_dir.mkdir()
        for pf in sorted((out_dir / "physical-ledger").glob("phys_*.json")):
            stale_doc = json.loads(pf.read_text(encoding="utf-8"))
            stale_doc["result"]["telemetry"].pop("ledger_reconciliation", None)
            (stale_dir / pf.name).write_text(json.dumps(stale_doc), encoding="utf-8")

        with self.assertRaises(RuntimeError) as ctx:
            execute_v53_factorial_arms(
                plan_path=mat_dir / "factorial-plan.json",
                task_ids_path=w1_ids,
                model_profile="deepseek-flash",
                output_dir=self.root / "exec_fresh_vs_stale",
                max_runs=4,
                authorize_live=False,
                shared_physical_ledger_dir=stale_dir,
            )
        self.assertIn("pre-v2.1", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
