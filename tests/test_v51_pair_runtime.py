"""Offline runtime & compose verification tests for v5.1 Stage-2 runner (P4.1a)."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_pair_runner import (
    _acquire_runner_lock,
    _atomic_write_json,
    _default_container_arm_executor,
    _prepare_stage2_runtime_bundle,
    _read_usage_or_none,
    assert_subnet_available,
    build_stage2_compose_doc,
    check_stage2_runtime,
    execute_paired_stage2,
    parse_agent_jsonl_usage,
    preflight_paired_run,
)
from experiment.openspec_routed.v51_paired_stage2 import (
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
    prepare_paired_stage2_arms,
)
from tests.test_v51_pair_runner import _setup_mock_stage1_root


class TestV51PairRuntime(unittest.TestCase):
    def test_real_compose_render_and_docker_compose_config_both_models(self) -> None:
        """Render real Compose for deepseek-flash & glm-5-3-flash and validate via `docker compose config --quiet`."""
        has_docker = shutil.which("docker") is not None
        for idx, model in enumerate(("deepseek-flash", "glm-5-3-flash"), start=21):
            with tempfile.TemporaryDirectory(prefix=f"v51-rt-{model}-") as tmp:
                tmp_p = Path(tmp)
                rt = _prepare_stage2_runtime_bundle(tmp_p / "rt", model)

                # Verify 120k rollout limit, [20000, 8000] reminders, and 900s timeout constant
                parsed_cfg = tomllib.loads((rt["runtime_dir"] / "config.toml").read_text(encoding="utf-8"))
                self.assertEqual(parsed_cfg["features"]["rollout_budget"]["limit_tokens"], ROLLOUT_LIMIT_TOKENS_S2)
                self.assertEqual(ROLLOUT_LIMIT_TOKENS_S2, 120_000)
                self.assertEqual(parsed_cfg["features"]["rollout_budget"]["reminder_at_remaining_tokens"], REMINDER_TOKENS_S2)
                self.assertEqual(REMINDER_TOKENS_S2, [20_000, 8_000])
                self.assertEqual(TIMEOUT_SECONDS_S2, 900)

                ws = tmp_p / "workspace"
                inp = tmp_p / "inputs"
                out = tmp_p / "output"
                scratch = tmp_p / "scratch"
                for d in (ws, inp, out, scratch):
                    d.mkdir(parents=True, exist_ok=True)
                dummy_secret = tmp_p / "dummy.secret"
                dummy_secret.write_text("DUMMY_OFFLINE_TEST_TOKEN\n", encoding="utf-8")

                doc = build_stage2_compose_doc(
                    project_name=f"v51-s2-test-{idx}",
                    task_id="synth__pr1",
                    model_profile=model,
                    workspace_dir=ws,
                    task_input_dir=inp,
                    output_dir=out,
                    scratch_dir=scratch,
                    runtime_bundle=rt,
                    slot=idx,
                    masked_site_packages=["/opt/mask-test"],
                    include_secret=True,
                    secret_file=dummy_secret,
                )

                # Verify structural 10.246.<slot>.* private + 10.247.<slot>.0/24 uplink rewrite
                self.assertEqual(
                    doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"],
                    f"10.246.{idx}.0/24",
                )
                self.assertEqual(
                    doc["networks"]["baseline-detect-uplink"]["ipam"]["config"][0]["subnet"],
                    f"10.247.{idx}.0/24",
                )
                self.assertEqual(
                    doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]["ipv4_address"],
                    f"10.246.{idx}.2",
                )
                self.assertEqual(
                    doc["services"]["baseline-detect-agent"]["networks"]["baseline-detect-private"]["ipv4_address"],
                    f"10.246.{idx}.3",
                )
                extra_hosts = doc["services"]["baseline-detect-agent"]["extra_hosts"]
                self.assertEqual(len(extra_hosts), 1)
                self.assertTrue(extra_hosts[0].endswith(f"=10.246.{idx}.2"))
                self.assertNotIn("10.245.", yaml.safe_dump(doc))

                # Verify read-only workspace/inputs and pull_policy: never
                agent = doc["services"]["baseline-detect-agent"]
                self.assertEqual(agent["pull_policy"], "never")
                self.assertTrue(agent["read_only"])
                vols = {v["target"]: v for v in agent["volumes"]}
                self.assertTrue(vols["/workspace"]["read_only"])
                self.assertTrue(vols["/task-input"]["read_only"])
                self.assertFalse(vols["/scratch"].get("read_only", False))
                self.assertFalse(vols["/output"].get("read_only", False))

                compose_f = tmp_p / "compose.run.yaml"
                compose_f.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
                if has_docker:
                    cp = subprocess.run(
                        ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "config", "--quiet"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                    )
                    self.assertEqual(cp.returncode, 0, msg=f"docker compose config failed for {model}: {cp.stderr}")

    def test_subnet_collision_and_illegal_slot_rejected(self) -> None:
        with self.assertRaises(RuntimeError):
            assert_subnet_available("10.246.10.0/24", active_subnets={"10.246.10.0/24"})
        assert_subnet_available("10.246.11.0/24", active_subnets={"10.246.10.0/24"})

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            with self.assertRaises(ValueError):
                build_stage2_compose_doc(
                    project_name="x",
                    task_id="t",
                    model_profile="deepseek-flash",
                    workspace_dir=p,
                    task_input_dir=p,
                    output_dir=p,
                    scratch_dir=p,
                    runtime_bundle={},
                    slot=0,
                )
            with self.assertRaises(ValueError):
                build_stage2_compose_doc(
                    project_name="x",
                    task_id="t",
                    model_profile="deepseek-flash",
                    workspace_dir=p,
                    task_input_dir=p,
                    output_dir=p,
                    scratch_dir=p,
                    runtime_bundle={},
                    slot=255,
                )

    def test_usage_parser_turn_completed_fallback_and_missing_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            aj = p / "agent.jsonl"
            # Two distinct turns + one duplicate turn_id that must not be double counted
            events = [
                {"type": "thread.started", "thread_id": "t1"},
                {
                    "type": "turn.completed",
                    "turn_id": "turn-1",
                    "usage": {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 120},
                },
                {
                    "type": "turn.completed",
                    "turn_id": "turn-1",
                    "usage": {"input_tokens": 1000, "cached_input_tokens": 600, "output_tokens": 120},
                },
                {
                    "type": "turn.completed",
                    "turn_id": "turn-2",
                    "usage": {"input_tokens": 500, "cached_input_tokens": 300, "output_tokens": 80},
                },
            ]
            aj.write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")

            u = _read_usage_or_none(p / "token-usage.json", aj)
            self.assertEqual(u["usage_status"], "COMPLETE")
            self.assertEqual(u["usage_source"], "agent.jsonl")
            self.assertEqual(u["turn_count"], 2)
            self.assertEqual(u["input_tokens"], 1500)
            self.assertEqual(u["cached_input_tokens"], 900)
            self.assertEqual(u["uncached_input_tokens"], 600)
            self.assertEqual(u["output_tokens"], 200)

            # Partial usage: missing cached_input_tokens must stay None (never 0)
            aj_partial = p / "agent_partial.jsonl"
            aj_partial.write_text(
                json.dumps({"type": "turn.completed", "usage": {"input_tokens": 500}}) + "\n",
                encoding="utf-8",
            )
            u_part = parse_agent_jsonl_usage(aj_partial)
            self.assertEqual(u_part["usage_status"], "PARTIAL")
            self.assertEqual(u_part["input_tokens"], 500)
            self.assertIsNone(u_part["cached_input_tokens"])
            self.assertIsNone(u_part["uncached_input_tokens"])
            self.assertIsNone(u_part["output_tokens"])

            # Missing file -> MISSING
            u_miss = _read_usage_or_none(p / "missing.json", p / "missing.jsonl")
            self.assertEqual(u_miss["usage_status"], "MISSING")
            self.assertIsNone(u_miss["input_tokens"])

    def test_two_phase_ledger_pending_reconciliation_and_fingerprint_mismatch(self) -> None:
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

            # First run completes all 3 arms
            def ok_exec(job: dict) -> dict:
                return {
                    "returncode": 0,
                    "raw_response": json.dumps({"add": [], "remove": [], "notes": "ok"}),
                    "failure_reason": None,
                    "started_at": "2026-12-17T00:00:00Z",
                    "finished_at": "2026-12-17T00:00:01Z",
                    "elapsed_seconds": 1.0,
                    "usage": None,
                }

            comp1 = execute_paired_stage2(
                plan_path=plan_f,
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                executor_fn=ok_exec,
            )
            self.assertEqual(comp1["dispatched_arm_runs"], 3)
            self.assertEqual(comp1["pending_reconciliation_count"], 0)

            # Simulate an interrupted DISPATCHED ledger entry for arm R
            ledger_r = out_dir / "ledger" / f"{tid}__R.json"
            rec_r = json.loads(ledger_r.read_text(encoding="utf-8"))
            _atomic_write_json(
                ledger_r,
                {
                    "status": "DISPATCHED",
                    "fingerprint": rec_r["fingerprint"],
                    "task_id": tid,
                    "arm": "R",
                    "dispatched_at": "2026-12-17T00:00:00Z",
                },
            )

            called: list[str] = []
            comp2 = execute_paired_stage2(
                plan_path=plan_f,
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                executor_fn=lambda job: called.append(job["arm"]) or ok_exec(job),
            )
            # Interrupted arm R must NOT be auto-re-dispatched; marked PENDING_RECONCILIATION
            self.assertEqual(called, [])
            self.assertEqual(comp2["dispatched_arm_runs"], 0)
            self.assertEqual(comp2["reused_ledger_arm_runs"], 2)
            self.assertEqual(comp2["pending_reconciliation_count"], 1)
            self.assertEqual(json.loads(ledger_r.read_text(encoding="utf-8"))["status"], "PENDING_RECONCILIATION")

            # Tamper fingerprint (e.g., cross-protocol resume) -> must fail closed
            rec_l_path = out_dir / "ledger" / f"{tid}__L.json"
            rec_l = json.loads(rec_l_path.read_text(encoding="utf-8"))
            rec_l["fingerprint"]["evidence_mode"] = "locations-relations-v1"
            _atomic_write_json(rec_l_path, rec_l)
            with self.assertRaises(RuntimeError):
                execute_paired_stage2(
                    plan_path=plan_f,
                    pilot_ids_path=pilot_f,
                    model_profile="deepseek-flash",
                    output_dir=out_dir,
                    authorize_live=True,
                    executor_fn=ok_exec,
                )

    def test_concurrency_lock_blocks_second_runner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            with _acquire_runner_lock(out_dir):
                with self.assertRaises(RuntimeError):
                    with _acquire_runner_lock(out_dir):
                        pass

    def test_container_executor_cleanup_error_preserves_original_failure_and_jsonl_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            t_dir = s1_root / "train157__A_stage1/tasks" / tid
            rt = _prepare_stage2_runtime_bundle(tmp_p / "rt", "deepseek-flash")
            prompt_f = tmp_p / "prompt.txt"
            prompt_f.write_text("dummy prompt", encoding="utf-8")

            jsonl_stdout = (
                json.dumps({"item": {"type": "agent_message", "text": '{"add":[],"remove":[],"notes":"from-jsonl"}'}})
                + "\n"
                + json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20}})
                + "\n"
            ).encode("utf-8")

            def fake_subproc(cmd, **kwargs):
                if "up" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, b"", b"")
                if "run" in cmd:
                    return subprocess.CompletedProcess(cmd, 124, jsonl_stdout, b"timed out")
                if "down" in cmd:
                    raise OSError("simulated docker daemon down error")
                return subprocess.CompletedProcess(cmd, 0, b"", b"")

            with mock.patch("experiment.openspec_routed.v51_pair_runner.assert_subnet_available", return_value=None):
                with mock.patch("experiment.openspec_routed.v51_pair_runner.subprocess.run", side_effect=fake_subproc):
                    res = _default_container_arm_executor({
                        "task_id": tid,
                        "arm": "S",
                        "model_profile": "deepseek-flash",
                        "prompt_path": str(prompt_f),
                        "base_workspace": str(t_dir / "workspace"),
                        "stage1_task_dir": str(t_dir),
                        "arm_run_dir": str(tmp_p / "arm_run"),
                        "runtime_bundle": rt,
                        "slot": 33,
                    })

            # Original timeout error preserved despite cleanup OSError
            self.assertEqual(res["failure_reason"], f"timeout_{TIMEOUT_SECONDS_S2}s")
            self.assertIn("OSError", res["cleanup_error"])
            # Fallback extraction from agent.jsonl works (str, not Path)
            self.assertIn("from-jsonl", res["raw_response"])
            # Usage parsed from agent.jsonl
            self.assertEqual(res["usage"]["input_tokens"], 100)
            self.assertEqual(res["usage"]["uncached_input_tokens"], 60)
            self.assertEqual(res["usage"]["usage_source"], "agent.jsonl")

    def test_check_stage2_runtime_and_pilot_sha_validation(self) -> None:
        rt_check = check_stage2_runtime(model_profile="deepseek-flash")
        self.assertEqual(rt_check["live_model_requests_made"], 0)
        self.assertFalse(rt_check["container_probe_executed"])
        self.assertTrue(rt_check["checks"]["runtime_templates"]["ok"])
        self.assertEqual(rt_check["checks"]["runtime_templates"]["parsed_limit_tokens"], 120_000)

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
            with self.assertRaises(RuntimeError):
                preflight_paired_run(
                    plan_path=plan_f,
                    pilot_ids_path=pilot_f,
                    model_profile="deepseek-flash",
                    max_runs=10,
                    expected_pilot_ids_sha256="0" * 64,
                )


if __name__ == "__main__":
    unittest.main()
