"""Synthetic regression & engineering verification tests for OpenSpec-Routed v4.6 (Rev-2)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
PUBLIC_DETECT = BENCH / "batch/public_detect"
PUBLIC_FV = BENCH / "batch/public_fv"
FV_CLI = PUBLIC_FV / "fv.py"
DECISIONS_CLI = PUBLIC_DETECT / "decisions.py"
SHELL_ENV = PUBLIC_DETECT / "shell-env.sh"

if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(BENCH) not in sys.path:
    sys.path.insert(0, str(BENCH))
if str(PUBLIC_DETECT) not in sys.path:
    sys.path.insert(0, str(PUBLIC_DETECT))
if str(PUBLIC_FV) not in sys.path:
    sys.path.insert(0, str(PUBLIC_FV))

from batch.public_detect import contract as pub_contract
from batch.public_detect import decisions as pub_decisions
from batch.public_detect import probe as pub_probe
import clause_card_v46
from experiment.openspec_routed import multirepo_runner, openspec_v46_overlay


def _valid_decision_rec(
    tid: str,
    *,
    state: str = "selected",
    edit_scope: str = "method_content",
    req: str = "C1 update contract",
    ref: str = "tests/test_mod.py:10",
) -> dict:
    return {
        "id": tid,
        "task_requirement": req,
        "state": state,
        "edit_scope": edit_scope,
        "method_edit_reason": "method body requires direct update for C1",
        "support": ["calls changed target directly"] if state == "selected" else [],
        "against": ["helper handles change without test body edit"] if state == "excluded" else [],
        "unknowns": [],
        "exposure": {"stage": "source_expanded", "refs": [ref]},
    }


class OpenSpecV46SyntheticRegressionTests(unittest.TestCase):
    def test_case1_twelfth_method_in_file_not_lost_by_top10_sibling_cap(self) -> None:
        """Case 1: Target caller at position #12 in a single test file is preserved in v46b & show-card."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/parser.py").write_text(
                "def parse_value(text, mode='safe'):\n    return text\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            test_lines = ["from pkg.parser import parse_value\n\n"]
            for i in range(1, 12):
                test_lines.append(
                    f"def test_a_decoy_{i:02d}():\n"
                    f"    # lexical mention of parser mode safe {i}\n"
                    f"    assert 'parser_mode_{i}' != ''\n\n"
                )
            test_lines.append(
                "def test_z_twelfth_direct_caller():\n"
                "    out = parse_value('hello', mode='fast')\n"
                "    assert out == 'hello'\n"
            )
            (repo / "tests/test_parser.py").write_text("".join(test_lines), encoding="utf-8")
            card_p = repo / "card.json"

            proc = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/parser.py::parse_value",
                    "--anchors", "parser,mode,safe",
                    "--out-card", str(card_p),
                ],
                check=True, capture_output=True, text=True,
            )
            view = json.loads(proc.stdout)
            saved = json.loads(card_p.read_text(encoding="utf-8"))
            self.assertEqual(view["schema"], "spec-card-v4.6-b")
            self.assertNotIn("must_audit_candidates", view)
            c1_ids = [c["id"] for c in saved["clauses"][0]["strong_candidates"]]
            self.assertIn("tests/test_parser.py::test_z_twelfth_direct_caller", c1_ids)

            # Verify show-card pagination cursor retrieval
            sc_proc = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "show-card",
                    "--card", str(card_p),
                    "--cursor", "C1:offset=0",
                    "--limit", "5",
                ],
                check=True, capture_output=True, text=True,
            )
            sc_doc = json.loads(sc_proc.stdout)
            self.assertTrue(sc_doc["ok"])
            self.assertIn(
                "tests/test_parser.py::test_z_twelfth_direct_caller",
                [it["id"] for it in sc_doc["items"]],
            )

    def test_case2_twelve_weak_hits_and_stem_score_inversion_do_not_hide_direct_caller(self) -> None:
        """Case 2: 12 weak lexical/marker decoys across >8 files + stem score fix preserve direct caller."""
        scores = [(48, "tests/test_engine_z.py"), (2, "tests/test_engine_a.py"), (12, "tests/test_engine_z.py")]
        score_map = clause_card_v46.build_anchor_score_map(scores)
        self.assertEqual(score_map["tests/test_engine_z.py"], 48)
        self.assertEqual(score_map["tests/test_engine_a.py"], 2)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/engine.py").write_text(
                "class Engine:\n    def dispatch_job(self, payload, retries=3):\n        return payload\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            for i in range(12):
                (repo / f"tests/test_engine_decoy_{i:02d}.py").write_text(
                    "import pytest\n\n"
                    f"@pytest.mark.skipif(False, reason='engine retries {i}')\n"
                    f"def test_weak_engine_{i:02d}():\n"
                    f"    assert 'engine_retries' != '{i}'\n",
                    encoding="utf-8",
                )
            (repo / "tests/test_zzz_real_caller.py").write_text(
                "from pkg.engine import Engine\n\n"
                "def test_real_dispatch_caller():\n"
                "    eng = Engine()\n"
                "    assert eng.dispatch_job('work', retries=5) == 'work'\n",
                encoding="utf-8",
            )
            card_p = repo / "card_b.json"
            proc = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/engine.py::Engine.dispatch_job",
                    "--anchors", "engine,retries",
                    "--out-card", str(card_p),
                ],
                check=True, capture_output=True, text=True,
            )
            view = json.loads(proc.stdout)
            cl = view["clauses"][0]
            strong_ids = [c["id"] for c in cl["strong_candidates"]]
            self.assertIn("tests/test_zzz_real_caller.py::test_real_dispatch_caller", strong_ids)
            self.assertEqual(cl["strong_candidates"][0]["target_alignment"], "RESOLVED")
            self.assertGreaterEqual(sum(cl["weak_hits"].values()), 10)

            # Weak hits can still be expanded on demand
            weak_kind = next(iter(cl["weak_hits"].keys()))
            w_proc = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "show-card",
                    "--card", str(card_p),
                    "--clause", "C1",
                    "--expand-weak", weak_kind,
                ],
                check=True, capture_output=True, text=True,
            )
            w_doc = json.loads(w_proc.stdout)
            self.assertTrue(w_doc["ok"])
            self.assertGreaterEqual(w_doc["total"], 1)

    def test_case3_per_callsite_3field_parameter_binding_and_ambiguous_receiver(self) -> None:
        """Case 3: Positional args, same-as-default positional args, **opts unpacking, and AMBIGUOUS receiver."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/ops.py").write_text(
                "def parse_value(text, mode='safe'):\n    return text\n\n"
                "class Alpha:\n    def execute(self, x, strict=False):\n        return x\n\n"
                "class Beta:\n    def execute(self, x):\n        return x\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests/test_ops.py").write_text(
                "from pkg.ops import Alpha, Beta, parse_value\n\n"
                "def test_positional_nondefault():\n"
                "    assert parse_value('abc', 'fast') == 'abc'\n\n"
                "def test_positional_same_as_old_default():\n"
                "    assert parse_value('abc', 'safe') == 'abc'\n\n"
                "def test_true_omitted_default_with_unrelated_kw():\n"
                "    meta = dict(unrelated_kw=1)\n"
                "    assert meta and parse_value('abc') == 'abc'\n\n"
                "def test_unpacked_opts():\n"
                "    opts = {'mode': 'fast'}\n"
                "    assert parse_value('abc', **opts) == 'abc'\n\n"
                "def test_ambiguous_receiver(unknown_fixture_obj):\n"
                "    assert unknown_fixture_obj.execute(42) == 42\n",
                encoding="utf-8",
            )
            card_p = repo / "card.json"
            subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/ops.py::parse_value,pkg/ops.py::Alpha.execute,pkg/ops.py::Beta.execute",
                    "--out-card", str(card_p),
                ],
                check=True, capture_output=True, text=True,
            )
            saved = json.loads(card_p.read_text(encoding="utf-8"))
            c1_by_id = {c["id"]: c for c in saved["clauses"][0]["strong_candidates"]}
            c2_by_id = {c["id"]: c for c in saved["clauses"][1]["strong_candidates"]}

            pos_nd = c1_by_id["tests/test_ops.py::test_positional_nondefault"]
            self.assertEqual(pos_nd["target_alignment"], "RESOLVED")
            self.assertEqual(pos_nd["caller_role"], "RESOLVED_TARGET_CALLER_NONDEFAULT_ARGS")
            self.assertEqual(pos_nd["argument_binding"]["params"]["mode"], "EXPLICIT_POSITIONAL:NON_DEFAULT")

            pos_eq = c1_by_id["tests/test_ops.py::test_positional_same_as_old_default"]
            self.assertEqual(pos_eq["caller_role"], "RESOLVED_TARGET_CALLER_EXPLICIT_ARGS")
            self.assertNotEqual(pos_eq["caller_role"], "CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B")

            omitted = c1_by_id["tests/test_ops.py::test_true_omitted_default_with_unrelated_kw"]
            self.assertEqual(omitted["caller_role"], "CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B")
            self.assertEqual(omitted["argument_binding"]["params"]["mode"], "OMITTED_DEFAULT")

            unpacked = c1_by_id["tests/test_ops.py::test_unpacked_opts"]
            self.assertEqual(unpacked["argument_binding"]["mode"], "UNPACKED_RESOLVED")
            self.assertEqual(unpacked["caller_role"], "RESOLVED_TARGET_CALLER_NONDEFAULT_ARGS")

            ambig = c2_by_id["tests/test_ops.py::test_ambiguous_receiver"]
            self.assertEqual(ambig["target_alignment"], "AMBIGUOUS")
            self.assertEqual(ambig["argument_binding"]["mode"], "UNKNOWN")
            self.assertEqual(ambig["caller_role"], "AMBIGUOUS_TARGET_CALLER__INSPECT_SOURCE")

    def test_case4_target_plus_trigger_without_expected_assertion_yields_expansion_gap(self) -> None:
        """Case 4: Existing test calling Target+Trigger without asserting Expected -> EXPANSION_GAP (Mode-B)."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/runner.py").write_text(
                "def get_crawler():\n    return object()\n\n"
                "class CrawlerRunner:\n"
                "    def __init__(self, settings=None):\n        self.settings = settings or {}\n"
                "    def crawl(self, crawler_or_spider):\n        return 200\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            # Step 4a: Only constructor test exists -> DISCOVERY_GAP
            (repo / "tests/test_crawl.py").write_text(
                "from pkg.runner import CrawlerRunner\n\n"
                "def test_runner_init_only():\n"
                "    r = CrawlerRunner({'A': 1})\n"
                "    assert r.settings['A'] == 1\n",
                encoding="utf-8",
            )
            c_disc = repo / "disc.json"
            subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/runner.py::CrawlerRunner.crawl",
                    "--triggers", "get_crawler,crawler",
                    "--expected-terms", "settings",
                    "--out-card", str(c_disc),
                ],
                check=True, capture_output=True, text=True,
            )
            d_disc = json.loads(c_disc.read_text(encoding="utf-8"))
            self.assertEqual(d_disc["clauses"][0]["clause_gap_type"], "DISCOVERY_GAP")

            # Step 4b: Add behavior test executing runner.crawl(crawler) but asserting only HTTP 200 -> EXPANSION_GAP
            (repo / "tests/test_crawl.py").write_text(
                "from pkg.runner import CrawlerRunner, get_crawler\n\n"
                "def test_runner_accepts_precreated_crawler():\n"
                "    crawler = get_crawler()\n"
                "    runner = CrawlerRunner()\n"
                "    status = runner.crawl(crawler)\n"
                "    assert status == 200\n",
                encoding="utf-8",
            )
            c_exp = repo / "exp.json"
            subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/runner.py::CrawlerRunner.crawl",
                    "--triggers", "get_crawler,crawler",
                    "--expected-terms", "settings",
                    "--out-card", str(c_exp),
                ],
                check=True, capture_output=True, text=True,
            )
            d_exp = json.loads(c_exp.read_text(encoding="utf-8"))
            cl0 = d_exp["clauses"][0]
            self.assertEqual(cl0["clause_gap_type"], "EXPANSION_GAP")
            top = cl0["strong_candidates"][0]
            self.assertEqual(top["id"], "tests/test_crawl.py::test_runner_accepts_precreated_crawler")
            self.assertEqual(top["target_alignment"], "RESOLVED")
            self.assertIn(top["trigger_alignment"], ("FULL", "PARTIAL"))
            self.assertEqual(top["expected_alignment"], "NOT_ASSERTED")
            self.assertIn("MISSING_EXPECTED_ASSERTION", top["candidate_gaps"])

    def test_case5_nonempty_draft_blocks_on_unreviewed_second_clause_and_strips_metadata(self) -> None:
        """Case 5: Non-empty draft selecting C1 still blocks if C2 is NOT_REVIEWED, then passes cleanly."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/api.py").write_text(
                "def validate_arg(x):\n    return x\n\n"
                "def emit_notice(x):\n    return x\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests/test_api.py").write_text(
                "from pkg.api import validate_arg\n\n"
                "def test_validate():\n"
                "    assert validate_arg(1) == 1\n",
                encoding="utf-8",
            )
            card_p = repo / "card.json"
            subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/api.py::validate_arg,pkg/api.py::emit_notice",
                    "--out-card", str(card_p),
                ],
                check=True, capture_output=True, text=True,
            )
            in_draft = repo / "draft.json"
            out_draft = repo / "resolved.json"
            in_draft.write_text(
                json.dumps({
                    "candidates": [{"path": "tests/test_api.py", "symbols": ["test_validate"], "reason": "C1"}],
                    "clause_reviews": {"C1": "SELECTED"},
                }),
                encoding="utf-8",
            )
            blocked = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "resolve-draft",
                    "--repository", str(repo),
                    "--in-draft", str(in_draft),
                    "--spec-card", str(card_p),
                    "--out-draft", str(out_draft),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(blocked.returncode, 2)
            b_doc = json.loads(blocked.stdout)
            self.assertEqual(b_doc["status"], "UNREVIEWED_REQUIREMENT_CLAUSES")
            self.assertEqual([c["clause"] for c in b_doc["not_reviewed_clauses"]], ["C2"])

            in_draft.write_text(
                json.dumps({
                    "candidates": [{"path": "tests/test_api.py", "symbols": ["test_validate"], "reason": "C1"}],
                    "clause_reviews": {"C1": "SELECTED", "C2": "NO_METHOD_EDIT"},
                }),
                encoding="utf-8",
            )
            passed = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "resolve-draft",
                    "--repository", str(repo),
                    "--in-draft", str(in_draft),
                    "--spec-card", str(card_p),
                    "--out-draft", str(out_draft),
                ],
                check=True, capture_output=True, text=True,
            )
            p_doc = json.loads(passed.stdout)
            self.assertTrue(p_doc["ok"])
            resolved_doc = json.loads(out_draft.read_text(encoding="utf-8"))
            self.assertNotIn("clause_reviews", resolved_doc)
            v_chk = pub_contract.validate(resolved_doc, repo, "testcase-v1")
            self.assertTrue(v_chk["structure_valid"] and v_chk["identity_valid"])

    def test_case6_homologous_peer_modules_and_shared_helper_boundary(self) -> None:
        """Case 6: Tier-1 shared base+hook peers separated from directory-only siblings; helper_only excluded."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            mw = repo / "pkg/middlewares"
            mw.mkdir(parents=True)
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (mw / "__init__.py").write_text("", encoding="utf-8")
            (mw / "base.py").write_text(
                "class BaseMiddleware:\n    def process_output(self, res):\n        return res\n",
                encoding="utf-8",
            )
            (mw / "depth.py").write_text(
                "from .base import BaseMiddleware\nclass DepthMiddleware(BaseMiddleware):\n"
                "    def process_output(self, res):\n        return res\n",
                encoding="utf-8",
            )
            (mw / "urllength.py").write_text(
                "from .base import BaseMiddleware\nclass UrlLengthMiddleware(BaseMiddleware):\n"
                "    def process_output(self, res):\n        return res\n",
                encoding="utf-8",
            )
            (mw / "misc_constants.py").write_text("DEFAULT_LIMIT = 100\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests/test_mw.py").write_text(
                "def _shared_helper():\n    return True\n\n"
                "def test_caller_via_helper():\n    assert _shared_helper()\n",
                encoding="utf-8",
            )

            peers = clause_card_v46.detect_homologous_peer_modules(
                repo, ["pkg/middlewares/base.py::BaseMiddleware.process_output"]
            )
            self.assertIsNotNone(peers)
            tier1_mods = {m["module"] for m in peers["tier1_shared_base_and_hook_override"]}
            self.assertEqual(tier1_mods, {"pkg/middlewares/depth.py", "pkg/middlewares/urllength.py"})
            self.assertEqual(peers["tier3_weak_same_dir_only_count"], 1)

            # Shared helper boundary: helper_only valid for excluded, rejected for selected
            plan_dir = repo / "planning"
            plan_dir.mkdir()
            res_ok = pub_decisions.save_batch(
                plan_dir,
                [_valid_decision_rec("tests/test_mw.py::test_caller_via_helper", state="excluded", edit_scope="helper_only", ref="tests/test_mw.py:4")],
                repository=repo,
            )
            self.assertEqual(res_ok["status"], "ok")
            res_bad = pub_decisions.save_batch(
                plan_dir,
                [_valid_decision_rec("tests/test_mw.py::test_caller_via_helper", state="selected", edit_scope="helper_only", ref="tests/test_mw.py:4")],
                repository=repo,
            )
            self.assertEqual(res_bad["status"], "failed")

    def test_case7_legitimate_empty_prediction_passes_after_clause_review_without_padding(self) -> None:
        """Case 7: Empty [] prediction is accepted cleanly when all clauses reach NO_METHOD_EDIT / UNRESOLVED_AFTER_REVIEW."""
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/core.py").write_text("def compute(x):\n    return x + 1\n", encoding="utf-8")
            (repo / "tests").mkdir()
            (repo / "tests/test_core.py").write_text(
                "from pkg.core import compute\n\ndef test_compute():\n    assert compute(1) == 2\n",
                encoding="utf-8",
            )
            card_p = repo / "card.json"
            subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--card-mode", "v46b",
                    "--repository", str(repo),
                    "--prod-symbols", "pkg/core.py::compute",
                    "--out-card", str(card_p),
                ],
                check=True, capture_output=True, text=True,
            )
            in_draft = repo / "empty_draft.json"
            out_draft = repo / "resolved_empty.json"
            in_draft.write_text(
                json.dumps({
                    "candidates": [],
                    "clause_reviews": {"C1": "NO_METHOD_EDIT"},
                }),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "resolve-draft",
                    "--repository", str(repo),
                    "--in-draft", str(in_draft),
                    "--spec-card", str(card_p),
                    "--out-draft", str(out_draft),
                ],
                check=True, capture_output=True, text=True,
            )
            doc = json.loads(proc.stdout)
            self.assertTrue(doc["ok"])
            self.assertEqual(doc["selected_count"], 0)
            self.assertEqual(json.loads(out_draft.read_text(encoding="utf-8")), {"candidates": []})


class OpenSpecV46EngineeringTests(unittest.TestCase):
    def test_git_shell_guard_preserves_probe_version_and_blocks_piped_git_grep(self) -> None:
        env = dict(os.environ, BASH_ENV=str(SHELL_ENV), SDD_NO_GIT_INDEX="1", SDD_AGENT_NO_TESTS="1")
        gv = subprocess.run(["/bin/bash", "-lc", "git --version"], env=env, capture_output=True, text=True)
        self.assertEqual(gv.returncode, 0)
        self.assertIn("git version", gv.stdout.lower())

        gg = subprocess.run(["/bin/bash", "-lc", "git grep foo | head -5"], env=env, capture_output=True, text=True)
        self.assertEqual(gg.stdout, "")
        self.assertIn("no usable git index", gg.stderr.lower())

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(os.environ, {"SDD_NO_GIT_INDEX": "1"}):
                pr = pub_probe.probe("openspec", tmp)
                self.assertIn("no git index", pr["fallback"].lower())
                git_chk = next(c for c in pr["checks"] if c["tool"] == "git")
                self.assertEqual(git_chk["returncode"], 0)

    def test_save_batch_single_atomic_write_partial_status_and_prepublish_selected_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            plan_dir = Path(tmp) / "planning"
            (repo / "tests").mkdir(parents=True)
            plan_dir.mkdir(parents=True)
            funcs = "\n".join(f"def test_fn_{i}():\n    assert {i} >= 0\n" for i in range(5))
            (repo / "tests/test_mod.py").write_text(funcs, encoding="utf-8")

            batch5 = [_valid_decision_rec(f"tests/test_mod.py::test_fn_{i}") for i in range(5)]
            orig_atomic = pub_decisions.contract.atomic_json
            with mock.patch.object(pub_decisions.contract, "atomic_json", side_effect=orig_atomic) as spy:
                res = pub_decisions.save_batch(plan_dir, batch5, repository=repo)
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["saved_count"], 5)
                self.assertEqual(spy.call_count, 1, "save_batch must write to disk at most ONCE per batch!")

            # Partial batch: 1 valid + 1 nonexistent method
            mixed = [
                _valid_decision_rec("tests/test_mod.py::test_fn_0", req="C1 updated"),
                _valid_decision_rec("tests/test_mod.py::test_nonexistent"),
            ]
            p_proc = subprocess.run(
                [sys.executable, str(DECISIONS_CLI), "save-batch", "--directory", str(plan_dir), "--repository", str(repo)],
                input=json.dumps(mixed),
                capture_output=True, text=True,
            )
            self.assertEqual(p_proc.returncode, 1)
            p_doc = json.loads(p_proc.stdout)
            self.assertEqual(p_doc["status"], "partial")
            self.assertEqual(p_doc["saved_count"], 1)
            self.assertEqual(len(p_doc["failed"]), 1)

            # Pre-publish check in resolve-draft blocks if a selected test in draft.json wasn't recorded in decisions
            (repo / "tests/test_unlogged.py").write_text("def test_unlogged():\n    assert True\n", encoding="utf-8")
            in_d = Path(tmp) / "draft.json"
            out_d = Path(tmp) / "resolved.json"
            in_d.write_text(
                json.dumps({"candidates": [{"path": "tests/test_unlogged.py", "symbols": ["test_unlogged"], "reason": "r"}]}),
                encoding="utf-8",
            )
            rd_block = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "resolve-draft",
                    "--repository", str(repo),
                    "--in-draft", str(in_d),
                    "--out-draft", str(out_d),
                    "--decisions-dir", str(plan_dir),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(rd_block.returncode, 2)
            self.assertEqual(json.loads(rd_block.stdout)["status"], "UNRECORDED_SELECTED_DECISIONS")

    def test_v46_prompts_and_six_entrypoints_remove_fixed_q3b_and_git_grep(self) -> None:
        for spec_v, arm in (("v4.6a", "A"), ("v4.6b", "B")):
            p_txt = multirepo_runner.build_effective_prompt(fv_enabled=True, with_ti=True, spec_version=spec_v)
            self.assertNotIn("Use git grep", p_txt)
            self.assertIn("NO usable Git index", p_txt)
            self.assertIn("decisions.py save-batch", p_txt)

            cfg = openspec_v46_overlay.render_openspec_v46_config_yaml(ablation=arm, fv_tools=True)
            sk = openspec_v46_overlay.render_openspec_v46_propose_skill_md(ablation=arm, fv_tools=True)
            sc = openspec_v46_overlay.render_v46_detect_driven_schema_files(ablation=arm)
            self.assertLessEqual(len(cfg.encode("utf-8")), 8200)
            for blob in (p_txt, cfg, sk, *sc.values()):
                self.assertNotIn("preserved default-argument frame", blob.lower())
                self.assertNotIn("preserved default-argument behavior", blob.lower())

        # Strict zero-repository-literal invariant across v4.6 code & overlays
        banned_repos = (
            "scrapy", "django", "pandas", "sklearn", "scikit-learn",
            "ansible", "matplotlib", "requests", "fastapi", "networkx",
        )
        for py_path in (
            PUBLIC_FV / "clause_card_v46.py",
            ROOT / "experiment/openspec_routed/openspec_v46_overlay.py",
        ):
            src_low = py_path.read_text(encoding="utf-8").lower()
            for rname in banned_repos:
                self.assertNotIn(rname, src_low, f"Repository literal {rname!r} leaked into {py_path.name}!")


if __name__ == "__main__":
    unittest.main()
