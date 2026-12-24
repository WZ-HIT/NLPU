"""Offline pipeline tests for v5.3.2 5-arm Stage-2 runner, failure fallback, ledger isolation, and scorer."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v53_factorial_prompts import render_v53_arm_prompt
from experiment.openspec_routed.v532_stage2_runner import (
    TIMEOUT_SECONDS_S2_V532,
    execute_v532_stage2,
    preflight_v532_stage2,
    prepare_v532_stage2_materials,
)
from experiment.openspec_routed.v532_stage2_scoring import score_v532_stage2_runs


def _write(p: Path, txt: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(txt, encoding="utf-8")


class TestV532Stage2Pipeline(unittest.TestCase):
    def _build_fixture(self, root: Path) -> tuple[Path, Path, Path, Path]:
        s1 = root / "s1"
        t1 = s1 / "train157__A_stage1/tasks/repo__pkg__pr1"
        _write(t1 / "workspace/tests/test_m.py", "def test_a():\n    assert 1 == 1\ndef test_b():\n    assert 2 == 2\n")
        _write(t1 / "experiment-inputs/task.md", "## Title\nFix\n\n## Body\nUpdate test_b.\n")
        t2 = s1 / "train_neg40__A_stage1/tasks/repo__pkg__pr2"
        _write(t2 / "workspace/tests/test_n.py", "def test_n():\n    assert True\n")
        _write(t2 / "experiment-inputs/task.md", "## Title\nDocs\n\n## Body\nUpdate docstring.\n")
        t3 = s1 / "train157__A_stage1/tasks/repo__pkg__pr3"
        _write(t3 / "workspace/tests/test_e.py", "def test_e():\n    assert 3 == 3\n")
        _write(t3 / "experiment-inputs/task.md", "## Title\nEmptyP0\n\n## Body\nUpdate test_e.\n")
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
            }) + "\n" + json.dumps({
                "task_id": "repo__pkg__pr3",
                "dataset": "train_pos157",
                "sealed": True,
                "canonical_p0": [],
            }) + "\n",
        )
        tids_p = root / "tids.json"
        _write(tids_p, json.dumps(["repo__pkg__pr1", "repo__pkg__pr2", "repo__pkg__pr3"]))
        labels_p = root / "labels.json"
        _write(
            labels_p,
            json.dumps({
                "tasks": {
                    "repo__pkg__pr1": {"gold_testcases": ["tests/test_m.py::test_a", "tests/test_m.py::test_b"]},
                    "repo__pkg__pr2": {"gold_testcases": []},
                    "repo__pkg__pr3": {"gold_testcases": ["tests/test_e.py::test_e"]},
                }
            }),
        )
        # Historical F1_plus prompts for byte-identity check
        hist_dir = root / "hist_f1p"
        for tid, p0 in (
            ("repo__pkg__pr1", ["tests/test_m.py::test_a"]),
            ("repo__pkg__pr2", []),
            ("repo__pkg__pr3", []),
        ):
            tdir = s1 / ("train_neg40__A_stage1/tasks" if tid == "repo__pkg__pr2" else "train157__A_stage1/tasks") / tid
            tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
            _write(
                hist_dir / tid / "prompt.txt",
                render_v53_arm_prompt(arm="F1_plus", task_markdown=tmd, canonical_p0=p0),
            )
        return s1, tids_p, labels_p, hist_dir

    def test_five_arm_ctrl_parity_unified_fallback_and_mechanism_scorer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1, tids_p, labels_p, hist_dir = self._build_fixture(root)
            mat_dir = root / "materials"

            # Verify historical prompt mismatch fails closed
            bad_hist = root / "bad_hist"
            _write(bad_hist / "repo__pkg__pr1/prompt.txt", "tampered prompt")
            with self.assertRaises(RuntimeError):
                prepare_v532_stage2_materials(
                    stage1_model_root=s1,
                    output_dir=root / "bad_mat",
                    task_ids=["repo__pkg__pr1"],
                    model_profile="deepseek-flash",
                    include_v21_ctrl=True,
                    historical_f1_plus_materials_dir=bad_hist,
                    code_commit="deadbeef",
                )

            plan_doc = prepare_v532_stage2_materials(
                stage1_model_root=s1,
                output_dir=mat_dir,
                task_ids=["repo__pkg__pr1", "repo__pkg__pr2", "repo__pkg__pr3"],
                model_profile="deepseek-flash",
                include_v21_ctrl=True,
                historical_f1_plus_materials_dir=hist_dir,
                code_commit="deadbeef",
            )
            self.assertEqual(plan_doc["task_count"], 3)
            self.assertEqual(plan_doc["arms"], ["A", "B", "C", "D", "F1_plus_v21_ctrl"])
            self.assertEqual(TIMEOUT_SECONDS_S2_V532, 900)
            for arm_cfg in plan_doc["arm_configs"].values():
                self.assertEqual(arm_cfg["timeout_seconds"], 900)
                self.assertEqual(arm_cfg["rollout_limit_tokens"], 120_000)

            for it in plan_doc["items"]:
                tid = it["task_id"]
                self.assertEqual(it["prompt_sha256_by_arm"]["A"], it["prompt_sha256_by_arm"]["C"])
                self.assertEqual(it["prompt_sha256_by_arm"]["B"], it["prompt_sha256_by_arm"]["D"])
                self.assertTrue(it["symmetry_audit"]["ctrl_matches_historical_f1_plus"])
                ctrl_txt = (mat_dir / "arm_F1_plus_v21_ctrl/tasks" / tid / "prompt.txt").read_text(encoding="utf-8")
                hist_txt = (hist_dir / tid / "prompt.txt").read_text(encoding="utf-8")
                self.assertEqual(ctrl_txt, hist_txt)
                self.assertNotEqual(it["physical_key_by_arm"]["A"], it["physical_key_by_arm"]["C"])
                self.assertNotEqual(it["physical_key_by_arm"]["B"], it["physical_key_by_arm"]["D"])

            out_dir = root / "run_out"
            pre = preflight_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                model_profile="deepseek-flash",
                max_runs=15,
                max_parallel=2,
                slot_base=30,
                output_dir=out_dir,
            )
            self.assertEqual(pre["status"], "PREFLIGHT_PASS")
            self.assertEqual(pre["new_unique_physical_runs"], 15)
            self.assertEqual(pre["live_model_calls_made"], 0)

            def fake_exec(job: dict) -> dict:
                tid = job["task_id"]
                arm = job["arm"]
                # Valid JSON accompanying timeout MUST fall back to P0 on BOTH D and CTRL!
                if tid == "repo__pkg__pr3" and arm == "D":
                    return {
                        "raw_response": json.dumps({
                            "add": [{
                                "test_id": "tests/test_e.py::test_e",
                                "clause_id": "C1",
                                "reason_type": "direct_behavior_or_contract_conflict",
                                "source_ref": "tests/test_e.py:L1-L2",
                                "verification_status": "PROVEN_CONFLICT",
                                "edit_location": "local_assertion",
                                "evidence": "Directly asserts old output 3.",
                            }],
                            "remove": [],
                            "notes": "Timed out after partial draft.",
                        }),
                        "failure_reason": "timeout_900s",
                        "elapsed_seconds": 900.0,
                        "usage": {"input_tokens": 1000, "cached_input_tokens": 0, "output_tokens": 100},
                    }
                if tid == "repo__pkg__pr3" and arm == "F1_plus_v21_ctrl":
                    return {
                        "raw_response": '{"add": ["tests/test_e.py::test_e"], "remove": [], "notes": "partial"}',
                        "failure_reason": "timeout_900s",
                        "elapsed_seconds": 900.0,
                        "usage": {"input_tokens": 900, "cached_input_tokens": 0, "output_tokens": 80},
                    }
                if tid == "repo__pkg__pr1" and arm == "D":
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
                # Negative task where B adds an ungrounded method that gets quarantined by missing independence/source_ref
                if tid == "repo__pkg__pr2" and arm == "B":
                    return {
                        "raw_response": json.dumps({
                            "add": [{
                                "test_id": "tests/test_n.py::test_n",
                                "clause_id": "C1",
                                "reason_type": "direct_behavior_or_contract_conflict",
                                "source_ref": "tests/test_n.py:L1-L999",
                                "verification_status": "MANUAL_SPEC_ANALYSIS",
                                "evidence": "Invalid line ref should be quarantined.",
                            }],
                            "remove": [],
                            "notes": "bad ref",
                        }),
                        "failure_reason": None,
                        "elapsed_seconds": 0.4,
                        "usage": {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50},
                    }
                return {
                    "raw_response": '{"add": [], "remove": [], "notes": "unchanged"}',
                    "failure_reason": None,
                    "elapsed_seconds": 0.5,
                    "usage": None if (arm == "A" and tid == "repo__pkg__pr2") else {"input_tokens": 500, "cached_input_tokens": 0, "output_tokens": 50},
                }

            comp = execute_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                output_dir=out_dir,
                model_profile="deepseek-flash",
                max_runs=15,
                max_parallel=2,
                slot_base=30,
                authorize_live=True,
                executor_fn=fake_exec,
            )
            self.assertEqual(comp["dispatched_physical_runs"], 15)
            for a in ("A", "B", "C", "D", "F1_plus_v21_ctrl"):
                self.assertEqual(len(list((out_dir / "physical-ledger" / f"arm_{a}").glob("phys_*.json"))), 3)

            # Verify unified fallback to P0 on timeout with valid JSON (both D and CTRL!)
            rows_by_tid = {
                json.loads(ln)["task_id"]: json.loads(ln)
                for ln in Path(comp["runs_jsonl"]).read_text(encoding="utf-8").splitlines()
                if ln.strip()
            }
            for fail_arm in ("D", "F1_plus_v21_ctrl"):
                rec = rows_by_tid["repo__pkg__pr3"]["arms"][fail_arm]
                self.assertEqual(rec["status"], "FAILED_FALLBACK")
                self.assertTrue(rec["has_failure"])
                self.assertTrue(rec["execution_failed"])
                self.assertTrue(rec["fallback_to_p0"])
                self.assertEqual(rec["final_pred"], [])
                self.assertEqual(rec["p1_unfiltered_ids"], [])
                self.assertTrue(rec["parsed_output_before_fallback"]["parse_ok"])
                self.assertEqual(rec["parsed_output_before_fallback"]["parsed_p1"], ["tests/test_e.py::test_e"])

            score = score_v532_stage2_runs(
                runs_jsonl=Path(comp["runs_jsonl"]),
                host_labels_path=labels_p,
                n_iter=200,
            )
            self.assertEqual(score["total_missing_usage_count"], 1)
            for rq in (
                "RQ1_model_C_minus_A",
                "RQ2_fv_D_minus_C",
                "RQ3_interaction_DC_minus_BA",
                "RQ4_rules_B_minus_CTRL",
                "RQ5_full_D_minus_CTRL",
            ):
                self.assertIn(rq, score["contrasts"])
            self.assertEqual(score["arms"]["D"]["add_tp"], 1)
            self.assertEqual(score["arms"]["D"]["pos_add_precision"], 1.0)
            self.assertEqual(score["arms"]["D"]["empty_p0_rescue_rate"], 0.0)
            self.assertEqual(score["gate_net_effect"]["B"]["blocked_fp_adds_neg"], 1)
            self.assertIn("D_vs_C_decision_impact", score["cross_arm_evidence_audit"])
            self.assertEqual(score["arms"]["D"]["failures"], 1)
            self.assertEqual(score["arms"]["F1_plus_v21_ctrl"]["failures"], 1)

            # Re-running preflight now reuses all 15 from per-arm ledgers
            pre2 = preflight_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids_p,
                model_profile="deepseek-flash",
                max_runs=0,
                max_parallel=2,
                slot_base=30,
                output_dir=out_dir,
            )
            self.assertEqual(pre2["reused_from_per_arm_ledger"], 15)
            self.assertEqual(pre2["new_unique_physical_runs"], 0)

            # Tampering fingerprint in arm_F1_plus_v21_ctrl ledger MUST fail closed
            c_file = next((out_dir / "physical-ledger/arm_F1_plus_v21_ctrl").glob("phys_*.json"))
            tampered = json.loads(c_file.read_text(encoding="utf-8"))
            tampered["fingerprint"]["parser_profile"] = "v2.2"
            c_file.write_text(json.dumps(tampered), encoding="utf-8")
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

    def test_zero_token_startup_circuit_breaker_aborts_batch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1, tids_p, _, hist_dir = self._build_fixture(root)
            mat_dir = root / "materials"
            prepare_v532_stage2_materials(
                stage1_model_root=s1,
                output_dir=mat_dir,
                task_ids=["repo__pkg__pr1", "repo__pkg__pr2", "repo__pkg__pr3"],
                model_profile="deepseek-flash",
                include_v21_ctrl=True,
                historical_f1_plus_materials_dir=hist_dir,
                code_commit="deadbeef",
            )
            calls = {"n": 0}

            def failing_exec(_job: dict) -> dict:
                calls["n"] += 1
                return {
                    "raw_response": "",
                    "failure_reason": "container_exit_1",
                    "elapsed_seconds": 0.1,
                    "usage": None,
                }

            with self.assertRaisesRegex(RuntimeError, "Systemic zero-token container startup fault"):
                execute_v532_stage2(
                    plan_path=mat_dir / "stage2-plan.json",
                    task_ids_path=tids_p,
                    output_dir=root / "exec_cb",
                    model_profile="deepseek-flash",
                    max_runs=15,
                    max_parallel=1,
                    slot_base=30,
                    authorize_live=True,
                    executor_fn=failing_exec,
                )
            # `max_parallel=1` -> cb_threshold=4, MUST abort before running all 15
            self.assertEqual(calls["n"], 4)

    def test_three_arm_selection_zero_gold_pos_separation_and_3rq_holm(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s1, _, _, hist_dir = self._build_fixture(root)
            # Add positive-partition zero-target task `scrapy__scrapy__pr8067` with non-empty P0
            t4 = s1 / "train157__A_stage1/tasks/scrapy__scrapy__pr8067"
            _write(t4 / "workspace/tests/test_z.py", "def test_z():\n    assert 1 == 1\n")
            _write(t4 / "experiment-inputs/task.md", "## Title\nZeroTargetPos\n\n## Body\nUpdate test_z.\n")
            seals_p = s1 / "native-train-seals.jsonl"
            seals_p.write_text(
                seals_p.read_text(encoding="utf-8")
                + json.dumps({
                    "task_id": "scrapy__scrapy__pr8067",
                    "dataset": "train_pos157",
                    "sealed": True,
                    "canonical_p0": ["tests/test_z.py::test_z"],
                }) + "\n",
                encoding="utf-8",
            )
            _write(
                hist_dir / "scrapy__scrapy__pr8067/prompt.txt",
                render_v53_arm_prompt(
                    arm="F1_plus",
                    task_markdown="## Title\nZeroTargetPos\n\n## Body\nUpdate test_z.\n",
                    canonical_p0=["tests/test_z.py::test_z"],
                ),
            )
            tids4 = ["repo__pkg__pr1", "repo__pkg__pr2", "repo__pkg__pr3", "scrapy__scrapy__pr8067"]
            tids4_p = root / "tids4.json"
            _write(tids4_p, json.dumps(tids4))
            # Mirror Ten-Repo labels schema: formal negative `repo__pkg__pr2` ABSENT from labels JSON,
            # while positive-partition zero-target `scrapy__scrapy__pr8067` IS present with `gold_testcases: []`.
            labels4_p = root / "labels4.json"
            _write(
                labels4_p,
                json.dumps({
                    "repo__pkg__pr1": {"gold_testcases": ["tests/test_m.py::test_a", "tests/test_m.py::test_b"]},
                    "repo__pkg__pr3": {"gold_testcases": ["tests/test_e.py::test_e"]},
                    "scrapy__scrapy__pr8067": {"gold_testcases": []},
                }),
            )

            mat_dir = root / "mat_3arm"
            plan_doc = prepare_v532_stage2_materials(
                stage1_model_root=s1,
                output_dir=mat_dir,
                task_ids=tids4,
                model_profile="deepseek-flash",
                selected_arms=["A", "B", "F1_plus_v21_ctrl"],
                historical_f1_plus_materials_dir=hist_dir,
                code_commit="cafebabe",
            )
            self.assertEqual(plan_doc["arms"], ["A", "B", "F1_plus_v21_ctrl"])
            self.assertEqual(plan_doc["task_count"], 4)
            for it in plan_doc["items"]:
                self.assertEqual(it["symmetry_audit"]["missing_edit_locations"], [])
                self.assertTrue(it["symmetry_audit"]["ctrl_matches_historical_f1_plus"])

            out_dir = root / "exec_3arm"
            pre = preflight_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids4_p,
                model_profile="deepseek-flash",
                max_runs=12,
                max_parallel=2,
                slot_base=30,
                output_dir=out_dir,
            )
            self.assertEqual(pre["status"], "PREFLIGHT_PASS")
            self.assertEqual(pre["new_unique_physical_runs"], 12)
            self.assertEqual(pre["live_model_calls_made"], 0)

            def fake_exec(job: dict) -> dict:
                tid = job["task_id"]
                arm = job["arm"]
                if tid == "repo__pkg__pr3" and arm == "A":
                    return {
                        "raw_response": json.dumps({
                            "add": [{
                                "test_id": "tests/test_e.py::test_e",
                                "clause_id": "C1",
                                "reason_type": "direct_behavior_or_contract_conflict",
                                "source_ref": "tests/test_e.py:L1-L2",
                                "verification_status": "MANUAL_SPEC_ANALYSIS",
                                "edit_location": "custom_non_enum_tag",
                                "evidence": "Directly asserts old output 3.",
                            }],
                            "remove": [],
                        }),
                        "failure_reason": None,
                        "elapsed_seconds": 0.3,
                        "usage": {"input_tokens": 200, "cached_input_tokens": 0, "output_tokens": 40},
                    }
                return {
                    "raw_response": '{"add": [], "remove": [], "notes": "keep"}',
                    "failure_reason": None,
                    "elapsed_seconds": 0.2,
                    "usage": {"input_tokens": 150, "cached_input_tokens": 0, "output_tokens": 20},
                }

            comp = execute_v532_stage2(
                plan_path=mat_dir / "stage2-plan.json",
                task_ids_path=tids4_p,
                output_dir=out_dir,
                model_profile="deepseek-flash",
                max_runs=12,
                max_parallel=2,
                slot_base=30,
                authorize_live=True,
                executor_fn=fake_exec,
            )
            self.assertEqual(comp["dispatched_physical_runs"], 12)
            self.assertEqual(comp["arms"], ["A", "B", "F1_plus_v21_ctrl"])

            score = score_v532_stage2_runs(
                runs_jsonl=Path(comp["runs_jsonl"]),
                host_labels_path=labels4_p,
                seals_jsonl=seals_p,
                n_iter=200,
            )
            self.assertEqual(score["n_pos"], 2)
            self.assertEqual(score["n_neg"], 1)
            self.assertEqual(score["n_pos_zero_gold"], 1)
            self.assertEqual(score["contrast_family"], "3arm_selective_vs_ctrl")
            self.assertEqual(
                score["positive_partition_zero_gold_audit"]["task_ids"],
                ["scrapy__scrapy__pr8067"],
            )
            self.assertEqual(score["arms"]["A"]["non_canonical_edit_location_count"], 1)
            self.assertEqual(score["arms"]["A"]["add_tp"], 1)
            for rq in (
                "RQ1_protocol_B_minus_CTRL",
                "RQ2_fv_B_minus_A",
                "RQ3_overall_A_minus_CTRL",
            ):
                self.assertIn(rq, score["contrasts"])
                self.assertIn("p_holm", score["contrasts"][rq]["macro_f1"])
                self.assertIsNotNone(score["contrasts"][rq]["macro_f1"]["most_influential_pr"])
            self.assertEqual(
                score["contrasts"]["RQ3_overall_A_minus_CTRL"]["note"],
                "overall_system_comparison_jointly_varying_selective_protocol_and_machine_verification",
            )


if __name__ == "__main__":
    unittest.main()
