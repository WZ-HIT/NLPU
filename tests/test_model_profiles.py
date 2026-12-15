"""Offline unit tests for multi-model profile support (`deepseek-flash` & `glm-5-3-flash`) in the 10-repo OpenSpec-Routed pipeline."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
RUNTIME_TEMPLATES = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiment.openspec_routed.model_profiles import (
    DEFAULT_MODEL_PROFILE,
    MODEL_PROFILES,
    resolve_model_profile,
    resolve_secret_file,
    verify_profile_bundle,
)
from experiment.openspec_routed.multirepo_runner import (
    _api_refusal,
    _extract_api_error_text,
    _formal_launch_cmd,
    authorize_output,
    prepare_split_run,
    render_task_compose,
    verify_lock,
)
from experiment.openspec_routed.v4_flagship_suite import render_update_task_compose


class TestModelProfiles(unittest.TestCase):
    def test_all_registered_profile_bundles_verify_cleanly(self) -> None:
        self.assertIn("deepseek-flash", MODEL_PROFILES)
        self.assertIn("glm-5-3-flash", MODEL_PROFILES)
        self.assertIn("glm-5-4", MODEL_PROFILES)
        for name, spec in MODEL_PROFILES.items():
            # Codex CLI 0.153.4 rejects dots in `--profile <CONFIG_PROFILE_V2>`.
            self.assertNotIn(".", spec.profile_name, f"Codex --profile forbids dots: {spec.profile_name}")
            audit = verify_profile_bundle(spec, RUNTIME_TEMPLATES, BENCH)
            self.assertEqual(audit["profile_name"], name)
            self.assertEqual(audit["model_slug"], spec.model_slug)
            self.assertEqual(audit["reasoning_effort"], "high")
            self.assertEqual(len(audit["profile_toml_sha256"]), 64)
            self.assertEqual(len(audit["model_catalog_sha256"]), 64)
            self.assertEqual(len(audit["haproxy_cfg_sha256"]), 64)

        glm = resolve_model_profile("glm-5-3-flash")
        self.assertEqual(glm.model_slug, "glm-5.3-flash")
        self.assertEqual(glm.provider_name, "bigmodel")
        self.assertEqual(glm.provider_host, "open.bigmodel.cn")
        self.assertEqual(glm.base_url, "https://open.bigmodel.cn/api/v1")
        self.assertEqual(glm.secret_target, "/run/secrets/bigmodel_api_key")
        self.assertFalse(glm.allow_reuse_sealed_v24)

        ds = resolve_model_profile("deepseek-flash")
        self.assertTrue(ds.allow_reuse_sealed_v24)

    def test_alias_resolution_and_unknown_profile_fails_closed(self) -> None:
        self.assertEqual(resolve_model_profile(None).profile_name, DEFAULT_MODEL_PROFILE)
        self.assertEqual(resolve_model_profile("glm-5.3-flash").profile_name, "glm-5-3-flash")
        self.assertEqual(resolve_model_profile("glm-5-3-flash").model_slug, "glm-5.3-flash")
        self.assertEqual(resolve_model_profile("glm-5.4").profile_name, "glm-5-4")
        self.assertEqual(resolve_model_profile("GLM-5.4").profile_name, "glm-5-4")
        self.assertEqual(resolve_model_profile("glm-5-4").model_slug, "glm-5.4")
        self.assertFalse(resolve_model_profile("glm-5-4").allow_reuse_sealed_v24)
        with self.assertRaises(ValueError):
            resolve_model_profile("unknown-model-v9")

    def test_secret_env_var_override(self) -> None:
        spec = resolve_model_profile("glm-5-3-flash")
        with mock.patch.dict(os.environ, {"BIGMODEL_API_KEY_FILE": "/tmp/custom-bigmodel-key"}, clear=False):
            self.assertEqual(resolve_secret_file(spec), Path("/tmp/custom-bigmodel-key"))
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BIGMODEL_API_KEY_FILE", None)
            self.assertEqual(resolve_secret_file(spec), Path.home() / ".config/sdd-bench/bigmodel-api-key")

    def test_render_detect_and_update_compose_for_glm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_secret = root / "bigmodel-api-key"
            fake_secret.write_text("dummy", encoding="utf-8")

            doc = render_task_compose(
                project_name="test-glm-detect",
                task_id="demo__pr1",
                workspace_dir=root / "ws",
                planning_dir=root / "plan",
                task_input_dir=root / "inp",
                output_dir=root / "out",
                runtime_dir=RUNTIME_TEMPLATES,
                public_detect_dir=BENCH / "batch/public_detect",
                fv_tools_dir=None,
                fv_runtime_dir=None,
                seccomp_path=root / "seccomp.json",
                haproxy_cfg_path=BENCH / "environments/network/haproxy-3.2.23/bigmodel-tls-egress.cfg",
                entrypoint_path=root / "ep",
                sitecustomize_path=root / "sc.py",
                subnet_octet=51,
                masked_site_packages=[],
                include_secret=True,
                model_profile="glm-5.3-flash",
                secret_file=fake_secret,
            )
            agent = doc["services"]["openspec-detect-agent"]
            self.assertEqual(agent["extra_hosts"], ["open.bigmodel.cn=10.244.51.2"])
            self.assertEqual(agent["labels"]["sdd.model_profile"], "glm-5-3-flash")
            self.assertEqual(agent["secrets"], [{"source": "bigmodel_api_key", "target": "/run/secrets/bigmodel_api_key"}])
            self.assertIn("bigmodel_api_key", doc["secrets"])
            self.assertNotIn("deepseek_api_key", doc["secrets"])
            self.assertEqual(doc["secrets"]["bigmodel_api_key"]["file"], str(fake_secret))

            vol_targets = {v["target"] for v in agent["volumes"]}
            self.assertIn("/run/sdd-home/.codex/glm-5-3-flash.config.toml", vol_targets)
            self.assertIn("/run/sdd-home/.codex/model-catalogs/glm-5-3-flash/models.json", vol_targets)
            self.assertIn("/home/bench/.codex/model-catalogs/glm-5-3-flash/models.json", vol_targets)
            self.assertNotIn("/run/sdd-home/.codex/deepseek-flash.config.toml", vol_targets)

            # Offline (no-secret) compose must omit secrets completely
            offline_doc = render_task_compose(
                project_name="test-glm-probe",
                task_id="demo__pr1",
                workspace_dir=root / "ws",
                planning_dir=root / "plan",
                task_input_dir=root / "inp",
                output_dir=root / "out",
                runtime_dir=RUNTIME_TEMPLATES,
                public_detect_dir=BENCH / "batch/public_detect",
                fv_tools_dir=None,
                fv_runtime_dir=None,
                seccomp_path=root / "seccomp.json",
                haproxy_cfg_path=BENCH / "environments/network/haproxy-3.2.23/bigmodel-tls-egress.cfg",
                entrypoint_path=root / "ep",
                sitecustomize_path=root / "sc.py",
                subnet_octet=21,
                masked_site_packages=[],
                include_secret=False,
                model_profile="glm-5-3-flash",
            )
            self.assertNotIn("secrets", offline_doc)
            self.assertNotIn("secrets", offline_doc["services"]["openspec-detect-agent"])

            # Update compose inherits the exact same BigModel profile & secret contract
            upd_doc = render_update_task_compose(
                project_name="test-glm-update",
                task_id="demo__pr1",
                workspace_dir=root / "ws",
                sealed_planning_dir=root / "plan",
                sealed_manifest_path=root / "manifest.json",
                task_input_dir=root / "inp",
                output_dir=root / "out",
                runtime_dir=RUNTIME_TEMPLATES,
                public_detect_dir=BENCH / "batch/public_detect",
                seccomp_path=root / "seccomp.json",
                haproxy_cfg_path=BENCH / "environments/network/haproxy-3.2.23/bigmodel-tls-egress.cfg",
                entrypoint_path=root / "ep",
                sitecustomize_path=root / "sc.py",
                subnet_octet=91,
                include_secret=True,
                model_profile="glm-5-3-flash",
                secret_file=fake_secret,
            )
            upd_agent = upd_doc["services"]["openspec-update-agent"]
            self.assertEqual(upd_agent["extra_hosts"], ["open.bigmodel.cn=10.244.91.2"])
            self.assertEqual(upd_agent["secrets"], [{"source": "bigmodel_api_key", "target": "/run/secrets/bigmodel_api_key"}])

    def test_launch_cmd_and_api_refusal(self) -> None:
        cmd_glm = _formal_launch_cmd("glm-5.3-flash")
        self.assertIn("--profile glm-5-3-flash", cmd_glm)
        self.assertIn("glm-5-3-flash.config.toml", cmd_glm)
        self.assertIn("model-catalogs/glm-5-3-flash/models.json", cmd_glm)
        self.assertNotIn("deepseek", cmd_glm)

        cmd_glm54 = _formal_launch_cmd("glm-5.4")
        self.assertIn("--profile glm-5-4", cmd_glm54)
        self.assertIn("glm-5-4.config.toml", cmd_glm54)
        self.assertIn("model-catalogs/glm-5-4/models.json", cmd_glm54)
        self.assertNotIn("deepseek", cmd_glm54)

        cmd_ds = _formal_launch_cmd()
        self.assertIn("--profile deepseek-flash", cmd_ds)

        self.assertTrue(_api_refusal('{"error":{"code":"1113","message":"余额不足或无可用资源包"}}', "glm-5-3-flash"))
        self.assertTrue(_api_refusal("HTTP 401 invalid_api_key", "glm-5-3-flash"))
        self.assertFalse(_api_refusal("turn.completed ok", "glm-5-3-flash"))

        # Regression: repository paths/text inside `command_execution` JSONL must NEVER trigger API refusal
        repo_jsonl = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "t1"}),
            json.dumps({
                "type": "item.completed",
                "item": {
                    "type": "command_execution",
                    "aggregated_output": "tests/test_tutorial/test_authentication_error_status_code/test_tutorial001.py:16",
                },
            }),
            json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}}),
        ])
        self.assertFalse(_api_refusal(_extract_api_error_text(repo_jsonl, ""), "glm-5-3-flash"))

        # True API refusal inside Codex `error` / `turn.failed` JSONL or stderr MUST still trigger
        err_jsonl = json.dumps({"type": "error", "message": "HTTP 401 authentication_error: invalid_api_key"})
        self.assertTrue(_api_refusal(_extract_api_error_text(err_jsonl, ""), "glm-5-3-flash"))
        failed_jsonl = json.dumps({"type": "turn.failed", "error": {"message": '{"code":"1113","message":"余额不足"}'}})
        self.assertTrue(_api_refusal(_extract_api_error_text(failed_jsonl, ""), "glm-5-3-flash"))
        self.assertTrue(_api_refusal(_extract_api_error_text(repo_jsonl, "Error: insufficient_quota"), "glm-5-3-flash"))

    def test_prepare_split_run_for_glm_disables_v24_deepseek_reuse_and_locks_bigmodel_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            base_snap = root / "base_snap"
            (base_snap / "tests").mkdir(parents=True)
            (base_snap / "tests/test_sample.py").write_text("def test_alpha():\n    assert True\n", encoding="utf-8")
            (base_snap / "pkg").mkdir(parents=True)
            (base_snap / "pkg/__init__.py").write_text("VAL = 1\n", encoding="utf-8")

            data_root.mkdir()
            (data_root / "split-manifest.json").write_text(
                json.dumps({
                    "records": [{
                        "task_id": "demo__repo__pr1",
                        "repo": "demo/repo",
                        "pr_id": 1,
                        "base_sha": "a" * 40,
                        "split": "dev",
                        "active": True,
                        "v24_status": "REUSE_SEALED_V24",
                        "stage1_route": "1B_SHORT_ANCHORED",
                        "base_snapshot_path": str(base_snap),
                    }]
                }),
                encoding="utf-8",
            )
            (data_root / "ten-repo-enriched-prs.jsonl").write_text(
                json.dumps({
                    "repo": "demo/repo",
                    "pr_id": 1,
                    "pr_created_at": "2026-01-01T00:00:00Z",
                    "title": "Fix alpha behavior in pkg",
                    "body": "Updates VAL handling in pkg/__init__.py.",
                    "inlined_issues": [],
                }) + "\n",
                encoding="utf-8",
            )
            (data_root / "train-only-ti-weights.json").write_text(json.dumps({"weights": {}}), encoding="utf-8")

            out_dir = root / "out_glm"
            with mock.patch("experiment.openspec_routed.multirepo_runner.detect_masked_scrapy_paths", return_value=[]):
                plan = prepare_split_run(
                    data_root=data_root,
                    split_name="dev",
                    output_dir=out_dir,
                    with_ti=False,
                    spec_version="v2.4",
                    model_profile="glm-5.3-flash",
                )

            # Critical anti-contamination guarantee: GLM must NEVER reuse DeepSeek's sealed v2.4 Scrapy outputs!
            self.assertEqual(plan["reused_sealed_count"], 0)
            self.assertEqual(plan["pending_run_count"], 1)
            self.assertEqual(plan["model_profile"], "glm-5-3-flash")
            self.assertEqual(plan["model_slug"], "glm-5.3-flash")
            self.assertEqual(plan["provider_host"], "open.bigmodel.cn")
            self.assertTrue(plan["version"].endswith("-glm-5-3-flash"))

            haproxy_text = (out_dir / "execution-root/security/haproxy.cfg").read_text(encoding="utf-8")
            self.assertIn("open.bigmodel.cn:443", haproxy_text)
            self.assertNotIn("api.deepseek.com", haproxy_text)

            # Lock verifies cleanly
            verified_plan = verify_lock(out_dir)
            self.assertEqual(verified_plan["model_profile"], "glm-5-3-flash")

            # Authorize must fail closed if BigModel secret file is missing
            (out_dir / "offline-acceptance.json").write_text(json.dumps({"status": "PASS"}), encoding="utf-8")
            missing_key = root / "nonexistent-bigmodel-key"
            with mock.patch.dict(os.environ, {"BIGMODEL_API_KEY_FILE": str(missing_key)}, clear=False):
                with self.assertRaisesRegex(AssertionError, "Missing secret file for glm-5-3-flash"):
                    authorize_output(out_dir)

    def test_cli_help_exposes_model_profile(self) -> None:
        checks = [
            ("experiment.openspec_routed.multirepo_runner", ["prepare", "--help"]),
            ("experiment.openspec_routed.v4_flagship_suite", ["prepare-dev", "--help"]),
            ("experiment.openspec_routed.v4_flagship_suite", ["prepare-e1-e2", "--help"]),
            ("experiment.openspec_routed.v4_flagship_suite", ["prepare-e3", "--help"]),
            ("experiment.openspec_routed.v41_detect_suite", ["prepare-dev33", "--help"]),
            ("experiment.openspec_routed.v41_detect_suite", ["prepare-blind93", "--help"]),
            ("experiment.openspec_routed.m6_final_suite", ["prepare-all", "--help"]),
        ]
        for module, argv in checks:
            proc = subprocess.run(
                [sys.executable, "-B", "-m", module, *argv],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertIn("--model-profile", proc.stdout, f"{module} {argv} missing --model-profile")
            self.assertIn("glm-5-3-flash", proc.stdout, f"{module} {argv} missing glm-5-3-flash")
            self.assertIn("glm-5-4", proc.stdout, f"{module} {argv} missing glm-5-4")


if __name__ == "__main__":
    unittest.main()
