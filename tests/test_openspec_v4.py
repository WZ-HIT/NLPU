"""Unit tests for OpenSpec-Routed v4 (RepoTestGraph, compile-spec-card, verify-assertions, audit-draft, 10-repo zero-literal guard)."""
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

from batch.public_detect import contract
from batch.public_fv import fv, repo_graph
from experiment.openspec_routed.multirepo_runner import ti_toolkit_material_prompt
from experiment.openspec_routed.openspec_v4_overlay import (
    render_openspec_v4_config_yaml,
    render_v4_prompt_overlay,
)
from experiment.openspec_routed.v4_flagship_suite import render_update_task_compose


class TestOpenSpecV4(unittest.TestCase):
    def test_v4_zero_repo_literals_and_9200b_budget_across_all_switches(self) -> None:
        for fv_on in (False, True):
            for c_on in (False, True):
                for g_on in (False, True):
                    for s_on in (False, True):
                        cfg = render_openspec_v4_config_yaml(
                            fv_tools=fv_on,
                            spec_compiler=c_on,
                            repo_graph_on=g_on,
                            short_circuit=s_on,
                        )
                        self.assertLessEqual(len(cfg.encode("utf-8")), 9200)
                        parsed = yaml.safe_load(cfg)
                        self.assertEqual(parsed["schema"], "spec-driven")
                        self.assertIn("Rule S1", parsed["context"])

        combined = "\n".join([
            render_openspec_v4_config_yaml(fv_tools=True, spec_compiler=True, repo_graph_on=True, short_circuit=True),
            render_v4_prompt_overlay(fv_tools=True, spec_compiler=True, repo_graph_on=True, short_circuit=True),
            ti_toolkit_material_prompt(),
            Path(fv.__file__).read_text(encoding="utf-8"),
            Path(repo_graph.__file__).read_text(encoding="utf-8"),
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
            self.assertNotIn(token, combined, f"Forbidden repo literal in v4 norm/probe/graph: {token}")

    def test_compile_spec_card_cross_file_base_and_monkeypatch_interception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\n', encoding="utf-8"
            )
            (repo / "pkg/handlers").mkdir(parents=True)
            (repo / "pkg/handlers/http_worker.py").write_text(
                "import os\n\n"
                "class HttpWorker:\n"
                "    plugin_name = 'fast_worker'\n"
                "    def connect(self, host: str, strict: bool = False):\n"
                "        self._init_cache()\n"
                "        if not host:\n"
                "            raise ValueError('host cannot be empty')\n"
                "        return host\n\n"
                "    def _init_cache(self):\n"
                "        os.makedirs('/tmp/cache', exist_ok=True)\n",
                encoding="utf-8",
            )
            (repo / "tests/bases").mkdir(parents=True)
            (repo / "tests/bases/base_worker_suite.py").write_text(
                "class BaseWorkerCompliance:\n"
                "    def test_shared_ip_resolution(self):\n"
                "        assert True\n"
                "    def test_shared_timeout(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_http_worker.py").write_text(
                "from tests.bases.base_worker_suite import BaseWorkerCompliance\n\n"
                "class TestHttpWorker(BaseWorkerCompliance):\n"
                "    def test_local_override(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_cache_dir.py").write_text(
                "import os\nfrom pkg.handlers.http_worker import HttpWorker\n\n"
                "def test_worker_cache_creation(monkeypatch):\n"
                "    calls = []\n"
                "    monkeypatch.setattr(os, 'makedirs', lambda p, exist_ok=False: calls.append(p))\n"
                "    w = HttpWorker()\n"
                "    w.connect('example.com')\n"
                "    assert len(calls) == 1\n",
                encoding="utf-8",
            )

            out_card = repo / "card.json"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "compile-spec-card",
                    "--repository",
                    str(repo),
                    "--prod-symbols",
                    "pkg/handlers/http_worker.py::HttpWorker.connect",
                    "--anchors",
                    "ip_resolution,HttpWorker",
                    "--paths",
                    "tests/test_http_worker.py",
                    "--out-card",
                    str(out_card),
                    "--max-bytes",
                    "4096",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            stdout_doc = json.loads(proc.stdout)
            self.assertTrue(stdout_doc["ok"])
            self.assertNotIn("error", stdout_doc)

            card = json.loads(out_card.read_text(encoding="utf-8"))
            # 1. Production 1-hop AST slice extracted ValueError & plugin_name
            excs = [e["exception"] for e in card["prod_ast_slice"]["raised_exceptions"]]
            self.assertIn("ValueError", excs)
            self.assertIn("fast_worker", card["prod_ast_slice"]["plugin_aliases"])

            # 2. Cross-file Base* MRO penetration surfaced physically valid BaseFile::BaseClass.test_* IDs
            base_ids = [
                tid
                for cfb in card["cross_file_base_suites"]
                for tid in cfb["top_valid_base_test_ids"]
            ]
            self.assertIn("tests/bases/base_worker_suite.py::BaseWorkerCompliance.test_shared_ip_resolution", base_ids)

            # 3. Monkeypatch interception hazard caught os.makedirs called via 1-hop _init_cache()
            hazard_ids = [h["test_id"] for h in card["interception_hazards"]]
            self.assertIn("tests/test_cache_dir.py::test_worker_cache_creation", hazard_ids)

    def test_verify_assertions_and_audit_draft_short_circuit_and_cardinality_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests").mkdir()
            lines = ["import pytest\n\nclass TestLargeSuite:\n"]
            lines.append(
                "    def test_regex_error(self):\n"
                "        with pytest.raises(TypeError, match='old regex msg'):\n"
                "            pass\n"
            )
            for i in range(1, 6):
                lines.append(f"    def test_sibling_{i}(self):\n        assert {i} == {i}\n")
            (repo / "tests/test_suite.py").write_text("".join(lines), encoding="utf-8")

            # 1. verify-assertions detects exact exception & regex conflict with zero UNCERTAIN
            va_proc = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "verify-assertions",
                    "--repository",
                    str(repo),
                    "--tests",
                    "tests/test_suite.py::TestLargeSuite.test_regex_error,tests/test_suite.py::TestLargeSuite.test_sibling_1",
                    "--expect-exception",
                    "ValueError",
                    "--sample-new-error-message",
                    "invalid pattern syntax",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            va_out = json.loads(va_proc.stdout)
            by_id = {r["id"]: r["verdict"] for r in va_out["results"]}
            self.assertEqual(by_id["tests/test_suite.py::TestLargeSuite.test_regex_error"], "DIRECT_CONFLICT_MODE_A")
            self.assertEqual(
                by_id["tests/test_suite.py::TestLargeSuite.test_sibling_1"],
                "LEGACY_ASSERTIONS_PASS__CHECK_MODE_B_IF_CLAUSE_UNCOVERED",
            )

            # 2. audit-draft Rule S1: auto-prunes redundant MODE_B sibling on MODE_A-covered 1A clause
            ledger_s1 = repo / "ledger_s1.json"
            out_draft = repo / "draft.json"
            ledger_s1.write_text(
                json.dumps({
                    "stage1_route": "1A_FULL_PROSE",
                    "selected": [
                        {
                            "test_id": "tests/test_suite.py::TestLargeSuite.test_regex_error",
                            "clause_id": "C1",
                            "mode": "MODE_A",
                            "reason": "raises TypeError instead of ValueError",
                        },
                        {
                            "test_id": "tests/test_suite.py::TestLargeSuite.test_sibling_1",
                            "clause_id": "C1",
                            "mode": "MODE_B",
                            "reason": "extra sibling",
                        },
                    ],
                }),
                encoding="utf-8",
            )
            ad_s1 = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "audit-draft",
                    "--repository",
                    str(repo),
                    "--ledger",
                    str(ledger_s1),
                    "--out-draft",
                    str(out_draft),
                    "--auto-prune-s1",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            s1_res = json.loads(ad_s1.stdout)
            self.assertTrue(s1_res["ok"])
            self.assertEqual(s1_res["selected_count"], 1)
            self.assertEqual(s1_res["pruned_by_s1"], ["tests/test_suite.py::TestLargeSuite.test_sibling_1"])

            # Verify emitted draft passes public_detect/contract.py validate!
            emitted = json.loads(out_draft.read_text(encoding="utf-8"))
            c_val = contract.validate(emitted, repo, "testcase-v1")
            self.assertTrue(c_val["structure_valid"] and c_val["identity_valid"])

            # 3. audit-draft Rule S2: blocks >1 MODE_B siblings in large class (>=4 methods) on uncovered clause C2
            ledger_s2 = repo / "ledger_s2.json"
            ledger_s2.write_text(
                json.dumps({
                    "stage1_route": "1A_FULL_PROSE",
                    "selected": [
                        {"test_id": "tests/test_suite.py::TestLargeSuite.test_sibling_1", "clause_id": "C2", "mode": "MODE_B", "reason": "r1"},
                        {"test_id": "tests/test_suite.py::TestLargeSuite.test_sibling_2", "clause_id": "C2", "mode": "MODE_B", "reason": "r2"},
                    ],
                }),
                encoding="utf-8",
            )
            ad_s2 = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "audit-draft",
                    "--repository",
                    str(repo),
                    "--ledger",
                    str(ledger_s2),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(ad_s2.returncode, 2)
            s2_res = json.loads(ad_s2.stdout)
            self.assertFalse(s2_res["ok"])
            self.assertEqual(s2_res["violations"][0]["rule"], "RULE_S2_MODE_B_CARDINALITY_CAP_EXCEEDED")

    def test_rule_s3_must_audit_guard_placement_sidecar_and_e3_update_compose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests").mkdir()
            (repo / "tests/test_mod.py").write_text("def test_alpha():\n    assert 1 == 1\n", encoding="utf-8")
            planning_dir = repo / "planning"
            planning_dir.mkdir()
            spec_card = repo / "card.json"
            spec_card.write_text(
                json.dumps({
                    "stage1_route": "1A_FULL_PROSE",
                    "must_audit_candidates": [
                        {"test_id": "tests/test_mod.py::test_alpha", "source": "INTERCEPT_HAZARD"}
                    ],
                }),
                encoding="utf-8",
            )

            # 1. Empty selected WITHOUT auditing must_audit_candidates triggers RULE_S3 violation
            ledger_unexc = repo / "ledger_unexc.json"
            ledger_unexc.write_text(json.dumps({"stage1_route": "1A_FULL_PROSE", "selected": []}), encoding="utf-8")
            r_fail = subprocess.run(
                [sys.executable, str(fv.__file__), "audit-draft", "--repository", str(repo),
                 "--ledger", str(ledger_unexc), "--spec-card", str(spec_card), "--planning-dir", str(planning_dir)],
                capture_output=True, text=True,
            )
            self.assertEqual(r_fail.returncode, 2)
            self.assertEqual(json.loads(r_fail.stdout)["violations"][0]["rule"], "RULE_S3_UNAUDITED_MUST_AUDIT_CANDIDATE")

            # 2. Empty selected WITH explicit exclusion + Mode-C placement writes new-test-placement.json
            ledger_exc = repo / "ledger_exc.json"
            ledger_exc.write_text(
                json.dumps({
                    "stage1_route": "1A_FULL_PROSE",
                    "selected": [],
                    "excluded_must_audit": [
                        {"test_id": "tests/test_mod.py::test_alpha", "reason": "does not intercept changed path"}
                    ],
                    "new_test_placement": {
                        "target_file": "tests/test_mod.py",
                        "target_class": None,
                        "rationale": "brand-new additive helper needs standalone test",
                    },
                }),
                encoding="utf-8",
            )
            out_draft = repo / "empty_draft.json"
            r_ok = subprocess.run(
                [sys.executable, str(fv.__file__), "audit-draft", "--repository", str(repo),
                 "--ledger", str(ledger_exc), "--spec-card", str(spec_card),
                 "--out-draft", str(out_draft), "--planning-dir", str(planning_dir)],
                capture_output=True, text=True, check=True,
            )
            ok_doc = json.loads(r_ok.stdout)
            self.assertTrue(ok_doc["ok"])
            self.assertTrue((planning_dir / "new-test-placement.json").is_file())
            pl_doc = json.loads((planning_dir / "new-test-placement.json").read_text(encoding="utf-8"))
            self.assertEqual(pl_doc["target_file"], "tests/test_mod.py")

            # 3. Track E3 official SDD_STAGE=update compose isolation check
            compose_doc = render_update_task_compose(
                project_name="test-e3-upd",
                task_id="sample__repo__pr1",
                workspace_dir=repo,
                sealed_planning_dir=planning_dir,
                sealed_manifest_path=spec_card,
                task_input_dir=repo,
                output_dir=planning_dir,
                runtime_dir=repo,
                public_detect_dir=repo,
                seccomp_path=spec_card,
                haproxy_cfg_path=spec_card,
                entrypoint_path=spec_card,
                sitecustomize_path=spec_card,
                subnet_octet=91,
                include_secret=False,
            )
            upd_svc = compose_doc["services"]["openspec-update-agent"]
            self.assertEqual(upd_svc["environment"]["SDD_STAGE"], "update")
            self.assertEqual(upd_svc["environment"]["UPDATE_TARGET_POLICY"], "sealed-detect")
            vols_by_target = {v["target"]: v for v in upd_svc["volumes"]}
            self.assertTrue(vols_by_target["/workspace"].get("read_only"))
            self.assertFalse(vols_by_target["/workspace/tests"].get("read_only", False))
            self.assertTrue(vols_by_target["/workspace/openspec/changes"].get("read_only"))
            self.assertTrue(vols_by_target["/input/detection-manifest.json"].get("read_only"))


if __name__ == "__main__":
    unittest.main()
