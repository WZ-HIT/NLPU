"""Unit tests for OpenSpec-Routed v4.4 (Detect-Driven Schema & Just-In-Time Instructions):
- Physical deletion of the `design` artifact node (`[a['id'] for a in schema['artifacts']] == ['proposal', 'specs', 'tasks']`)
- Zero greenfield contradictions (`Avoid in specs: Internal class/function names`, `check design.md`, `ask the user`)
- 10-repository zero-literal guard across `detect-driven/schema.yaml`, templates, `SKILL.md`, `config.yaml`, and prompt overlay
- Just-In-Time echo elimination: global `config.yaml` shrinks >= 75% vs `v4.3` (`<= 1,800 B`), while stage rules sit once in `proposal` / `specs` / `tasks`
- `_copy_openspec_init_template` materializes `/workspace/openspec/schemas/detect-driven/` + 6->1 pruned `SKILL.md`
"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiment.openspec_routed.multirepo_runner import (
    _copy_openspec_init_template,
    build_effective_prompt,
    ti_toolkit_material_prompt,
)
from experiment.openspec_routed.openspec_v43_overlay import render_openspec_v43_config_yaml
from experiment.openspec_routed.openspec_v44_overlay import (
    DETECT_DRIVEN_SCHEMA_NAME,
    render_detect_driven_schema_files,
    render_openspec_v44_config_yaml,
    render_openspec_v44_propose_skill_md,
    render_v44_prompt_overlay,
)


class TestOpenSpecV44DetectDrivenSchema(unittest.TestCase):
    def test_detect_driven_schema_deletes_design_node_and_eliminates_greenfield_contradictions(self) -> None:
        files = render_detect_driven_schema_files()
        self.assertEqual(
            sorted(files.keys()),
            ["schema.yaml", "templates/proposal.md", "templates/spec.md", "templates/tasks.md"],
        )
        schema_doc = yaml.safe_load(files["schema.yaml"])
        self.assertEqual(schema_doc["name"], DETECT_DRIVEN_SCHEMA_NAME)
        artifacts = schema_doc["artifacts"]
        self.assertEqual([a["id"] for a in artifacts], ["proposal", "specs", "tasks"])
        self.assertEqual(artifacts[0]["requires"], [])
        self.assertEqual(artifacts[1]["requires"], ["proposal"])
        self.assertEqual(artifacts[2]["requires"], ["specs"])

        # Zero toxic greenfield contradictions
        all_schema_text = "\n".join(files.values())
        self.assertNotIn("Avoid in specs", all_schema_text)
        self.assertNotIn("check design.md", all_schema_text)
        self.assertNotIn("design.md", all_schema_text)
        self.assertIn("Cite Concrete Internal Symbols", artifacts[1]["instruction"])
        self.assertIn("Mode-A", artifacts[2]["instruction"])
        self.assertIn("Mode-B", artifacts[2]["instruction"])
        self.assertIn("CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B", artifacts[2]["instruction"])

    def test_v44_jit_echo_shrinks_over_75pct_and_leaks_zero_repo_literals(self) -> None:
        forbidden_repos = (
            "scrapy",
            "pandas",
            "matplotlib",
            "ansible",
            "django",
            "scikit",
            "sklearn",
            "psf/requests",
            "requests.",
            "pallets",
            "click.",
            "fastapi",
            "networkx",
        )
        schema_files = render_detect_driven_schema_files()
        for fv_on in (False, True):
            cfg44 = render_openspec_v44_config_yaml(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            cfg43 = render_openspec_v43_config_yaml(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            b44 = len(cfg44.encode("utf-8"))
            b43 = len(cfg43.encode("utf-8"))
            self.assertLessEqual(b44, 1800)
            self.assertLessEqual(b44, int(b43 * 0.25), f"Expected >=75% YAML size drop: {b44} vs {b43}")

            parsed = yaml.safe_load(cfg44)
            self.assertEqual(parsed["schema"], DETECT_DRIVEN_SCHEMA_NAME)
            self.assertEqual(sorted(parsed["rules"].keys()), ["proposal", "specs", "tasks"])
            self.assertNotIn("design", parsed["rules"])
            self.assertIn("Stage-1 Completeness Route", parsed["context"])

            sk44 = render_openspec_v44_propose_skill_md(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            self.assertIn("1.0-detect-v4.4", sk44)
            p44 = build_effective_prompt(fv_enabled=fv_on, with_ti=True, spec_version="v4.4")
            self.assertIn("OpenSpec-Routed v4.4", p44)

            blob = "\n".join([
                *schema_files.values(),
                cfg44,
                sk44,
                render_v44_prompt_overlay(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True),
                ti_toolkit_material_prompt(),
            ]).lower()
            for tok in forbidden_repos:
                self.assertNotIn(tok, blob, f"Forbidden repo literal in v4.4: {tok}")

    def test_workspace_materializes_detect_driven_schema_without_design_template(self) -> None:
        cfg = render_openspec_v44_config_yaml(fv_tools=True)
        sk = render_openspec_v44_propose_skill_md(fv_tools=True)
        sc_files = render_detect_driven_schema_files()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            plan = root / "plan"
            ws.mkdir()
            plan.mkdir()
            _copy_openspec_init_template(
                ws,
                plan,
                cfg,
                custom_propose_skill_text=sk,
                custom_schema_files=sc_files,
            )
            self.assertTrue((ws / "openspec/schemas/detect-driven/schema.yaml").is_file())
            self.assertTrue((ws / "openspec/schemas/detect-driven/templates/proposal.md").is_file())
            self.assertTrue((ws / "openspec/schemas/detect-driven/templates/spec.md").is_file())
            self.assertTrue((ws / "openspec/schemas/detect-driven/templates/tasks.md").is_file())
            self.assertFalse((ws / "openspec/schemas/detect-driven/templates/design.md").exists())

    def test_dual_model_compose_disjoint_ipam(self) -> None:
        from experiment.openspec_routed.multirepo_runner import render_task_compose

        p = Path("/tmp/dummy")
        ds_doc = render_task_compose(
            project_name="run-ds-s51",
            task_id="scrapy__scrapy__pr7000",
            workspace_dir=p,
            planning_dir=p,
            task_input_dir=p,
            output_dir=p,
            runtime_dir=p,
            public_detect_dir=p,
            fv_tools_dir=None,
            fv_runtime_dir=None,
            seccomp_path=p,
            haproxy_cfg_path=p,
            entrypoint_path=p,
            sitecustomize_path=p,
            subnet_octet=51,
            masked_site_packages=[],
            include_secret=False,
            model_profile="deepseek-flash",
        )
        glm_doc = render_task_compose(
            project_name="run-glm-s81",
            task_id="scrapy__scrapy__pr7000",
            workspace_dir=p,
            planning_dir=p,
            task_input_dir=p,
            output_dir=p,
            runtime_dir=p,
            public_detect_dir=p,
            fv_tools_dir=None,
            fv_runtime_dir=None,
            seccomp_path=p,
            haproxy_cfg_path=p,
            entrypoint_path=p,
            sitecustomize_path=p,
            subnet_octet=81,
            masked_site_packages=[],
            include_secret=False,
            model_profile="glm-5-3-flash",
        )
        self.assertEqual(
            ds_doc["networks"]["openspec-detect-private"]["ipam"]["config"][0]["subnet"],
            "10.244.51.0/24",
        )
        self.assertEqual(
            ds_doc["networks"]["openspec-detect-uplink"]["ipam"]["config"][0]["subnet"],
            "10.246.51.0/24",
        )
        self.assertEqual(
            glm_doc["networks"]["openspec-detect-private"]["ipam"]["config"][0]["subnet"],
            "10.244.81.0/24",
        )
        self.assertEqual(
            glm_doc["networks"]["openspec-detect-uplink"]["ipam"]["config"][0]["subnet"],
            "10.246.81.0/24",
        )
        self.assertIn("open.bigmodel.cn=10.244.81.2", glm_doc["services"]["openspec-detect-agent"]["extra_hosts"])


if __name__ == "__main__":
    unittest.main()
