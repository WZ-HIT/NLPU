"""Offline unit, anti-leakage, and `test_body_only` profiler tests for RQ4 Dynamic Coverage (`dynamic_coverage_bridge` & `v5.5`)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_EVIDENCE_PARENT = PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch"
for _p in (str(PROJECT_ROOT), str(STATIC_EVIDENCE_PARENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from experiment.openspec_routed.v52_structured_contract import apply_v52_structured_delta  # noqa: E402
from experiment.openspec_routed.v55_rq4_dynamic_coverage_suite import (  # noqa: E402
    run_inprocess_dynamic_profile,
    select_rq234_two_level_candidates,
    should_attach_on_demand_rq234_menu,
)
from public_static_evidence import (  # noqa: E402
    build_or_load_source_index,
    discover_dynamic_coverage_candidates,
    make_unavailable_dynamic_ledger,
)


class TestV55RQ4DynamicCoverage(unittest.TestCase):
    def test_zero_hardcoded_benchmark_repos_or_pr_numbers_in_dynamic_module(self) -> None:
        """Anti-overfitting guard: zero benchmark repo names or PR IDs in `dynamic_coverage_bridge.py`."""
        pkg_dir = STATIC_EVIDENCE_PARENT / "public_static_evidence"
        forbidden = [
            "scrapy", "pandas", "matplotlib", "ansible", "django",
            "scikit-learn", "sklearn", "fastapi", "networkx",
            "7920", "8019", "7466", "7545", "70593", "23686",
        ]
        txt = (pkg_dir / "dynamic_coverage_bridge.py").read_text(encoding="utf-8").lower()
        for tok in forbidden:
            self.assertNotIn(tok, txt, f"Forbidden token {tok!r} found in dynamic_coverage_bridge.py")

    def test_inprocess_test_body_only_profiler_captures_dynamic_plugin_and_excludes_setup(self) -> None:
        """Verify `UNIVERSAL_CONTAINER_TRACER_SCRIPT` captures dynamic `getattr` dispatch in test body while excluding `setUp`."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mypkg").mkdir(parents=True)
            (root / "tests").mkdir(parents=True)
            (root / "mypkg/__init__.py").write_text("", encoding="utf-8")
            (root / "mypkg/registry.py").write_text(
                "def shared_setup_bootstrap() -> str:\n"
                "    return 'ready'\n\n"
                "def _internal_codec_flush(payload: str) -> str:\n"
                "    return payload.strip().upper()\n\n"
                "class CheckPlugin:\n"
                "    def execute_action(self, text: str) -> str:\n"
                "        return _internal_codec_flush(text)\n\n"
                "PLUGINS = {'check': CheckPlugin()}\n\n"
                "def dispatch_by_name(name: str, text: str) -> str:\n"
                "    plugin = PLUGINS[name]\n"
                "    fn = getattr(plugin, 'execute_' + 'action')\n"
                "    return fn(text)\n",
                encoding="utf-8",
            )
            (root / "tests/test_dynamic_plugins.py").write_text(
                "import unittest\n"
                "from mypkg.registry import dispatch_by_name, shared_setup_bootstrap\n\n"
                "class DynamicPluginTests(unittest.TestCase):\n"
                "    def setUp(self):\n"
                "        self.state = shared_setup_bootstrap()\n\n"
                "    def test_cli_string_plugin_run(self):\n"
                "        self.assertEqual(dispatch_by_name('check', ' ok '), 'OK')\n\n"
                "    def test_partner_plugin_empty_payload(self):\n"
                "        self.assertEqual(dispatch_by_name('check', '   '), '')\n\n"
                "    def test_unrelated_noop(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
                + "".join(
                    f"\n    def test_decoy_slot_{i}(self):\n        self.assertEqual({i}, {i})\n"
                    for i in range(1, 9)
                ),
                encoding="utf-8",
            )

            idx = build_or_load_source_index(root, use_disk_cache=False)
            ledger = run_inprocess_dynamic_profile(
                index=idx,
                base_sha="a" * 40,
                target_test_files=["tests/test_dynamic_plugins.py"],
            )

            self.assertEqual(ledger.collection_status, "ok")
            self.assertEqual(ledger.complete_test_count, 11)

            # `shared_setup_bootstrap` was called ONLY inside `setUp`, so `test_body_only` MUST NOT record it!
            self.assertNotIn("mypkg/registry.py::shared_setup_bootstrap", ledger.production_to_tests)

            # Dynamic string/getattr dispatch `CheckPlugin.execute_action` -> `_internal_codec_flush` MUST be captured!
            exec_cov = ledger.production_to_tests.get("mypkg/registry.py::CheckPlugin.execute_action") or []
            self.assertEqual(
                sorted(exec_cov),
                [
                    "tests/test_dynamic_plugins.py::DynamicPluginTests.test_cli_string_plugin_run",
                    "tests/test_dynamic_plugins.py::DynamicPluginTests.test_partner_plugin_empty_payload",
                ],
            )
            # Verify call depth tracking: dispatch_by_name (depth 1) -> execute_action (depth 2) -> _internal_codec_flush (depth 3)
            dmap = ledger.test_to_production_depths[
                "tests/test_dynamic_plugins.py::DynamicPluginTests.test_cli_string_plugin_run"
            ]
            self.assertEqual(dmap["mypkg/registry.py::dispatch_by_name"], 1)
            self.assertEqual(dmap["mypkg/registry.py::CheckPlugin.execute_action"], 2)
            self.assertEqual(dmap["mypkg/registry.py::_internal_codec_flush"], 3)

            # Channel D1 (empty P0): Task mentions `CheckPlugin.execute_action` -> discovers both dynamic callers!
            task_md = (
                "## Title\n\n"
                "Fix whitespace handling in `CheckPlugin.execute_action`\n\n"
                "## Body\n\n"
                "Updates `mypkg/registry.py` `CheckPlugin.execute_action` when input is blank.\n"
            )
            d1_hits, d1_diag = discover_dynamic_coverage_candidates(
                index=idx,
                task_markdown=task_md,
                ledger=ledger,
                canonical_p0=[],
            )
            self.assertGreaterEqual(d1_diag["d1_hits"], 2)
            self.assertIn(
                "tests/test_dynamic_plugins.py::DynamicPluginTests.test_cli_string_plugin_run",
                d1_hits,
            )
            self.assertNotIn(
                "tests/test_dynamic_plugins.py::DynamicPluginTests.test_unrelated_noop",
                d1_hits,
            )

            # Channel D2 (partial P0): P0 has `test_cli_string_plugin_run`, task is vague -> recovers partner via `_internal_codec_flush`!
            vague_md = "## Title\n\nFix blank codec flush edge case\n\n## Body\n\nHandle whitespace-only input.\n"
            d2_hits, d2_diag = discover_dynamic_coverage_candidates(
                index=idx,
                task_markdown=vague_md,
                ledger=ledger,
                canonical_p0=["tests/test_dynamic_plugins.py::DynamicPluginTests.test_cli_string_plugin_run"],
            )
            self.assertGreaterEqual(d2_diag["d2_hits"], 1)
            self.assertIn(
                "tests/test_dynamic_plugins.py::DynamicPluginTests.test_partner_plugin_empty_payload",
                d2_hits,
            )

            # On-demand G3 gate triggers when D1/D2 discovers high-specificity unseen dynamic target outside full Top-8
            full_decoy_top8 = [
                f"tests/test_dynamic_plugins.py::DynamicPluginTests.test_decoy_slot_{i}"
                for i in range(1, 9)
            ]
            sel = select_rq234_two_level_candidates(
                index=idx,
                task_markdown=task_md,
                canonical_p0=[],
                base_top8_ids=full_decoy_top8,
                pool_rows_by_id={},
                dynamic_hits_by_id=d1_hits,
            )
            att, reason = should_attach_on_demand_rq234_menu(
                canonical_p0=[],
                top8_ids=full_decoy_top8,
                selection=sel,
                net_new_api_veto=False,
                has_inlined_issue=True,
                cochange_ledger=None,
                dynamic_hits_by_id=d1_hits,
            )
            self.assertTrue(att)
            self.assertTrue(reason.startswith("G3_unseen_rq4_"))

    def test_unavailable_dynamic_ledger_preserves_static_behavior_and_t12c_admits_rq4_hit(self) -> None:
        """Verify `unavailable` dynamic ledger causes zero penalty AND `T12c-v2` admits verified `rq4_dynamic_target_hit`."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/runner.py").write_text("def run_job(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
            (root / "tests/test_jobs.py").write_text(
                "def test_dyn_dispatched_job():\n    assert 1 + 1 == 2\n",
                encoding="utf-8",
            )
            idx = build_or_load_source_index(root, use_disk_cache=False)
            unavail = make_unavailable_dynamic_ledger("b" * 40, "no_image")
            hits, diag = discover_dynamic_coverage_candidates(
                index=idx,
                task_markdown="## Title\n\nFix `run_job`\n",
                ledger=unavail,
            )
            self.assertEqual(hits, {})
            self.assertFalse(diag["dynamic_available"])

            # T12c-v2 admits a surgical menu rescue backed by `rq4_dynamic_target_hit` even without static AST call!
            cid = "tests/test_jobs.py::test_dyn_dispatched_job"
            res = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[],
                delta={
                    "add": [cid],
                    "remove": [],
                    "structured_add": [
                        {
                            "test_id": cid,
                            "reason_type": "direct_behavior_or_contract_conflict",
                            "source_ref": "tests/test_jobs.py:L1-L2",
                            "evidence": "Dynamically dispatches run_job(1) and asserts old return value 2.",
                        }
                    ],
                    "structured_remove": [],
                },
                task_markdown="## Title\n\nFix `run_job` off-by-one return value\n",
                d_features_by_id={
                    cid: {
                        "test_id": cid,
                        "ac_menu_displayed": True,
                        "rq4_dynamic_target_hit": True,
                    }
                },
                displayed_candidate_ids=[],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res["p1"], [cid])

    def test_t12c_v3_mirror_host_empty_p0_cluster_and_unshown_nonexec_veto(self) -> None:
        """Verify T12c-v3 rescues canonical mirror table hosts & 3-item empty-P0 clusters while blocking unshown non-exec FPs."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/serve_static.py").write_text(
                "def serve_resource(path: str, strict: bool = False) -> str:\n    return path\n",
                encoding="utf-8",
            )
            (root / "tests/test_serve_static.py").write_text(
                "import pytest\n\n"
                "@pytest.mark.parametrize('p', ['/a', '/b'])\n"
                "def test_serve_resource(p):\n"
                "    # HTTP client indirect dispatch without direct AST Call to serve_resource\n"
                "    assert p.startswith('/')\n\n"
                "@pytest.mark.parametrize('v', [1, 2])\n"
                "def test_cohesive_table_a(v):\n"
                "    from pkg.serve_static import serve_resource\n"
                "    assert serve_resource(str(v), strict=True)\n\n"
                "@pytest.mark.parametrize('v', [3, 4])\n"
                "def test_cohesive_table_b(v):\n"
                "    from pkg.serve_static import serve_resource\n"
                "    assert serve_resource(str(v), strict=False)\n\n"
                "@pytest.mark.parametrize('v', [5, 6])\n"
                "def test_cohesive_table_c(v):\n"
                "    from pkg.serve_static import serve_resource\n"
                "    assert serve_resource(str(v))\n\n"
                "def test_unshown_lowrank_decoy():\n"
                "    from pkg.serve_static import serve_resource\n"
                "    assert serve_resource('x') == 'x'\n",
                encoding="utf-8",
            )

            # 1) Fix 3A + 3B: Empty P0 (`|P0| == 0`) with 1 indirect mirror table host in Top-8 + 3 cohesive @parametrize methods
            c_mirror = "tests/test_serve_static.py::test_serve_resource"
            c_a = "tests/test_serve_static.py::test_cohesive_table_a"
            c_b = "tests/test_serve_static.py::test_cohesive_table_b"
            c_c = "tests/test_serve_static.py::test_cohesive_table_c"
            task_md = "## Title\n\nSupport `strict` header handling in `serve_resource`\n"

            res_empty = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[],
                delta={
                    "add": [c_mirror],
                    "remove": [],
                    "structured_add": [
                        {
                            "test_id": c_mirror,
                            "reason_type": "in_place_case_or_param_extension",
                            "source_ref": "tests/test_serve_static.py:L3-L7",
                            "evidence": "Parameterized table host testing serve_resource via HTTP client.",
                        }
                    ],
                    "structured_remove": [],
                },
                task_markdown=task_md,
                d_features_by_id={
                    c_mirror: {
                        "test_id": c_mirror,
                        "unified_pool_rank": 3,
                        "eqrrf_channels_hit": 2,
                        "a2_prod_to_test_module_match": 1.0,
                    }
                },
                displayed_candidate_ids=[c_mirror],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res_empty["p1"], [c_mirror])

            # 3-method cohesive @parametrize cluster on empty P0 (`same_file_as_p0 == False`) MUST all 3 survive!
            res_cluster3 = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[],
                delta={
                    "add": [c_a, c_b, c_c],
                    "remove": [],
                    "structured_add": [
                        {
                            "test_id": cid_i,
                            "reason_type": "in_place_case_or_param_extension",
                            "source_ref": "tests/test_serve_static.py:L9-L25",
                            "evidence": "Cohesive parameterized table group calling serve_resource.",
                        }
                        for cid_i in (c_a, c_b, c_c)
                    ],
                    "structured_remove": [],
                },
                task_markdown=task_md,
                d_features_by_id={
                    c_a: {"test_id": c_a, "ac_menu_displayed": True},
                    c_b: {"test_id": c_b, "ac_menu_displayed": True},
                },
                displayed_candidate_ids=[],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(sorted(res_cluster3["p1"]), sorted([c_a, c_b, c_c]))

            # 2) Fix 3C: Non-empty P0 (`|P0| >= 1`) unshown low-rank (`rank=68, channels=1`) decoy MUST be blocked!
            c_decoy = "tests/test_serve_static.py::test_unshown_lowrank_decoy"
            res_nonempty = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[c_a],
                delta={
                    "add": [c_decoy],
                    "remove": [],
                    "structured_add": [
                        {
                            "test_id": c_decoy,
                            "reason_type": "direct_behavior_or_contract_conflict",
                            "source_ref": "tests/test_serve_static.py:L27-L29",
                            "evidence": "Calls serve_resource('x') without strict.",
                        }
                    ],
                    "structured_remove": [],
                },
                task_markdown=task_md,
                d_features_by_id={
                    c_decoy: {
                        "test_id": c_decoy,
                        "ep_kwarg": True,
                        "unified_pool_rank": 68,
                        "eqrrf_channels_hit": 1,
                        "a_target_call_match": "callee_leaf_match",
                        "rq4_complete_traced": True,
                        "rq4_task_has_d1_hits": True,
                        "rq4_executed_any_focal_prod": False,
                    }
                },
                displayed_candidate_ids=[c_b],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res_nonempty["p1"], [c_a])


if __name__ == "__main__":
    unittest.main()
