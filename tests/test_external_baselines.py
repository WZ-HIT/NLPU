"""Offline unit tests for 10-repo External Agent Baselines (`native`, `vanilla-openspec`, `vanilla-speckit`, `vanilla-cc-sdd`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
RUNTIME_TEMPLATES = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiment.openspec_routed.external_baselines import (
    SUPPORTED_AGENT_BASELINES,
    _apply_frozen_vanilla_sdd_init,
    _baseline_launch_cmd,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
    parse_native_final_response,
    render_baseline_compose,
    render_native_prompt,
    render_vanilla_sdd_prompt,
    testcases_to_detection_draft,
)


class TestExternalBaselines(unittest.TestCase):
    def test_supported_methods_and_prompts_are_pure_and_leak_free(self) -> None:
        self.assertEqual(
            SUPPORTED_AGENT_BASELINES,
            ("native", "vanilla-openspec", "vanilla-speckit", "vanilla-cc-sdd"),
        )
        native_p = render_native_prompt(
            title="Fix URL redirect encoding",
            body="Ensure UTF-8 query params survive redirects.",
            issues_markdown="## Referenced Pre-PR Issues (Same Repository)\n\n### Issue #12: Redirect bug",
        )
        self.assertIn("Fix URL redirect encoding", native_p)
        self.assertIn("### Issue #12: Redirect bug", native_p)
        for forbidden in ("Readiness Assessment", "Stage-1", "openspec", "fv.py", "test-intentions"):
            self.assertNotIn(forbidden, native_p)

        for sdd_tool in ("openspec", "speckit", "cc-sdd"):
            vp = render_vanilla_sdd_prompt(sdd_tool)
            self.assertIn(f"Perform only the {sdd_tool} Detect planning phases", vp)
            for forbidden in ("Stage-1 Completeness Route", "compile-spec-card", "/run/fv-tools", "test-intentions"):
                self.assertNotIn(forbidden, vp)

    def test_frozen_vanilla_init_never_mutates_hardlinked_base_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_snap = root / "base_snap"
            base_snap.mkdir()
            orig_agents = base_snap / "AGENTS.md"
            orig_agents.write_text("ORIGINAL_REPO_AGENTS_CONTENT\n", encoding="utf-8")

            for sdd_tool in ("openspec", "speckit", "cc-sdd"):
                ws = root / f"ws_{sdd_tool}"
                plan_dir = root / f"plan_{sdd_tool}"
                ws.mkdir()
                plan_dir.mkdir()
                # Simulate hardlinked AGENTS.md from base_snapshot_path (as in ansible / networkx / scikit-learn)
                os.link(orig_agents, ws / "AGENTS.md")
                audit = _apply_frozen_vanilla_sdd_init(sdd_tool, ws, plan_dir)
                self.assertEqual(audit["sdd_tool"], sdd_tool)
                self.assertGreater(audit["entry_count"], 0)
                # Base snapshot's original file MUST remain byte-for-byte untouched!
                self.assertEqual(orig_agents.read_text(encoding="utf-8"), "ORIGINAL_REPO_AGENTS_CONTENT\n")
                self.assertTrue((ws / ".codex").is_dir())
                self.assertTrue((ws / ".git").is_dir())

                if sdd_tool == "openspec":
                    cfg = (ws / "openspec/config.yaml").read_text(encoding="utf-8")
                    self.assertIn("schema: spec-driven", cfg)
                    self.assertNotIn("Stage 1", cfg)
                    self.assertNotIn("OpenSpec-Routed", cfg)
                elif sdd_tool == "cc-sdd":
                    self.assertIn("AGENTS.md", audit["unlinked_before_copy"])
                    self.assertNotEqual((ws / "AGENTS.md").read_text(encoding="utf-8"), "ORIGINAL_REPO_AGENTS_CONTENT\n")

    def test_native_workspace_preparation_and_compose_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            sc = root / "scratch"
            ws.mkdir()
            sc.mkdir()
            (ws / "pkg").mkdir()
            (ws / "pkg/mod.py").write_text("x = 1\n", encoding="utf-8")
            _prepare_native_workspace(ws, sc)
            for d in (".git", ".agents", ".codex"):
                self.assertTrue((ws / d).is_dir())
                self.assertEqual(list((ws / d).iterdir()), [])
                self.assertTrue((sc / d).is_dir())
            self.assertFalse(os.access(ws / "pkg/mod.py", os.W_OK))

            fake_secret = root / "key"
            fake_secret.write_text("dummy", encoding="utf-8")

            for profile in ("deepseek-flash", "glm-5.3-flash"):
                native_doc = render_baseline_compose(
                    baseline_method="native",
                    project_name="test-native",
                    task_id="repo__pr1",
                    workspace_dir=ws,
                    planning_dir=None,
                    scratch_dir=sc,
                    task_input_dir=root / "inp",
                    output_dir=root / "out",
                    runtime_dir=RUNTIME_TEMPLATES,
                    public_detect_dir=None,
                    seccomp_path=root / "seccomp.json",
                    haproxy_cfg_path=root / "haproxy.cfg",
                    entrypoint_path=root / "ep.sh",
                    sitecustomize_path=root / "sc.py",
                    subnet_octet=52,
                    masked_site_packages=[],
                    include_secret=True,
                    model_profile=profile,
                    secret_file=fake_secret,
                )
                agent = native_doc["services"]["baseline-detect-agent"]
                self.assertEqual(agent["entrypoint"], ["/bin/sh", "/run/baseline-entrypoint.sh"])
                vol_targets = {v["target"] for v in agent["volumes"]}
                self.assertIn("/scratch", vol_targets)
                self.assertNotIn("/run/sdd-public", vol_targets)
                self.assertNotIn("/run/fv-tools", vol_targets)
                self.assertTrue(any(t.startswith("/opt/sdd-tools:") for t in agent["tmpfs"]))
                self.assertNotIn("SDD_TOOL", agent["environment"])
                self.assertEqual(agent["environment"]["SDD_AGENT_NO_TESTS"], "1")

                cmd = _baseline_launch_cmd(baseline_method="native", model_profile=profile)
                self.assertIn("--add-dir /scratch", cmd)
                self.assertIn("--output-last-message /output/final-response.txt", cmd)
                self.assertIn("/run/native-shell-env.sh", cmd)
                self.assertNotIn("/run/sdd-public/shell-env.sh", cmd)

            for method, expected_tool, expected_mount in (
                ("vanilla-openspec", "openspec", "/workspace/openspec/changes"),
                ("vanilla-speckit", "speckit", "/workspace/specs"),
                ("vanilla-cc-sdd", "cc-sdd", "/workspace/.kiro/specs"),
            ):
                v_doc = render_baseline_compose(
                    baseline_method=method,
                    project_name="test-vanilla",
                    task_id="repo__pr2",
                    workspace_dir=ws,
                    planning_dir=root / "plan",
                    scratch_dir=None,
                    task_input_dir=root / "inp",
                    output_dir=root / "out",
                    runtime_dir=RUNTIME_TEMPLATES,
                    public_detect_dir=BENCH / "batch/public_detect",
                    seccomp_path=root / "seccomp.json",
                    haproxy_cfg_path=root / "haproxy.cfg",
                    entrypoint_path=root / "ep.sh",
                    sitecustomize_path=root / "sc.py",
                    subnet_octet=53,
                    masked_site_packages=[],
                    include_secret=False,
                    model_profile="glm-5-3-flash",
                )
                v_agent = v_doc["services"]["baseline-detect-agent"]
                self.assertEqual(v_agent["environment"]["SDD_TOOL"], expected_tool)
                v_targets = {v["target"] for v in v_agent["volumes"]}
                self.assertIn("/run/sdd-public", v_targets)
                self.assertIn(expected_mount, v_targets)
                self.assertNotIn("/run/fv-tools", v_targets)
                self.assertNotIn("secrets", v_doc)

    def test_native_response_parsing_and_honest_fp_draft_conversion(self) -> None:
        self.assertEqual(parse_native_final_response('{"testcases": []}'), [])
        fenced = 'Here is the result:\n```json\n{"testcases": ["tests/test_a.py::TestA.test_one", "tests/test_a.py::test_two"]}\n```'
        parsed = parse_native_final_response(fenced)
        self.assertEqual(parsed, ["tests/test_a.py::TestA.test_one", "tests/test_a.py::test_two"])

        with self.assertRaises(ValueError):
            parse_native_final_response('{"wrong_key": []}')

        # Malformed predictions without `::` must be preserved so evaluation counts them as FPs
        draft = testcases_to_detection_draft(
            ["tests/test_a.py::test_ok", "hallucinated_no_separator"],
            reason="native",
        )
        flat = {
            f"{c['path']}::{s}"
            for c in draft["candidates"]
            for s in c["symbols"]
        }
        self.assertEqual(flat, {"tests/test_a.py::test_ok", "__invalid_prediction_path__::hallucinated_no_separator"})

        jsonl = "\n".join([
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "thinking..."}}),
            json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": '{"testcases": ["tests/t.py::test_x"]}'}}),
        ])
        self.assertEqual(
            parse_native_final_response(extract_last_agent_message_from_jsonl(jsonl)),
            ["tests/t.py::test_x"],
        )


if __name__ == "__main__":
    unittest.main()
