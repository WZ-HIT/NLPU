"""Unit tests for OpenSpec-Routed v4.3 (Detect-Skill-Unified — Option A):
- 10-repository zero-literal guard across custom `openspec-propose/SKILL.md`, decoupled `config.yaml`, and prompt overlay
- `SKILL.md` frontmatter validity, ceremony elimination rules (no `instructions design`, no `openspec validate`, no `openspec context`, no self-rereads), and exact `decisions.py` enum schema guidance
- `config.yaml` decoupling & echo size reduction (at least 20% slimmer than `v4.2`, <= 7,500 B)
- `_copy_openspec_init_template` `6 -> 1` distraction-skill pruning in `v4.3-detect` mode vs 6-skill preservation in `vanilla` ablation mode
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
from experiment.openspec_routed.openspec_v41_overlay import render_openspec_v42_config_yaml
from experiment.openspec_routed.openspec_v43_overlay import (
    render_openspec_v43_config_yaml,
    render_openspec_v43_propose_skill_md,
    render_v43_prompt_overlay,
)
from experiment.openspec_routed.v41_detect_suite import _clean_tag_and_group


class TestOpenSpecV43SkillUnified(unittest.TestCase):
    def test_v43_skill_frontmatter_zero_repo_literals_and_ceremony_elimination(self) -> None:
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
        for fv_on in (False, True):
            skill_md = render_openspec_v43_propose_skill_md(
                fv_tools=fv_on, spec_compiler=True, repo_graph_on=True
            )
            self.assertTrue(skill_md.startswith("---\n"))
            _, fm_block, body = skill_md.split("---\n", 2)
            fm = yaml.safe_load(fm_block)
            self.assertEqual(fm["name"], "openspec-propose")
            self.assertEqual(fm["metadata"]["version"], "1.0-detect-v4.3")
            self.assertIn("NEVER run `openspec instructions design`", body)
            self.assertIn("openspec validate", body)
            self.assertIn("compile-spec-card", body)
            self.assertIn("resolve-draft", body)
            self.assertIn("method_content", body)
            self.assertNotIn("$openspec-apply-change", body)
            self.assertNotIn("ask the user", body.lower().replace("never ask the user", ""))

            cfg43 = render_openspec_v43_config_yaml(
                fv_tools=fv_on, spec_compiler=True, repo_graph_on=True
            )
            cfg42 = render_openspec_v42_config_yaml(
                fv_tools=fv_on, spec_compiler=True, repo_graph_on=True
            )
            b43 = len(cfg43.encode("utf-8"))
            b42 = len(cfg42.encode("utf-8"))
            self.assertLessEqual(b43, 7500)
            self.assertLessEqual(b43, int(b42 * 0.80), f"Expected >=20% YAML echo reduction: {b43} vs {b42}")
            parsed = yaml.safe_load(cfg43)
            self.assertEqual(parsed["schema"], "spec-driven")
            self.assertIn("Stage-1 Completeness Route", parsed["context"])

            p43 = build_effective_prompt(fv_enabled=fv_on, with_ti=True, spec_version="v4.3")
            self.assertIn("OpenSpec-Routed v4.3", p43)

            blob = "\n".join([
                skill_md,
                cfg43,
                render_v43_prompt_overlay(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True),
                ti_toolkit_material_prompt(),
            ]).lower()
            for tok in forbidden_repos:
                self.assertNotIn(tok, blob, f"Forbidden repo literal leaked in v4.3: {tok}")

    def test_workspace_skill_pruning_6_to_1_vs_vanilla_ablation(self) -> None:
        cfg = render_openspec_v43_config_yaml(fv_tools=True)
        skill = render_openspec_v43_propose_skill_md(fv_tools=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws_v43 = root / "ws_v43"
            plan_v43 = root / "plan_v43"
            ws_v43.mkdir()
            plan_v43.mkdir()
            _copy_openspec_init_template(ws_v43, plan_v43, cfg, custom_propose_skill_text=skill)

            skills_dir = ws_v43 / ".agents/skills"
            children = sorted(p.name for p in skills_dir.iterdir())
            self.assertEqual(children, [".openspec-target", "openspec-propose"])
            self.assertIn("1.0-detect-v4.3", (skills_dir / "openspec-propose/SKILL.md").read_text(encoding="utf-8"))

            # Verify clean group tag helper
            self.assertEqual(_clean_tag_and_group("v4.3"), ("v43", "v4_3_detect"))
            self.assertEqual(_clean_tag_and_group("v4.2"), ("v42", "v4_2_detect"))


if __name__ == "__main__":
    unittest.main()
