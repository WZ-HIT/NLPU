"""Offline unit tests for OpenSpec-Routed v4.5 (3-node detect-driven schema + cross-stage Mode-A/B/C & WHEN/THEN synthesis)."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
import yaml

from experiment.openspec_routed.multirepo_runner import (
    _copy_openspec_init_template,
    build_effective_prompt,
    ti_toolkit_material_prompt,
)
from experiment.openspec_routed.openspec_v44_overlay import DETECT_DRIVEN_SCHEMA_NAME
from experiment.openspec_routed.openspec_v45_overlay import (
    render_openspec_v45_config_yaml,
    render_openspec_v45_propose_skill_md,
    render_v45_detect_driven_schema_files,
    render_v45_prompt_overlay,
)


class TestOpenSpecV45Synthesis(unittest.TestCase):
    def test_v45_schema_deletes_design_and_restores_when_then_scenarios(self) -> None:
        files = render_v45_detect_driven_schema_files()
        self.assertEqual(
            set(files.keys()),
            {
                "schema.yaml",
                "templates/proposal.md",
                "templates/spec.md",
                "templates/tasks.md",
            },
        )
        self.assertNotIn("templates/design.md", files)
        schema_doc = yaml.safe_load(files["schema.yaml"])
        self.assertEqual(schema_doc["name"], DETECT_DRIVEN_SCHEMA_NAME)
        self.assertEqual([a["id"] for a in schema_doc["artifacts"]], ["proposal", "specs", "tasks"])
        self.assertEqual(schema_doc["artifacts"][2]["requires"], ["specs"])

        # Spec template MUST restore structured `### Requirement:` + `#### Scenario:` + WHEN/THEN
        spec_tpl = files["templates/spec.md"]
        self.assertIn("### Requirement:", spec_tpl)
        self.assertIn("#### Scenario:", spec_tpl)
        self.assertIn("- **WHEN**", spec_tpl)
        self.assertIn("- **THEN**", spec_tpl)
        self.assertIn("Q3b", spec_tpl)
        self.assertIn("Q3d", spec_tpl)

        # Spec instruction MUST encourage concrete internal symbol citations and forbid greenfield contradictions
        spec_inst = schema_doc["artifacts"][1]["instruction"]
        self.assertIn("DO Cite Concrete Internal Symbols", spec_inst)
        for art in schema_doc["artifacts"]:
            low = art["instruction"].lower()
            self.assertNotIn("design.md", low)
            self.assertNotIn("avoid in specs", low)
            self.assertNotIn("openspec validate", low)

    def test_v45_restores_cross_stage_mode_abc_doctrine_and_turn0_prompt_with_zero_repo_literals(self) -> None:
        forbidden_repos = (
            "scrapy",
            "django",
            "pandas",
            "scikit-learn",
            "sklearn",
            "matplotlib",
            "ansible",
            "requests",
            "fastapi",
            "click",
            "networkx",
        )
        schema_files = render_v45_detect_driven_schema_files()
        for fv_on in (True, False):
            cfg45 = render_openspec_v45_config_yaml(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            b_size = len(cfg45.encode("utf-8"))
            self.assertGreaterEqual(b_size, 5000)
            self.assertLessEqual(b_size, 7500)

            parsed = yaml.safe_load(cfg45)
            self.assertEqual(parsed["schema"], DETECT_DRIVEN_SCHEMA_NAME)
            self.assertEqual(set(parsed["rules"].keys()), {"proposal", "specs", "tasks"})
            self.assertNotIn("design", parsed["rules"])
            # Cross-stage context MUST include full Mode-A, Mode-B, Mode-C, and Q2a-Q2d
            for required_tok in ("Mode-A", "Mode-B", "Mode-C", "Q2a", "Q2b", "Q2c", "Q2d", "Anti-Offloading"):
                self.assertIn(required_tok, parsed["context"])

            sk45 = render_openspec_v45_propose_skill_md(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            self.assertIn("1.0-detect-v4.5", sk45)
            self.assertIn("WHEN", sk45)

            # Turn-0 prompt MUST also restore full Mode-A / Mode-B / caller_role matrix
            p45 = build_effective_prompt(fv_enabled=fv_on, with_ti=True, spec_version="v4.5")
            self.assertIn("OpenSpec-Routed v4.5", p45)
            self.assertIn("1. `Mode-A`:", p45)
            self.assertIn("2. `Mode-B`:", p45)
            self.assertIn("3. `caller_role` Precision", p45)

            blob = "\n".join([
                *schema_files.values(),
                cfg45,
                sk45,
                render_v45_prompt_overlay(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True),
                ti_toolkit_material_prompt(),
            ]).lower()
            for tok in forbidden_repos:
                self.assertNotIn(tok, blob, f"Forbidden repo literal in v4.5: {tok}")

    def test_workspace_materializes_v45_schema_with_when_then_spec_template(self) -> None:
        cfg = render_openspec_v45_config_yaml(fv_tools=True)
        sk = render_openspec_v45_propose_skill_md(fv_tools=True)
        sc_files = render_v45_detect_driven_schema_files()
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
            spec_md = (ws / "openspec/schemas/detect-driven/templates/spec.md").read_text(encoding="utf-8")
            self.assertIn("#### Scenario:", spec_md)
            self.assertIn("- **WHEN**", spec_md)
            self.assertFalse((ws / "openspec/schemas/detect-driven/templates/design.md").exists())


if __name__ == "__main__":
    unittest.main()
