"""Offline unit & anti-leakage tests for Plan C Tier-1 (`indirect_call_bridge`) & New Plan A (`git_cochange_history` + Two-Level Menu)."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_EVIDENCE_PARENT = PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch"
for _p in (str(PROJECT_ROOT), str(STATIC_EVIDENCE_PARENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from experiment.openspec_routed.v54_ac_history_indirect_suite import (  # noqa: E402
    select_plan_a_two_level_candidates,
)
from public_static_evidence import (  # noqa: E402
    TemporalLeakageError,
    build_or_load_source_index,
    discover_indirect_call_candidates,
    extract_pre_task_cochange_signals,
    extract_task_convention_context,
    extract_unified_task_evidence_and_features,
    score_candidate_convention_profile,
)


class TestV54PlanAAndPlanCTier1(unittest.TestCase):
    def test_zero_hardcoded_benchmark_repos_or_pr_numbers_in_new_modules(self) -> None:
        """Anti-overfitting guard: zero benchmark repo names or PR IDs in new analyzer modules."""
        pkg_dir = STATIC_EVIDENCE_PARENT / "public_static_evidence"
        forbidden = [
            "scrapy", "pandas", "matplotlib", "ansible", "django",
            "scikit-learn", "sklearn", "fastapi", "networkx",
            "70593", "23686", "7459", "3525", "5413", "66625",
        ]
        for fname in ("indirect_call_bridge.py", "git_cochange_history.py"):
            txt = (pkg_dir / fname).read_text(encoding="utf-8").lower()
            for tok in forbidden:
                self.assertNotIn(tok, txt, f"Forbidden token {tok!r} found in {fname}")

    def test_plan_c_tier1_multihop_prod_helper_fixture_cli_and_functional_raises(self) -> None:
        """Verify 3-hop prod call chain, 2-hop base-class test helper, fixture factory, CLI subcommand, and assertRaises(Exc, fn)."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mypkg/commands").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)
            (root / "mypkg/__init__.py").write_text("", encoding="utf-8")
            (root / "mypkg/commands/__init__.py").write_text("", encoding="utf-8")
            (root / "mypkg/grid_core.py").write_text(
                "def _validate_shading_grid(rows: int, cols: int) -> None:\n"
                "    if rows < 2 or cols < 2:\n"
                "        raise ValueError('grid too small')\n\n"
                "def _prepare_mesh(rows: int, cols: int) -> tuple[int, int]:\n"
                "    _validate_shading_grid(rows, cols)\n"
                "    return (rows, cols)\n\n"
                "def draw_color_mesh(rows: int, cols: int) -> tuple[int, int]:\n"
                "    return _prepare_mesh(rows, cols)\n",
                encoding="utf-8",
            )
            (root / "mypkg/commands/syncschema.py").write_text(
                "def execute_syncschema(verbosity: int = 1) -> bool:\n"
                "    return verbosity >= 0\n",
                encoding="utf-8",
            )
            (root / "tests/conftest.py").write_text(
                "import pytest\n"
                "from mypkg.grid_core import draw_color_mesh\n\n"
                "@pytest.fixture\n"
                "def mesh_builder():\n"
                "    return draw_color_mesh(3, 3)\n",
                encoding="utf-8",
            )
            (root / "tests/test_grid_and_cli.py").write_text(
                "import unittest\n"
                "from mypkg.grid_core import _validate_shading_grid, draw_color_mesh\n\n"
                "def call_command(cmd_name: str) -> bool:\n"
                "    return bool(cmd_name)\n\n"
                "def test_3hop_prod_entrypoint():\n"
                "    assert draw_color_mesh(2, 2) == (2, 2)\n\n"
                "class BaseRunnerCase(unittest.TestCase):\n"
                "    def _invoke_mesh(self, r: int, c: int):\n"
                "        return draw_color_mesh(r, c)\n\n"
                "class SubMeshTests(BaseRunnerCase):\n"
                "    def test_inherited_helper_penetration(self):\n"
                "        self.assertEqual(self._invoke_mesh(4, 4), (4, 4))\n\n"
                "    def test_functional_assert_raises_target(self):\n"
                "        self.assertRaises(ValueError, _validate_shading_grid, 1, 1)\n\n"
                "def test_fixture_factory_penetration(mesh_builder):\n"
                "    assert mesh_builder == (3, 3)\n\n"
                "def test_cli_string_subcommand_dispatch():\n"
                "    assert call_command('syncschema') is True\n",
                encoding="utf-8",
            )

            idx = build_or_load_source_index(root, use_disk_cache=False)
            task_md = (
                "## Title\n\n"
                "FIX: Raise ValueError in `_validate_shading_grid` and `syncschema` command\n\n"
                "## Body\n\n"
                "Fixes single-row check in `mypkg/grid_core.py` and `mypkg/commands/syncschema.py`.\n"
            )
            hits, diag = discover_indirect_call_candidates(idx, task_md, max_hops=4)

            self.assertGreaterEqual(diag["upward_prod_entrypoints_found"], 2)
            self.assertIn("tests/test_grid_and_cli.py::test_3hop_prod_entrypoint", hits)
            self.assertIn("tests/test_grid_and_cli.py::SubMeshTests.test_inherited_helper_penetration", hits)
            self.assertIn("tests/test_grid_and_cli.py::SubMeshTests.test_functional_assert_raises_target", hits)
            self.assertIn("tests/test_grid_and_cli.py::test_fixture_factory_penetration", hits)
            self.assertIn("tests/test_grid_and_cli.py::test_cli_string_subcommand_dispatch", hits)

    def test_plan_a_git_history_cochange_and_strict_future_commit_isolation(self) -> None:
        """Verify pre-base file & method co-change extraction AND 100% blind isolation from post-base commits."""
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            (repo / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir(parents=True)
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "tester@example.com",
            }
            subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)

            # Commit 0 (unrelated initial commit): create `tests/test_future_only.py` WITHOUT `pkg/loss_ops.py`
            (repo / "tests/test_future_only.py").write_text(
                "def test_future_leak_canary():\n    assert True\n", encoding="utf-8"
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "unrelated canary setup"], check=True, env=env, capture_output=True)

            # Commit 1 (pre-base): create prod + co-evolving test file
            (repo / "pkg/loss_ops.py").write_text("def compute_loss(x):\n    return x\n", encoding="utf-8")
            (repo / "tests/test_loss_ops.py").write_text(
                "from pkg.loss_ops import compute_loss\n\n"
                "def test_loss_specific_values():\n    assert compute_loss(1) == 1\n\n"
                "def test_loss_other():\n    assert compute_loss(2) == 2\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, env=env, capture_output=True)

            # Commit 2 (pre-base): co-change `pkg/loss_ops.py` with `test_loss_specific_values` specifically!
            (repo / "pkg/loss_ops.py").write_text("def compute_loss(x):\n    return x * 1\n", encoding="utf-8")
            (repo / "tests/test_loss_ops.py").write_text(
                "from pkg.loss_ops import compute_loss\n\n"
                "def test_loss_specific_values():\n    assert compute_loss(1) == 1\n    assert compute_loss(0) == 0\n\n"
                "def test_loss_other():\n    assert compute_loss(2) == 2\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "pre-task fix"], check=True, env=env, capture_output=True)
            base_sha = subprocess.run(
                ["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            # Commit 3 (POST-BASE FUTURE COMMIT!): modifies `pkg/loss_ops.py` AND `tests/test_future_only.py`!
            (repo / "pkg/loss_ops.py").write_text("def compute_loss(x):\n    return max(0, x)\n", encoding="utf-8")
            (repo / "tests/test_future_only.py").write_text(
                "def test_future_leak_canary():\n    assert 1 == 1\n", encoding="utf-8"
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "target PR commit (future)"], check=True, env=env, capture_output=True)

            ledger = extract_pre_task_cochange_signals(
                git_dir=repo / ".git",
                base_sha=base_sha,
                grounded_prod_files=["pkg/loss_ops.py"],
                test_file_method_counts={"tests/test_loss_ops.py": 2, "tests/test_future_only.py": 1},
            )
            self.assertTrue(ledger.git_available)
            self.assertTrue(ledger.temporal_ancestry_verified)
            self.assertIn("tests/test_loss_ops.py", ledger.file_cochange_counts)
            self.assertIn("tests/test_loss_ops.py::test_loss_specific_values", ledger.method_cochange_counts)
            # Post-base commit MUST NOT leak `test_future_only.py` or `test_future_leak_canary`!
            self.assertNotIn("tests/test_future_only.py", ledger.file_cochange_counts)
            self.assertNotIn("tests/test_future_only.py::test_future_leak_canary", ledger.method_cochange_counts)
            self.assertEqual(ledger.file_cochange_counts["tests/test_loss_ops.py"], 2)
            self.assertEqual(ledger.method_cochange_counts["tests/test_loss_ops.py::test_loss_specific_values"], 2)

    def test_plan_a_two_level_menu_breaks_8_of_8_monopoly_and_preserves_top8_and_budget(self) -> None:
        """Verify 8/8 single-file monopoly is broken to expose 2nd module while keeping Top-8 100% intact & <= budget."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/masker.py").write_text(
                "def mask_secret(val: str) -> str:\n    return '***'\n", encoding="utf-8"
            )
            (root / "pkg/filter_plugin.py").write_text(
                "from pkg.masker import mask_secret\n"
                "def register_filter(val: str) -> str:\n    return mask_secret(val)\n",
                encoding="utf-8",
            )
            # File 1 has 9 decoy/sibling tests monopolizing Top-8
            f1_lines = ["from pkg.masker import mask_secret\n"]
            for i in range(1, 10):
                f1_lines.append(f"def test_masker_case_{i}():\n    assert mask_secret('a') == '***'\n")
            (root / "tests/test_masker.py").write_text("\n".join(f1_lines), encoding="utf-8")

            # File 2 is the 2nd affected module (`test_filter_plugin.py`) with a @parametrize table host ranked #25!
            (root / "tests/test_filter_plugin.py").write_text(
                "import pytest\n"
                "from pkg.filter_plugin import register_filter\n\n"
                "@pytest.mark.parametrize('v', ['x', 'y'])\n"
                "def test_register_filter_table(v):\n"
                "    assert register_filter(v) == '***'\n",
                encoding="utf-8",
            )

            idx = build_or_load_source_index(root, use_disk_cache=False)
            task_md = "## Title\n\nUpdate `mask_secret` and `register_filter` masking bounds\n"
            _, rows_by_id, _ = extract_unified_task_evidence_and_features(
                task_id="synth__monopoly",
                task_markdown=task_md,
                index=idx,
                canonical_p0=[],
            )
            # Force File 1 to monopolize all 8/8 base Top-8 slots and push File 2 to rank 25
            monopoly_top8 = [f"tests/test_masker.py::test_masker_case_{i}" for i in range(1, 9)]
            target_f2_cid = "tests/test_filter_plugin.py::test_register_filter_table"
            if target_f2_cid in rows_by_id:
                rows_by_id[target_f2_cid]["unified_pool_rank"] = 25

            conv_ctx = extract_task_convention_context(task_md, idx)
            prof_map = {
                cid: {**p.axis_a, **p.axis_b}
                for cid in idx.tests_by_id
                for p in (score_candidate_convention_profile(cid, idx, conv_ctx),)
            }

            sel = select_plan_a_two_level_candidates(
                index=idx,
                task_markdown=task_md,
                canonical_p0=[],
                base_top8_ids=monopoly_top8,
                pool_rows_by_id=rows_by_id,
                conv_profiles_by_id=prof_map,
                menu_max_bytes=900,
            )
            # 1) 100% of existing Top-8 preserved!
            self.assertEqual(sel.primary_top8_ids, monopoly_top8)
            # 2) 2nd module (`tests/test_filter_plugin.py`) broke through monopoly into representative files & exposed IDs!
            self.assertIn("tests/test_filter_plugin.py", sel.representative_files)
            self.assertIn(target_f2_cid, sel.all_exposed_ids)
            # 3) Byte budget strictly honored!
            self.assertLessEqual(sel.menu_bytes, 900)

    def test_t12c_v2_admits_surgical_ac_menu_rescue_and_blocks_sibling_flood(self) -> None:
        """Verify T12c-v2 admits verified menu indirect/H0 rescues while still blocking same-file sibling floods."""
        from experiment.openspec_routed.v52_structured_contract import apply_v52_structured_delta

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/cmd.py").write_text("def run_check() -> bool:\n    return True\n", encoding="utf-8")
            (root / "tests/test_cmd.py").write_text(
                "def call_command(name: str) -> bool:\n    return bool(name)\n\n"
                "def test_cmd_main():\n    assert call_command('check') is True\n\n"
                "def test_cmd_decoy_1():\n    assert call_command('other') is True\n\n"
                "def test_cmd_decoy_2():\n    assert call_command('other2') is True\n",
                encoding="utf-8",
            )
            # 1) Surgical indirect menu rescue on empty P0 -> admitted!
            dfeats = {
                "tests/test_cmd.py::test_cmd_main": {
                    "test_id": "tests/test_cmd.py::test_cmd_main",
                    "ac_menu_displayed": True,
                    "ac_indirect_hit": True,
                    "ac_h0_method_cochange": False,
                },
                "tests/test_cmd.py::test_cmd_decoy_1": {
                    "test_id": "tests/test_cmd.py::test_cmd_decoy_1",
                    "ac_menu_displayed": True,
                    "ac_indirect_hit": False,
                    "ac_h0_method_cochange": False,
                },
                "tests/test_cmd.py::test_cmd_decoy_2": {
                    "test_id": "tests/test_cmd.py::test_cmd_decoy_2",
                    "ac_menu_displayed": True,
                    "ac_indirect_hit": False,
                    "ac_h0_method_cochange": False,
                },
            }
            res_ok = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[],
                delta={
                    "add": ["tests/test_cmd.py::test_cmd_main"],
                    "remove": [],
                    "structured_add": [{
                        "test_id": "tests/test_cmd.py::test_cmd_main",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "tests/test_cmd.py:L4-L5",
                        "evidence": "Invokes check subcommand whose behavior changes.",
                    }],
                    "structured_remove": [],
                },
                task_markdown="## Title\n\nFix `run_check` subcommand exit status\n",
                d_features_by_id=dfeats,
                displayed_candidate_ids=[],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res_ok["p1"], ["tests/test_cmd.py::test_cmd_main"])

            # 2) Same-file redundant sibling flood on non-empty P0 -> decoys rejected!
            res_flood = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_cmd.py::test_cmd_main"],
                delta={
                    "add": [
                        "tests/test_cmd.py::test_cmd_decoy_1",
                        "tests/test_cmd.py::test_cmd_decoy_2",
                    ],
                    "remove": [],
                    "structured_add": [
                        {
                            "test_id": "tests/test_cmd.py::test_cmd_decoy_1",
                            "reason_type": "direct_behavior_or_contract_conflict",
                            "source_ref": "tests/test_cmd.py:L7-L8",
                            "evidence": "Same file sibling.",
                        },
                        {
                            "test_id": "tests/test_cmd.py::test_cmd_decoy_2",
                            "reason_type": "direct_behavior_or_contract_conflict",
                            "source_ref": "tests/test_cmd.py:L10-L11",
                            "evidence": "Same file sibling.",
                        },
                    ],
                    "structured_remove": [],
                },
                task_markdown="## Title\n\nFix `run_check` subcommand exit status\n",
                d_features_by_id=dfeats,
                displayed_candidate_ids=[],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=False,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res_flood["p1"], ["tests/test_cmd.py::test_cmd_main"])

    def test_generic_meta_suite_shield_and_on_demand_menu_gate(self) -> None:
        """Verify `test_common.py` generic meta-suite shield and pre-task on-demand menu trigger rules."""
        from experiment.openspec_routed.v52_structured_contract import (
            apply_v52_structured_delta,
            is_generic_meta_test_file,
        )
        from experiment.openspec_routed.v54_ac_history_indirect_suite import (
            should_attach_on_demand_ac_menu,
        )

        # 1) Generic meta-suite detection
        self.assertTrue(is_generic_meta_test_file("sklearn/tests/test_common.py", "validate params in LinearSVC"))
        self.assertTrue(is_generic_meta_test_file("tests/benchmarks/test_urls.py", "fix url parsing"))
        # Explicitly named in task.md -> NOT vetoed!
        self.assertFalse(is_generic_meta_test_file("sklearn/tests/test_common.py", "update test_common.py checks"))

        # 2) Post-verifier blocks unmentioned `test_common.py` additions on non-empty P0
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg/tests").mkdir(parents=True)
            (root / "pkg/svm.py").write_text("def fit_svm(c=1.0):\n    return c\n", encoding="utf-8")
            (root / "pkg/tests/test_svm.py").write_text(
                "from pkg.svm import fit_svm\ndef test_svm_c():\n    assert fit_svm(1.0) == 1.0\n",
                encoding="utf-8",
            )
            (root / "pkg/tests/test_common.py").write_text(
                "from pkg.svm import fit_svm\ndef test_check_param_validation():\n    assert fit_svm(1.0) == 1.0\n",
                encoding="utf-8",
            )
            res = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=["pkg/tests/test_svm.py::test_svm_c"],
                delta={
                    "add": ["pkg/tests/test_common.py::test_check_param_validation"],
                    "remove": [],
                    "structured_add": [{
                        "test_id": "pkg/tests/test_common.py::test_check_param_validation",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "pkg/tests/test_common.py:L2-L3",
                        "evidence": "Calls fit_svm in generic check.",
                    }],
                    "structured_remove": [],
                },
                task_markdown="## Title\n\nValidate `c` parameter in `fit_svm`\n",
                d_features_by_id={
                    "pkg/tests/test_common.py::test_check_param_validation": {
                        "test_id": "pkg/tests/test_common.py::test_check_param_validation",
                        "ep_symbol_call": True,
                        "ep_kwarg": True,
                        "ac_menu_displayed": True,
                    }
                },
                displayed_candidate_ids=["pkg/tests/test_common.py::test_check_param_validation"],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=False,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res["p1"], ["pkg/tests/test_svm.py::test_svm_c"])

        # 3) On-demand menu trigger logic
        # Net-new API veto -> False even when P0 is empty
        ok_veto, rsn_veto = should_attach_on_demand_ac_menu(
            canonical_p0=[],
            top8_ids=["tests/test_a.py::test_1"],
            rep_files=["tests/test_b.py"],
            menu_bytes=420,
            net_new_api_veto=True,
            has_inlined_issue=False,
            cochange_ledger=None,
        )
        self.assertFalse(ok_veto)
        self.assertEqual(rsn_veto, "net_new_api_veto")

        # Empty P0 with concentrated Top-8 (<= 2 files) -> False (`top8_already_concentrated`)
        ok_conc, rsn_conc = should_attach_on_demand_ac_menu(
            canonical_p0=[],
            top8_ids=["tests/test_a.py::test_1", "tests/test_a.py::test_2"],
            rep_files=["tests/test_b.py"],
            menu_bytes=420,
            net_new_api_veto=False,
            has_inlined_issue=True,
            cochange_ledger=None,
        )
        self.assertFalse(ok_conc)
        self.assertEqual(rsn_conc, "top8_already_concentrated")

        # Empty P0 with scattered Top-8 (>= 3 distinct files) without veto -> True (`G1_empty_p0_scattered_top8`)
        ok_g1, rsn_g1 = should_attach_on_demand_ac_menu(
            canonical_p0=[],
            top8_ids=[
                "tests/test_a.py::test_1",
                "tests/test_b.py::test_2",
                "tests/test_c.py::test_3",
            ],
            rep_files=["tests/test_d.py"],
            menu_bytes=420,
            net_new_api_veto=False,
            has_inlined_issue=True,
            cochange_ledger=None,
        )
        self.assertTrue(ok_g1)
        self.assertEqual(rsn_g1, "G1_empty_p0_scattered_top8")

        # Covered non-empty P0 -> False (`main_top8_sufficient`)
        ok_suff, rsn_suff = should_attach_on_demand_ac_menu(
            canonical_p0=["tests/test_a.py::test_0"],
            top8_ids=["tests/test_a.py::test_1"],
            rep_files=["tests/test_b.py"],
            menu_bytes=420,
            net_new_api_veto=False,
            has_inlined_issue=True,
            cochange_ledger=None,
        )
        self.assertFalse(ok_suff)
        self.assertEqual(rsn_suff, "main_top8_sufficient")


if __name__ == "__main__":
    unittest.main()
