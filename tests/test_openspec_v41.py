"""Unit tests for OpenSpec-Routed v4.1 (Detect-Dedicated):
- 10-repository zero-literal guard & <= 9,200 B YAML budget
- Surgery 1 & 3: Anti-offloading rule restored; zero `new_test_placement` / `verify-assertions` / `mode_b_cardinality_cap`
- Surgery 2: `sibling_matrix` objective `caller_role` + `warns` + `raises` without per-file count cap
- Surgery 4a: Case-sensitive `exact_phrase_hits` defeating 50-way alphabetical `"a HttpResponse"` ties
- Surgery 4b: `resolve-draft` cross-file `Base*` MRO auto-resolution & standard `contract.py` compatibility
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from batch.public_detect import contract
from batch.public_fv import fv, repo_graph
from experiment.openspec_routed.multirepo_runner import build_effective_prompt, ti_toolkit_material_prompt
from experiment.openspec_routed.openspec_v41_overlay import (
    render_openspec_v41_config_yaml,
    render_openspec_v42_config_yaml,
    render_v41_prompt_overlay,
    render_v42_prompt_overlay,
)


class TestOpenSpecV41Detect(unittest.TestCase):
    def test_v41_zero_repo_literals_9200b_budget_and_no_offloading_or_cap_brakes(self) -> None:
        for fv_on in (False, True):
            for c_on in (False, True):
                for g_on in (False, True):
                    cfg = render_openspec_v41_config_yaml(
                        fv_tools=fv_on,
                        spec_compiler=c_on,
                        repo_graph_on=g_on,
                    )
                    self.assertLessEqual(len(cfg.encode("utf-8")), 9200)
                    parsed = yaml.safe_load(cfg)
                    self.assertEqual(parsed["schema"], "spec-driven")
                    self.assertIn("Stage-1 Completeness Route", parsed["context"])
                    self.assertIn("Never offload testing onto hypothetical future functions", parsed["context"])
                    self.assertNotIn("new_test_placement", cfg)
                    self.assertNotIn("verify-assertions", cfg)
                    self.assertNotIn("mode_b_cardinality_cap", cfg)
                    self.assertNotIn("clause_ledger.json", cfg)

        eff_prompt = build_effective_prompt(fv_enabled=True, with_ti=True, spec_version="v4.1")
        self.assertNotIn("new_test_placement", eff_prompt)
        self.assertNotIn("verify-assertions", eff_prompt)
        self.assertIn("resolve-draft", eff_prompt)

        combined = "\n".join([
            render_openspec_v41_config_yaml(fv_tools=True, spec_compiler=True, repo_graph_on=True),
            render_v41_prompt_overlay(fv_tools=True, spec_compiler=True, repo_graph_on=True),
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
            self.assertNotIn(token, combined, f"Forbidden repo literal in v4.1 norm/probe/graph: {token}")

    def test_exact_phrase_hits_defeats_alphabetical_tie_and_populates_caller_roles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests/alpha").mkdir(parents=True)
            # Create 40 alphabetical noise files containing lowercase-equivalent "a HttpResponse"
            for idx in range(40):
                (repo / f"tests/alpha/test_aaa_{idx:02d}.py").write_text(
                    f"def test_noise_{idx}():\n"
                    f"    '''Returns a HttpResponse instance.'''\n"
                    f"    assert {idx} == {idx}\n",
                    encoding="utf-8",
                )
            # Create 1 target file late in alphabetical order with exact case-sensitive "a HTTP" in docstring
            (repo / "tests/zzz_views").mkdir(parents=True)
            (repo / "tests/zzz_views/test_dispatch.py").write_text(
                "import pytest\n\n"
                "class ViewDispatchTests:\n"
                "    def test_invalid_keyword(self):\n"
                "        '''Rejects a HTTP method name when colliding with attribute.'''\n"
                "        with pytest.raises(ValueError, match='invalid method'):\n"
                "            pass\n\n"
                "    def test_unrelated_default_caller(self):\n"
                "        '''Calls dispatch() with default args while testing logging.'''\n"
                "        assert True\n",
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
                    "--anchors",
                    "a HTTP,an HTTP,dispatch",
                    "--out-card",
                    str(out_card),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            doc = json.loads(proc.stdout)
            self.assertTrue(doc["ok"])
            self.assertNotIn("mode_b_cardinality_cap", proc.stdout)

            card = json.loads(out_card.read_text(encoding="utf-8"))
            eph_ids = [x["id"] for x in card["exact_phrase_hits"]]
            self.assertIn("tests/zzz_views/test_dispatch.py::ViewDispatchTests.test_invalid_keyword", eph_ids)
            self.assertEqual(
                card["must_audit_candidates"][0]["test_id"],
                "tests/zzz_views/test_dispatch.py::ViewDispatchTests.test_invalid_keyword",
            )
            self.assertEqual(card["must_audit_candidates"][0]["source"], "EXACT_LITERAL_OR_PHRASE_HIT")

            # Verify caller_role & raises facts in sibling_matrix without mode_b_cardinality_cap
            prof_by_path = {fp["path"]: fp for fp in card["candidate_files_and_siblings"]}
            self.assertIn("tests/zzz_views/test_dispatch.py", prof_by_path)
            t_prof = prof_by_path["tests/zzz_views/test_dispatch.py"]
            self.assertNotIn("mode_b_cardinality_cap", t_prof)
            roles = {m["id"]: m["caller_role"] for m in t_prof["sibling_matrix"]}
            self.assertIn(
                roles["tests/zzz_views/test_dispatch.py::ViewDispatchTests.test_invalid_keyword"],
                {"DIRECT_SYMBOL_OWNER", "EXCEPTION_OR_WARNING_CONTRACT"},
            )

    def test_resolve_draft_auto_resolves_cross_file_base_mro_and_validates_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests/bases").mkdir(parents=True)
            (repo / "tests/bases/http_base.py").write_text(
                "class BaseHttpSuite:\n"
                "    def test_inherited_ip_address(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_http2.py").write_text(
                "from tests.bases.http_base import BaseHttpSuite\n\n"
                "class TestHttp2Handler(BaseHttpSuite):\n"
                "    def test_local_stream_reset(self):\n"
                "        assert True\n",
                encoding="utf-8",
            )

            # Agent mistakenly predicts inherited method on ChildFile::ChildClass AND bare method without class scope
            in_draft = repo / "in_draft.json"
            out_draft = repo / "resolved_draft.json"
            in_draft.write_text(
                json.dumps({
                    "candidates": [
                        {
                            "path": "tests/test_http2.py",
                            "symbols": [
                                "TestHttp2Handler.test_inherited_ip_address",
                                "test_local_stream_reset",
                            ],
                            "reason": "updates HTTP/2 IP address and stream reset behavior",
                        }
                    ]
                }),
                encoding="utf-8",
            )

            proc = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "resolve-draft",
                    "--repository",
                    str(repo),
                    "--in-draft",
                    str(in_draft),
                    "--out-draft",
                    str(out_draft),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            res = json.loads(proc.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["selected_count"], 2)
            resolutions = {r["from"]: (r["to"], r["resolution"]) for r in res["auto_resolved"]}
            self.assertEqual(
                resolutions["tests/test_http2.py::TestHttp2Handler.test_inherited_ip_address"],
                ("tests/bases/http_base.py::BaseHttpSuite.test_inherited_ip_address", "CROSS_FILE_BASE_MRO"),
            )
            self.assertEqual(
                resolutions["tests/test_http2.py::test_local_stream_reset"],
                ("tests/test_http2.py::TestHttp2Handler.test_local_stream_reset", "UNIQUE_CLASS_SCOPE_IN_FILE"),
            )

            # Emitted resolved_draft.json must pass official contract.py testcase-v1 validation!
            resolved_doc = json.loads(out_draft.read_text(encoding="utf-8"))
            c_val = contract.validate(resolved_doc, repo, "testcase-v1")
            self.assertTrue(c_val["structure_valid"] and c_val["identity_valid"])

            # Verify empty-draft must_audit guard
            card_p = repo / "card.json"
            card_p.write_text(
                json.dumps({
                    "must_audit_candidates": [
                        {
                            "test_id": "tests/bases/http_base.py::BaseHttpSuite.test_inherited_ip_address",
                            "source": "CROSS_FILE_BASE_SUITE",
                        }
                    ]
                }),
                encoding="utf-8",
            )
            empty_in = repo / "empty.json"
            empty_in.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            p_empty = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "resolve-draft",
                    "--repository",
                    str(repo),
                    "--in-draft",
                    str(empty_in),
                    "--spec-card",
                    str(card_p),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(p_empty.returncode, 2)
            self.assertEqual(json.loads(p_empty.stdout)["status"], "EMPTY_DRAFT_CHECK_MUST_AUDIT_FIRST")

            p_empty_ok = subprocess.run(
                [
                    sys.executable,
                    str(fv.__file__),
                    "resolve-draft",
                    "--repository",
                    str(repo),
                    "--in-draft",
                    str(empty_in),
                    "--spec-card",
                    str(card_p),
                    "--allow-empty-after-audit",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(p_empty_ok.stdout)["ok"])

    def test_v42_word_boundary_canonical_empty_guard_and_mass_sweep_guard(self) -> None:
        # 1. Verify v4.2 YAML budget & zero repo literals
        for fv_on in (False, True):
            cfg42 = render_openspec_v42_config_yaml(fv_tools=fv_on, spec_compiler=True, repo_graph_on=True)
            self.assertLessEqual(len(cfg42.encode("utf-8")), 9200)
        p42 = build_effective_prompt(fv_enabled=True, with_ti=True, spec_version="v4.2")
        self.assertIn("OpenSpec-Routed v4.2", p42)
        for token in ("scrapy", "pandas", "matplotlib", "ansible", "django", "scikit", "sklearn", "fastapi", "networkx", "pallets", "click."):
            self.assertNotIn(token, (cfg42 + "\n" + p42).lower())

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "tests").mkdir()
            # "via HTTP" must NOT match exact word-bounded "a HTTP", while "a HTTP method" MUST match!
            (repo / "tests/test_proxy.py").write_text(
                "def test_via_http_header():\n"
                "    '''Forwards request via HTTP proxy.'''\n"
                "    assert True\n",
                encoding="utf-8",
            )
            (repo / "tests/test_view.py").write_text(
                "def test_a_http_article():\n"
                "    '''Rejects a HTTP method name.'''\n"
                "    assert True\n",
                encoding="utf-8",
            )
            card_out = repo / "card.json"
            subprocess.run(
                [
                    sys.executable, str(fv.__file__), "compile-spec-card",
                    "--repository", str(repo),
                    "--anchors", "a HTTP",
                    "--out-card", str(card_out),
                ],
                check=True, capture_output=True, text=True,
            )
            card_doc = json.loads(card_out.read_text(encoding="utf-8"))
            eph_ids = [x["id"] for x in card_doc["exact_phrase_hits"]]
            self.assertEqual(eph_ids, ["tests/test_view.py::test_a_http_article"])

            # 2. Verify TOP_CANONICAL_OR_PARAMETRIZED_HOME blocks premature empty [] drafts in v4.2!
            canon_card = repo / "canon_card.json"
            canon_card.write_text(
                json.dumps({
                    "must_audit_candidates": [
                        {"test_id": "tests/test_view.py::test_a_http_article", "source": "TOP_CANONICAL_OR_PARAMETRIZED_HOME"}
                    ]
                }),
                encoding="utf-8",
            )
            empty_in = repo / "empty.json"
            empty_in.write_text(json.dumps({"candidates": []}), encoding="utf-8")
            p_canon = subprocess.run(
                [
                    sys.executable, str(fv.__file__), "resolve-draft",
                    "--repository", str(repo),
                    "--in-draft", str(empty_in),
                    "--spec-card", str(canon_card),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p_canon.returncode, 2)
            self.assertEqual(json.loads(p_canon.stdout)["status"], "EMPTY_DRAFT_CHECK_MUST_AUDIT_FIRST")

            # 3. Verify 35-method multi-callsite draft PASSES, while >45 (e.g. 55-method dump) triggers MASS_SWEEP_SANITY_CHECK!
            funcs = "\n".join(f"def test_case_{i}():\n    assert {i} == {i}\n" for i in range(60))
            (repo / "tests/test_bulk.py").write_text(funcs, encoding="utf-8")

            d35 = repo / "d35.json"
            d35.write_text(
                json.dumps({"candidates": [{"path": "tests/test_bulk.py", "symbols": [f"test_case_{i}" for i in range(35)], "reason": "r"}]}),
                encoding="utf-8",
            )
            p35 = subprocess.run(
                [sys.executable, str(fv.__file__), "resolve-draft", "--repository", str(repo), "--in-draft", str(d35)],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(p35.stdout)["ok"])

            d55 = repo / "d55.json"
            d55.write_text(
                json.dumps({"candidates": [{"path": "tests/test_bulk.py", "symbols": [f"test_case_{i}" for i in range(55)], "reason": "r"}]}),
                encoding="utf-8",
            )
            p55 = subprocess.run(
                [sys.executable, str(fv.__file__), "resolve-draft", "--repository", str(repo), "--in-draft", str(d55)],
                capture_output=True, text=True,
            )
            self.assertEqual(p55.returncode, 2)
            self.assertEqual(json.loads(p55.stdout)["status"], "MASS_SWEEP_SANITY_CHECK")


if __name__ == "__main__":
    unittest.main()
