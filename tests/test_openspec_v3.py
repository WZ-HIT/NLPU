"""Unit tests for OpenSpec-Routed v3 (Track A SDD Norm + Track B repo-constraints probe + Gold-blind Dev evaluator)."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
import yaml

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from batch.public_fv import fv
from experiment.openspec_routed.multirepo_runner import (
    build_effective_prompt,
    evaluate_aggregate,
    ti_toolkit_material_prompt,
)
from experiment.openspec_routed.openspec_v3_overlay import (
    render_openspec_v3_config_yaml,
    render_v3_prompt_overlay,
)


class TestOpenSpecV3(unittest.TestCase):
    def test_v3_zero_repo_literals_and_9200b_budget(self) -> None:
        for fv_on in (False, True):
            for probe_on in (False, True):
                cfg_txt = render_openspec_v3_config_yaml(fv_tools=fv_on, implicit_probe=probe_on)
                self.assertLessEqual(len(cfg_txt.encode("utf-8")), 9200)
                parsed = yaml.safe_load(cfg_txt)
                self.assertEqual(parsed["schema"], "spec-driven")
                self.assertIn("Candidate Audit Ledger", "\n".join(parsed["rules"]["tasks"]))
                self.assertIn("Mode-B", parsed["context"])

        combined = "\n".join([
            render_openspec_v3_config_yaml(fv_tools=True, implicit_probe=True),
            render_v3_prompt_overlay(fv_tools=True, implicit_probe=True),
            ti_toolkit_material_prompt(),
            Path(fv.__file__).read_text(encoding="utf-8"),
        ]).lower()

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
        for token in forbidden_repos:
            self.assertNotIn(token, combined, f"Forbidden repo literal in v3 norm/probe: {token}")

    def test_ablation_switch_decoupling(self) -> None:
        # Group 2: v3-Norm-Only (implicit_probe=False)
        cfg_norm_1a = render_openspec_v3_config_yaml(fv_tools=True, implicit_probe=False)
        cfg_norm_1b = render_openspec_v3_config_yaml(fv_tools=False, implicit_probe=False)
        prm_norm_1a = build_effective_prompt(fv_enabled=True, spec_version="v3", implicit_probe=False)
        prm_norm_1b = build_effective_prompt(fv_enabled=False, spec_version="v3", implicit_probe=False)
        self.assertIn("z3-verify", cfg_norm_1a)
        self.assertNotIn("repo-constraints", cfg_norm_1a)
        self.assertNotIn("repo-constraints", cfg_norm_1b)
        self.assertNotIn("/run/fv-tools/fv.py", cfg_norm_1b)
        self.assertNotIn("repo-constraints", prm_norm_1a)
        self.assertNotIn("repo-constraints", prm_norm_1b)

        # Group 3: v3-Full (implicit_probe=True) — both 1A/1C and 1B get repo-constraints, while 1B omits z3/mypy
        cfg_full_1a = render_openspec_v3_config_yaml(fv_tools=True, implicit_probe=True)
        cfg_full_1b = render_openspec_v3_config_yaml(fv_tools=False, implicit_probe=True)
        prm_full_1b = build_effective_prompt(fv_enabled=False, spec_version="v3", implicit_probe=True)
        self.assertIn("repo-constraints", cfg_full_1a)
        self.assertIn("z3-verify", cfg_full_1a)
        self.assertIn("repo-constraints", cfg_full_1b)
        self.assertNotIn("z3-verify", cfg_full_1b)
        self.assertIn("repo-constraints", prm_full_1b)

    def test_fv_repo_constraints_extracts_q2a_q2b_q2c_signals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\nxfail_strict = true\n\n'
                '[[tool.mypy.overrides]]\nmodule = ["tests.legacy.*"]\ncheck_untyped_defs = false\n',
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests/conftest.py").write_text(
                "import pytest\n\n@pytest.fixture(autouse=True)\ndef clean_env():\n    yield\n",
                encoding="utf-8",
            )
            (repo / "tests/test_widget.py").write_text(
                "import sys\nimport pytest\nfrom unittest.mock import Mock\n\n"
                "class BaseWidgetCompliance:\n    pass\n\n"
                "class TestWidget(BaseWidgetCompliance):\n"
                "    @pytest.mark.parametrize('mode', ['fast', 'safe'])\n"
                "    def test_render_widget(self, mode):\n"
                "        m = Mock()\n"
                "        assert mode in ('fast', 'safe')\n"
                "        assert m is not None\n\n"
                "    @pytest.mark.xfail(reason='arrow backend not implemented for widget')\n"
                "    def test_render_widget_arrow(self):\n"
                "        assert False\n\n"
                "    def test_widget_py314_guard(self):\n"
                "        if sys.version_info >= (3, 14):\n"
                "            pytest.skip('pending 3.14 support')\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_api_namespace.py").write_text(
                "import pkg\n\n"
                "def test_lazy_namespace_exports():\n"
                "    for val in pkg.__dict__.values():\n"
                "        assert val is not None\n\n"
                "def test_logger_string_path():\n"
                "    target = 'pkg.core.stream.StreamHandler'\n"
                "    assert target.startswith('pkg.')\n",
                encoding="utf-8",
            )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "repo-constraints",
                    "--repository",
                    str(repo),
                    "--anchors",
                    "render_widget,arrow,3.14,pkg.core.stream,pkg",
                    "--paths",
                    "tests/test_widget.py",
                    "--max-bytes",
                    "4096",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out = json.loads(proc.stdout)
            self.assertTrue(out["ok"])
            self.assertNotIn("error", out)
            self.assertTrue(out["repo_gates"]["filterwarnings_error"])
            self.assertTrue(out["repo_gates"]["xfail_strict"])
            self.assertEqual(out["repo_gates"]["mypy_untyped_override_count"], 1)
            self.assertIn("tests/conftest.py::clean_env", out["repo_gates"]["autouse_fixtures"])

            self.assertEqual(len(out["candidate_file_granularity"]), 1)
            prof = out["candidate_file_granularity"][0]
            self.assertEqual(prof["in_place_idiom"], "MODE_B_SINGLE_ENTRY_FILE")
            self.assertIn("BaseWidgetCompliance", prof["inherited_bases"])
            top_ids = [m["id"] for m in prof["top_owner_or_parametrized_methods"]]
            self.assertIn("tests/test_widget.py::TestWidget.test_render_widget", top_ids)

            guard_ids = {g["id"] for g in out["marker_and_version_guards"]}
            self.assertIn("tests/test_widget.py::TestWidget.test_render_widget_arrow", guard_ids)
            self.assertIn("tests/test_widget.py::TestWidget.test_widget_py314_guard", guard_ids)

            couplings = {c["id"]: c["kind"] for c in out["indirect_couplings"]}
            self.assertEqual(couplings.get("tests/test_api_namespace.py::test_lazy_namespace_exports"), "NAMESPACE_DICT_INTROSPECTION")
            self.assertEqual(couplings.get("tests/test_api_namespace.py::test_logger_string_path"), "STRING_MODULE_PATH")

    def test_gold_blind_evaluate_aggregate_leaks_zero_test_identities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_root = root / "data"
            out_dir = root / "run"
            t_dir = out_dir / "tasks/sample__repo__pr1"
            (t_dir / "planning-artifacts").mkdir(parents=True)
            (t_dir / "output").mkdir(parents=True)
            (data_root / "host-only").mkdir(parents=True)

            secret_gold = "tests/secret_gold_file.py::TestSecretClass.test_hidden_gold_symbol"
            (data_root / "host-only/HOST-ten-repo-labels.json").write_text(
                json.dumps({"labels": {"sample__repo__pr1": {"gold_testcases": [secret_gold]}}}),
                encoding="utf-8",
            )
            (t_dir / "seal.json").write_text(json.dumps({"state": "DETECT_SEALED"}), encoding="utf-8")
            (t_dir / "planning-artifacts/detection-draft.json").write_text(
                json.dumps({"candidates": [{"path": "tests/other.py", "symbols": ["test_wrong"], "reason": "r"}]}),
                encoding="utf-8",
            )
            (t_dir / "output/token-usage.json").write_text(json.dumps({"total_tokens": 84000}), encoding="utf-8")
            (t_dir / "output/agent.jsonl").write_text("repo-constraints\n", encoding="utf-8")
            (out_dir / "plan.json").write_text(
                json.dumps({
                    "version": "openspec-routed-v3-full-multirepo-250k",
                    "spec_version": "v3",
                    "implicit_probe": True,
                    "split": "dev",
                    "targets": [{
                        "task_id": "sample__repo__pr1",
                        "repo": "sample/repo",
                        "stage1_route": "1A_FULL_PROSE",
                        "task_dir": str(t_dir),
                    }],
                }),
                encoding="utf-8",
            )

            res = evaluate_aggregate(data_root=data_root, output_dir=out_dir)
            raw_json = json.dumps(res)
            self.assertNotIn("secret_gold_file", raw_json)
            self.assertNotIn("test_hidden_gold_symbol", raw_json)
            self.assertNotIn("sample__repo__pr1", raw_json)
            self.assertEqual(res["telemetry"]["repo_constraints_called_tasks"], 1)
            self.assertEqual(res["micro_all"]["fn"], 1)


if __name__ == "__main__":
    unittest.main()
