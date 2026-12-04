"""Unit tests for 10-repository OpenSpec-Routed v2.4 (250k fuse, portable nested test paths, 10-repo literal guard)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from batch import testcase_identity
from batch.public_detect import contract, decisions
from batch.public_fv import fv
from experiment.openspec_routed.multirepo_runner import (
    ROLLOUT_LIMIT_TOKENS,
    run_authorized_targets,
    ti_toolkit_material_prompt,
)
from experiment.openspec_routed.openspec_overlay import (
    render_openspec_config_yaml,
    render_routed_prompt_overlay,
)


class TestMultiRepoPortableV24(unittest.TestCase):
    def test_portable_contract_and_inventory_across_nested_layouts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            sample_paths = [
                "tests/test_cli.py",
                "test/units/module_utils/test_basic.py",
                "pandas/tests/frame/test_where.py",
                "lib/matplotlib/tests/test_axes.py",
                "sklearn/metrics/tests/test_ranking.py",
                "networkx/algorithms/tests/test_cycles.py",
            ]
            for rel in sample_paths:
                f = repo / rel
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("class TestSuite:\n    def test_case_alpha(self):\n        assert 1 == 1\n", encoding="utf-8")

            prod = repo / "pandas/core/frame.py"
            prod.parent.mkdir(parents=True, exist_ok=True)
            prod.write_text("def test_looking_helper():\n    return 1\n", encoding="utf-8")

            # Verify contract.validate accepts all 6 test layouts
            draft = {
                "candidates": [
                    {"path": rel, "symbols": ["TestSuite.test_case_alpha"], "reason": "verified"}
                    for rel in sample_paths
                ]
            }
            res = contract.validate(draft, repo, "testcase-v1")
            self.assertTrue(res["structure_valid"], res)
            self.assertTrue(res["identity_valid"], res)

            # Verify production file is rejected
            bad_draft = {
                "candidates": [
                    {"path": "pandas/core/frame.py", "symbols": ["test_looking_helper"], "reason": "bad"}
                ]
            }
            bad_res = contract.validate(bad_draft, repo, "testcase-v1")
            self.assertFalse(bad_res["structure_valid"])

            # Verify decisions.save works on nested path
            plan_dir = repo / "planning"
            plan_dir.mkdir()
            dec_res = decisions.save(
                plan_dir,
                {
                    "id": "sklearn/metrics/tests/test_ranking.py::TestSuite.test_case_alpha",
                    "task_requirement": "Update metric behavior",
                    "state": "selected",
                    "edit_scope": "method_content",
                    "method_edit_reason": "Asserts old default",
                    "support": ["sklearn/metrics/tests/test_ranking.py:2"],
                    "against": [],
                    "unknowns": [],
                    "exposure": {"stage": "source_expanded", "refs": ["sklearn/metrics/tests/test_ranking.py:1-3"]},
                },
                repo,
            )
            self.assertTrue(dec_res["saved"], dec_res)

            # Verify testcase_identity.inventory & fv.iter_test_files find all 6 even when both top-level & nested exist
            inv = testcase_identity.inventory(repo, "0" * 40)
            self.assertEqual(len(inv["entries"]), 6)
            fv_files = fv.iter_test_files(repo)
            self.assertEqual(sorted(fv_files), sorted(sample_paths))

    def test_ten_repo_zero_literal_leakage_and_budget_caps(self) -> None:
        self.assertEqual(ROLLOUT_LIMIT_TOKENS, 250_000)
        cfg_fv = render_openspec_config_yaml(fv_tools=True)
        self.assertLessEqual(len(cfg_fv.encode("utf-8")), 9200)

        combined = "\n".join([
            cfg_fv,
            render_routed_prompt_overlay(fv_tools=True),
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
            self.assertNotIn(token, combined, f"Forbidden repo name literal found: {token}")

    def test_live_execution_fails_closed_without_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            (out / "authorization.json").write_text(
                json.dumps({"formal_execution_authorized": False}), encoding="utf-8"
            )
            with self.assertRaisesRegex(RuntimeError, "refused"):
                run_authorized_targets(out, authorize_live=False)
            with self.assertRaisesRegex(RuntimeError, "formal_execution_authorized is False"):
                run_authorized_targets(out, authorize_live=True)


if __name__ == "__main__":
    unittest.main()
