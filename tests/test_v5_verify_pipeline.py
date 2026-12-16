"""Offline unit, container-isolation, and synthetic regression tests for Native+Verify v5."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
PUBLIC_V5 = BENCH / "batch/public_v5"
PUBLIC_FV = BENCH / "batch/public_fv"
PUBLIC_DETECT = BENCH / "batch/public_detect"

for _p in (str(ROOT), str(BENCH), str(PUBLIC_V5), str(PUBLIC_FV), str(PUBLIC_DETECT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import contract as pub_contract  # type: ignore
import identity_resolver as id_res  # type: ignore
import verify_draft as vd  # type: ignore
from experiment.openspec_routed import external_baselines as eb
from experiment.openspec_routed import multirepo_runner as mr
from experiment.openspec_routed import v5_verify_pipeline as v5

FORBIDDEN_REPO_LITERALS: tuple[str, ...] = (
    "scrapy",
    "pandas",
    "matplotlib",
    "ansible",
    "django",
    "sklearn",
    "scikit-learn",
    "scikit_learn",
    "requests",
    "click",
    "fastapi",
    "networkx",
)


class V5VerifyPipelineOfflineTests(unittest.TestCase):
    def test_zero_benchmark_repo_literals_in_v5_modules(self) -> None:
        """All v5 static verification and prompt modules must be 100% repository-agnostic."""
        target_files = [
            PUBLIC_V5 / "identity_resolver.py",
            PUBLIC_V5 / "verify_draft.py",
            ROOT / "experiment/openspec_routed/v5_verify_pipeline.py",
        ]
        for fpath in target_files:
            txt = fpath.read_text(encoding="utf-8")
            # Strip import/path lines referencing `sdd-bench/scrapy-sdd` directory structure
            cleaned_lines = [
                ln for ln in txt.splitlines()
                if "sdd-bench/scrapy-sdd" not in ln
            ]
            cleaned = "\n".join(cleaned_lines).lower()
            for lit in FORBIDDEN_REPO_LITERALS:
                pat = rf"\b{re.escape(lit)}\b"
                self.assertIsNone(
                    re.search(pat, cleaned),
                    f"Forbidden repository literal {lit!r} found in {fpath.name}",
                )

    def test_container_isolation_masks_top_level_opt_and_vendored_packages(self) -> None:
        """Live `--network none` container self-check verifying 0 readable benchmark copies outside /workspace."""
        masked = mr.detect_masked_benchmark_paths()
        self.assertIn("/opt/scrapy-source", masked)
        self.assertTrue(any(p.endswith("/site-packages/scrapy") for p in masked))
        self.assertTrue(any(p.endswith("/site-packages/requests") for p in masked))
        self.assertTrue(any(p.endswith("/site-packages/requests_file") for p in masked))
        self.assertTrue(any("pip/_vendor/requests" in p for p in masked))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            sc = root / "scratch"
            out = root / "out"
            ws.mkdir()
            sc.mkdir()
            out.mkdir()
            (ws / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            eb._prepare_native_workspace(ws, sc)

            ep = root / "ep.sh"
            ep.write_text(eb.PORTABLE_NATIVE_ENTRYPOINT, encoding="utf-8")
            ep.chmod(0o555)
            sc_py = root / "sitecustomize.py"
            sc_py.write_text(mr.PORTABLE_SITECUSTOMIZE, encoding="utf-8")
            sc_py.chmod(0o444)

            cname = f"nlpu-v5-isotest-{os.getpid()}-{int(time.time() * 1000) % 100000}"
            cmd = [
                "docker", "run", "--name", cname, "--network", "none", "--read-only",
                "--user", "1007:1007",
                "-e", "HOME=/run/sdd-home",
                "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
                "-e", "CODEX_HOME=/run/sdd-home/.codex",
                "-e", "PYTHONPATH=/opt/sdd-policy",
                "-e", "SDD_AGENT_NO_TESTS=1",
                "--tmpfs", "/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=16m",
                "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,uid=1007,gid=1007,size=16m",
                "--tmpfs", "/opt/sdd-tools:ro,nosuid,nodev,noexec,mode=0555,size=1m",
            ]
            for mp in masked:
                cmd.extend(["--tmpfs", f"{mp}:ro,nosuid,nodev,noexec,mode=0555,size=1m"])
            cmd.extend([
                "-v", f"{ws}:/workspace:ro",
                "-v", f"{sc}:/scratch:rw",
                "-v", f"{out}:/output:rw",
                "-v", f"{ep}:/run/baseline-entrypoint.sh:ro",
                "-v", f"{sc_py}:/opt/sdd-policy/sitecustomize.py:ro",
                "--entrypoint", "/bin/sh",
                mr.AGENT_IMAGE,
                "/run/baseline-entrypoint.sh",
                "python3", "-c",
                (
                    "import os, pathlib\n"
                    "os.chdir('/tmp')\n"
                    "assert not list(pathlib.Path('/opt/scrapy-source').iterdir())\n"
                    "assert not list(pathlib.Path('/usr/local/lib/python3.11/site-packages/pip/_vendor/requests').iterdir())\n"
                    "for pkg in ('scrapy','requests','requests_file','pandas','matplotlib','ansible','django','sklearn','click','fastapi','networkx'):\n"
                    "    try:\n"
                    "        __import__(pkg)\n"
                    "        raise SystemExit(f'UNEXPECTED_IMPORT:{pkg}')\n"
                    "    except ModuleNotFoundError:\n"
                    "        pass\n"
                    "print('ISOLATION_OK')\n"
                ),
            ])
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=60)
                self.assertIn("ISOLATION_OK", proc.stdout)
            finally:
                subprocess.Popen(
                    ["docker", "rm", "-f", cname],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

    def test_identity_resolver_distinguishes_valid_mro_fixture_helper_and_typo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests/bases").mkdir(parents=True)
            (repo / "tests/bases/__init__.py").write_text("", encoding="utf-8")
            (repo / "tests/bases/base_http.py").write_text(
                "class BaseHttpSuite:\n"
                "    def helper_setup(self):\n"
                "        return 1\n"
                "    def test_inherited_redirect(self):\n"
                "        assert self.helper_setup() == 1\n",
                encoding="utf-8",
            )
            (repo / "tests/test_sub.py").write_text(
                "import pytest\n"
                "from tests.bases.base_http import BaseHttpSuite\n\n"
                "@pytest.fixture\n"
                "def test_like_fixture():\n"
                "    return 42\n\n"
                "def build_client():\n"
                "    return object()\n\n"
                "class TestHttp11(BaseHttpSuite):\n"
                "    def test_local_keepalive(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )

            res = id_res.resolve_test_identity_list(
                repo,
                [
                    "tests/test_sub.py::TestHttp11.test_local_keepalive",
                    "tests/test_sub.py::TestHttp11.test_inherited_redirect",
                    "tests/test_sub.py::test_like_fixture",
                    "tests/test_sub.py::build_client",
                    "tests/test_sub.py::TestHttp11",
                    "tests/test_sub.py::TestHttp11.test_nonexistent_typo",
                ],
            )
            self.assertEqual(
                res["canonical_p0"],
                [
                    "tests/test_sub.py::TestHttp11.test_local_keepalive",
                    "tests/bases/base_http.py::BaseHttpSuite.test_inherited_redirect",
                ],
            )
            self.assertEqual(res["counts_by_status"]["VALID_SOURCE_TEST"], 1)
            self.assertEqual(res["counts_by_status"]["INHERITED_MRO_RESOLVED"], 1)
            self.assertEqual(res["counts_by_status"]["NON_TEST_SYMBOL"], 3)
            self.assertEqual(res["counts_by_status"]["UNRESOLVED_SYMBOL"], 1)

            draft = id_res.testcases_to_contract_draft(res["canonical_p0"])
            verdict = pub_contract.validate(draft, repository=repo, protocol="testcase-v1")
            self.assertTrue(verdict["structure_valid"])
            self.assertTrue(verdict["identity_valid"])

    def test_demand_coupled_gates_protect_singletons_and_catch_real_risks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pyproject.toml").write_text(
                '[tool.pytest.ini_options]\nfilterwarnings = ["error"]\n',
                encoding="utf-8",
            )
            (repo / "pkg").mkdir()
            (repo / "pkg/options.py").write_text(
                "def make_option(flag):\n    return flag.replace('-', '_').lower()\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests/test_options.py").write_text(
                "import pytest\n"
                "from pkg.options import make_option\n\n"
                "def test_keyword_flag():\n"
                "    assert make_option('--in') == 'in'\n\n"
                "def test_mismatch_error():\n"
                "    with pytest.raises(AssertionError):\n"
                "        make_option('--bad')\n\n"
                "def test_happy_sibling():\n"
                "    assert make_option('--ok') == 'ok'\n",
                encoding="utf-8",
            )

            # Case A: Singleton valid prediction under strict filterwarnings=error + warning task
            # MUST NOT trigger Gate-C or Gate-D (protects Click #3866 / Pandas #72149 singletons!)
            task_warn = "Emit a `DeprecationWarning` in `make_option` when normalized name is a Python keyword."
            id_single = id_res.resolve_test_identity_list(repo, ["tests/test_options.py::test_keyword_flag"])
            g_single = vd.evaluate_v5_gates(repo, task_warn, "1A_FULL_PROSE", id_single)
            self.assertFalse(g_single["gate_c_triggered"])
            self.assertFalse(g_single["gate_d_triggered"])

            # Case B: Legitimate 2-method explicit named selection -> MUST NOT trigger Gate-D
            task_named = "Update `test_keyword_flag` and `test_happy_sibling` for `make_option`."
            id_two_named = id_res.resolve_test_identity_list(
                repo,
                ["tests/test_options.py::test_keyword_flag", "tests/test_options.py::test_happy_sibling"],
            )
            g_two_named = vd.evaluate_v5_gates(repo, task_named, "1A_FULL_PROSE", id_two_named)
            self.assertFalse(g_two_named["gate_c_triggered"])
            self.assertFalse(g_two_named["gate_d_triggered"])

            # Case C: Small/medium focused selections (<= 24 methods) are protected from Gate-D pruning;
            # large multi-file dependency-propagation avalanches (>= 25 across >= 4 files) trigger Gate-D!
            task_exc = "Raise `ValueError` instead of `AssertionError` in `make_option`."
            id_small_pair = id_res.resolve_test_identity_list(
                repo,
                ["tests/test_options.py::test_mismatch_error", "tests/test_options.py::test_happy_sibling"],
            )
            g_small_pair = vd.evaluate_v5_gates(repo, task_exc, "1A_FULL_PROSE", id_small_pair)
            self.assertFalse(g_small_pair["gate_c_triggered"])
            self.assertFalse(g_small_pair["gate_d_triggered"])

            avalanche_ids: list[str] = []
            for fi in range(1, 6):
                defs = "\n\n".join(f"def test_ind_{k}():\n    assert True" for k in range(1, 6))
                (repo / f"tests/test_ind_{fi}.py").write_text(defs + "\n", encoding="utf-8")
                for k in range(1, 6):
                    avalanche_ids.append(f"tests/test_ind_{fi}.py::test_ind_{k}")

            # 10 methods across 2 files -> still protected from Gate-D
            id_ten_two_files = id_res.resolve_test_identity_list(repo, avalanche_ids[:10])
            g_ten = vd.evaluate_v5_gates(repo, task_exc, "1A_FULL_PROSE", id_ten_two_files)
            self.assertFalse(g_ten["gate_d_triggered"])

            # 25 methods across 5 files -> triggers D1_DEPENDENCY_AVALANCHE
            id_avalanche = id_res.resolve_test_identity_list(repo, avalanche_ids)
            g_avalanche = vd.evaluate_v5_gates(repo, task_exc, "1A_FULL_PROSE", id_avalanche)
            self.assertTrue(g_avalanche["gate_d_triggered"])
            self.assertEqual(g_avalanche["gate_d_reasons"][0]["code"], "D1_DEPENDENCY_AVALANCHE")

            # Case D: Empty draft with explicit `test_keyword_flag` in task -> triggers C1 + C2
            id_empty = id_res.resolve_test_identity_list(repo, [])
            g_empty = vd.evaluate_v5_gates(repo, task_named, "1A_FULL_PROSE", id_empty)
            self.assertTrue(g_empty["gate_c_triggered"])
            codes = {r["code"] for r in g_empty["gate_c_reasons"]}
            self.assertIn("C1_EMPTY_DRAFT", codes)
            self.assertIn("C2_UNCOVERED_EXPLICIT_TEST", codes)

            # Case E: Cross-file Base* suite with target-matched inherited test omitted from P0 -> triggers C3a
            (repo / "tests/bases").mkdir()
            (repo / "tests/bases/http_base.py").write_text(
                "class BaseOptionSuite:\n"
                "    def test_make_option_base_contract(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_sub_opt.py").write_text(
                "from tests.bases.http_base import BaseOptionSuite\n\n"
                "class TestSubOption(BaseOptionSuite):\n"
                "    def test_local_sub_only(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            id_sub_only = id_res.resolve_test_identity_list(
                repo, ["tests/test_sub_opt.py::TestSubOption.test_local_sub_only"]
            )
            g_sub = vd.evaluate_v5_gates(
                repo, "Fix `make_option` handling in subclass handlers.", "1A_FULL_PROSE", id_sub_only
            )
            self.assertTrue(g_sub["gate_c_triggered"])
            self.assertIn(
                "C3_UNCOVERED_CROSS_FILE_BASE",
                {r["code"] for r in g_sub["gate_c_reasons"]},
            )

    def test_delta_patch_synthesis_cluster_exceptions_and_arm_invariants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/core.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests/conftest.py").write_text("# shared fixture at line 1\n", encoding="utf-8")
            (repo / "tests/test_suite.py").write_text(
                "def test_keep_me():\n    assert 1 == 1\n\n"
                "def test_drop_me_1():\n    assert 2 == 2\n\n"
                "def test_drop_me_2():\n    assert 3 == 3\n\n"
                "def test_newly_added():\n    assert 4 == 4\n",
                encoding="utf-8",
            )

            p0 = [
                "tests/test_suite.py::test_keep_me",
                "tests/test_suite.py::test_drop_me_1",
                "tests/test_suite.py::test_drop_me_2",
            ]
            clusters = [
                {
                    "cluster_id": "CL-01",
                    "count": 3,
                    "member_ids": list(p0),
                }
            ]
            patch = {
                "add": [
                    {
                        "test_id": "tests/test_suite.py::test_newly_added",
                        "requirement": "Explicitly cover new return contract",
                        "source_evidence": "pkg/core.py:1",
                        "edit_location": "tests/test_suite.py:10",
                    }
                ],
                "remove": [],
                "remove_clusters": [
                    {
                        "cluster_id": "CL-01",
                        "counterevidence_type": "SHARED_FIXTURE_OR_HELPER_SUFFICIENT",
                        "counterevidence": "Shared fixture in conftest.py handles initialization",
                        "source_location": "tests/conftest.py:1",
                        "keep_exceptions": ["tests/test_suite.py::test_keep_me"],
                    }
                ],
            }

            # Arm C: additions only (removals ignored -> P1 is superset of P0)
            res_c = vd.validate_and_apply_delta_patch(
                repo_root=repo, p0=p0, clusters=clusters, patch_obj=patch, arm="C"
            )
            self.assertEqual(
                res_c["p1"],
                [*p0, "tests/test_suite.py::test_newly_added"],
            )

            # Arm D: removals only (additions ignored -> P1 is subset of P0)
            res_d = vd.validate_and_apply_delta_patch(
                repo_root=repo, p0=p0, clusters=clusters, patch_obj=patch, arm="D"
            )
            self.assertEqual(res_d["p1"], ["tests/test_suite.py::test_keep_me"])

            # Arm E: both additions and cluster removals with keep_exceptions
            res_e = vd.validate_and_apply_delta_patch(
                repo_root=repo, p0=p0, clusters=clusters, patch_obj=patch, arm="E"
            )
            self.assertEqual(
                res_e["p1"],
                [
                    "tests/test_suite.py::test_keep_me",
                    "tests/test_suite.py::test_newly_added",
                ],
            )

            # Arm E single-gate action-space parity with C (gate_c=True, gate_d=False) and D (gate_c=False, gate_d=True)
            res_e_c_only = vd.validate_and_apply_delta_patch(
                repo_root=repo,
                p0=p0,
                clusters=clusters,
                patch_obj=patch,
                arm="E",
                gate_c_triggered=True,
                gate_d_triggered=False,
            )
            self.assertEqual(res_e_c_only["p1"], res_c["p1"])

            res_e_d_only = vd.validate_and_apply_delta_patch(
                repo_root=repo,
                p0=p0,
                clusters=clusters,
                patch_obj=patch,
                arm="E",
                gate_c_triggered=False,
                gate_d_triggered=True,
            )
            self.assertEqual(res_e_d_only["p1"], res_d["p1"])

            # Cryptographic freeze manifest round-trip check
            freeze_path = repo / "v5-final-freeze.json"
            fdoc = v5.write_v5_final_freeze_manifest(freeze_path, note="unit-test freeze")
            vdoc = v5.verify_v5_final_freeze_manifest(freeze_path)
            self.assertEqual(fdoc["locked_module_sha256"], vdoc["locked_module_sha256"])

    def test_negative_specificity_never_counts_unsealed_failures_and_damage_rate_works(self) -> None:
        tids = ["neg_1", "neg_2", "neg_3_unsealed"]
        p0_by_tid = {"neg_1": set(), "neg_2": {"tests/t.py::test_fp"}, "neg_3_unsealed": set()}
        e_by_tid = {"neg_1": set(), "neg_2": set(), "neg_3_unsealed": set()}
        sealed = {"neg_1": True, "neg_2": True, "neg_3_unsealed": False}

        neg_a = v5.evaluate_negative_specificity(
            task_ids=tids, p0_by_tid=p0_by_tid, arm_preds_by_tid=p0_by_tid, p0_sealed_by_tid=sealed
        )
        # Only neg_1 is sealed true empty -> 1/3 = 0.3333 (neg_3_unsealed MUST NOT inflate specificity!)
        self.assertEqual(neg_a["true_empty_sealed_count"], 1)
        self.assertEqual(neg_a["unsealed_failure_count"], 1)
        self.assertAlmostEqual(neg_a["specificity_over_all"], 0.3333, places=4)

        neg_e = v5.evaluate_negative_specificity(
            task_ids=tids, p0_by_tid=p0_by_tid, arm_preds_by_tid=e_by_tid, p0_sealed_by_tid=sealed
        )
        self.assertEqual(neg_e["true_empty_sealed_count"], 2)
        self.assertEqual(neg_e["pruned_fp_to_empty_vs_A"], 1)

        # Damage rate test on positive tasks
        pos_ids = ["pos_1", "pos_2", "pos_3"]
        golds = {
            "pos_1": {"t.py::test_1"},
            "pos_2": {"t.py::test_2"},
            "pos_3": {"t.py::test_3"},
        }
        p0_pos = {
            "pos_1": {"t.py::test_1"},                      # F1 = 1.0
            "pos_2": {"t.py::test_2"},                      # F1 = 1.0
            "pos_3": {"t.py::test_3", "t.py::test_extra"},  # F1 = 0.667
        }
        p1_pos = {
            "pos_1": {"t.py::test_1"},                      # preserved 1.0
            "pos_2": {"t.py::test_2", "t.py::test_bad"},    # damaged 1.0 -> 0.667
            "pos_3": {"t.py::test_3"},                      # upgraded 0.667 -> 1.0
        }
        pm = v5.compute_paired_process_metrics(
            task_ids=pos_ids,
            p0_by_tid=p0_pos,
            p1_by_tid=p1_pos,
            golds_by_tid=golds,
            p0_sealed_by_tid={"pos_1": True, "pos_2": True, "pos_3": True},
            n_resamples=500,
        )
        self.assertEqual(pm["p0_perfect_total"], 2)
        self.assertEqual(pm["p0_perfect_damaged"], 1)
        self.assertAlmostEqual(pm["damage_rate"], 0.5, places=4)
        self.assertEqual(pm["upgraded_to_perfect"], 1)
        self.assertEqual(pm["removed_FP"], 1)
        self.assertEqual(pm["added_FP"], 1)


if __name__ == "__main__":
    unittest.main()
