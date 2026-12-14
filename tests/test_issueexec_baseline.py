"""Offline unit & anti-leakage tests for Full Zero-Execution `IssueExec (Stage-1)` baseline adapter."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from batch.public_detect import contract as pub_contract
from experiment.openspec_routed.issueexec_baseline import (
    DEFAULT_ISSUEEXEC_PYTHON,
    DEFAULT_ISSUEEXEC_ROOT,
    BaseCommitScopedDomainKnowledgeCollector,
    _decode_responses_body_or_sse_lines,
    _load_issueexec_modules,
    build_static_ast_covered_entities,
    extract_static_testcase_inventory,
    parse_responses_api_output_text,
    sanitize_issueexec_parsed_lines,
)


class TestIssueExecBaseline(unittest.TestCase):
    def test_static_testcase_inventory_matches_contract_and_excludes_fixtures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "mypkg/sub/tests").mkdir(parents=True)
            (repo / "mypkg/sub/tests/test_engine.py").write_text(
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def test_like_fixture():\n"
                "    return 1\n\n"
                "# verify redirect retry header\n"
                "def test_module_func():\n"
                "    assert True\n\n"
                "class TestOuter:\n"
                "    class Inner:\n"
                "        def test_nested_case(self):\n"
                '            """Check nested method docstring."""\n'
                "            assert 1 == 1\n",
                encoding="utf-8",
            )
            inv = extract_static_testcase_inventory(repo)
            names = [x["name"] for x in inv]
            self.assertEqual(
                names,
                [
                    "mypkg/sub/tests/test_engine.py::test_module_func",
                    "mypkg/sub/tests/test_engine.py::TestOuter.Inner.test_nested_case",
                ],
            )
            for rec in inv:
                p_rel, sym = rec["name"].split("::", 1)
                chk = pub_contract.validate(
                    {"candidates": [{"path": p_rel, "symbols": [sym], "reason": "unit check"}]},
                    repo,
                    "testcase-v1",
                )
                self.assertTrue(chk["structure_valid"] and chk["identity_valid"], chk)

    def test_two_hop_static_ast_covered_entities_without_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "pkg").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/core.py").write_text(
                "class CanonicalHeaderMap:\n"
                "    def __init__(self):\n"
                "        pass\n"
                "    def normalize_entry(self, key):\n"
                "        return key.lower()\n",
                encoding="utf-8",
            )
            (repo / "pkg/facade.py").write_text(
                "from pkg.core import CanonicalHeaderMap\n\n"
                "def dispatch_request(headers):\n"
                "    cmap = CanonicalHeaderMap()\n"
                "    return cmap.normalize_entry(headers)\n",
                encoding="utf-8",
            )
            (repo / "tests").mkdir()
            (repo / "tests/test_facade.py").write_text(
                "from pkg.facade import dispatch_request\n\n"
                "def test_header_flow():\n"
                "    assert dispatch_request('X-Key') == 'x-key'\n",
                encoding="utf-8",
            )
            inv = extract_static_testcase_inventory(repo)
            cov = build_static_ast_covered_entities(repo, inv)
            nodes = set(cov["tests/test_facade.py::test_header_flow"]["nodes"])
            # 1-hop (`dispatch_request`) + 2-hop (`CanonicalHeaderMap`, `normalize_entry`) resolved statically!
            self.assertIn("pkg/facade.py::dispatch_request", nodes)
            self.assertIn("pkg/core.py::CanonicalHeaderMap", nodes)
            self.assertIn("pkg/core.py::CanonicalHeaderMap.normalize_entry", nodes)

    def test_temporal_anti_leakage_blocks_commits_after_base_sha(self) -> None:
        if not DEFAULT_ISSUEEXEC_ROOT.is_dir():
            self.skipTest("Local IssueExec clone not present")
        mod_hist, mod_enh = _load_issueexec_modules(DEFAULT_ISSUEEXEC_ROOT)

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)

            (repo / "pkg").mkdir()
            (repo / "tests").mkdir()
            (repo / "pkg/__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg/core.py").write_text(
                "class CanonicalHeaderMap:\n"
                "    def normalize_entry(self, k):\n"
                "        return k.lower()\n",
                encoding="utf-8",
            )
            (repo / "tests/test_core.py").write_text(
                "from pkg.core import CanonicalHeaderMap\n\n"
                "def test_header_lookup():\n"
                "    m = CanonicalHeaderMap()\n"
                "    assert m.normalize_entry('A') == 'a'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-q", "-m", "Support RedirectPolicyWatcher in CanonicalHeaderMap"],
                check=True,
            )

            # Second pre-base co-modification commit (`base_sha`)
            (repo / "pkg/core.py").write_text(
                "class CanonicalHeaderMap:\n"
                "    def normalize_entry(self, k):\n"
                "        return k.strip().lower()\n",
                encoding="utf-8",
            )
            (repo / "tests/test_core.py").write_text(
                "from pkg.core import CanonicalHeaderMap\n\n"
                "def test_header_lookup():\n"
                "    m = CanonicalHeaderMap()\n"
                "    assert m.normalize_entry(' A ') == 'a'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-q", "-m", "Handle header trimming in RedirectPolicyWatcher"],
                check=True,
            )
            base_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()

            # Commit AFTER `base_sha` (on HEAD!) containing a poison future symbol `QuantumLeakageSentinel`
            (repo / "pkg/core.py").write_text(
                "class CanonicalHeaderMap:\n"
                "    def normalize_entry(self, k):\n"
                "        return k.strip().lower()  # QuantumLeakageSentinel\n",
                encoding="utf-8",
            )
            (repo / "tests/test_core.py").write_text(
                "from pkg.core import CanonicalHeaderMap\n\n"
                "def test_header_lookup():\n"
                "    m = CanonicalHeaderMap()\n"
                "    assert m.normalize_entry(' B ') == 'b'\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(
                ["git", "-C", str(repo), "commit", "-q", "-m", "Introduce QuantumLeakageSentinel protocol"],
                check=True,
            )
            future_sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            self.assertNotEqual(base_sha, future_sha)

            inv = extract_static_testcase_inventory(repo)
            cov = build_static_ast_covered_entities(repo, inv)
            collector = BaseCommitScopedDomainKnowledgeCollector(
                git_repo_path=repo,
                base_sha=base_sha,
                mod_hist=mod_hist,
                mod_enh=mod_enh,
            )
            with self.assertRaises(AssertionError):
                collector._assert_ancestor_of_base(future_sha)

            dk_records = collector.collect_tokens_for_tests(
                ["tests/test_core.py::test_header_lookup"],
                cov,
                min_tau=1,
            )
            self.assertEqual(len(dk_records), 1)
            toks = set(dk_records[0]["domain_knowledge_tokens"])
            # Pre-base CamelCase domain tokens extracted:
            self.assertIn("RedirectPolicyWatcher", toks)
            self.assertIn("CanonicalHeaderMap", toks)
            # Post-base future commit tokens strictly absent:
            self.assertNotIn("QuantumLeakageSentinel", toks)
            self.assertFalse(any("quantum" in t.lower() or "sentinel" in t.lower() for t in toks), f"Leaked: {toks}")

    def test_responses_api_parser_and_issueexec_venv_mock_roundtrip(self) -> None:
        sample_resp = {
            "id": "resp_123",
            "status": "completed",
            "output": [
                {"type": "reasoning", "summary": [{"type": "summary_text", "text": "internal thought"}]},
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "```\ntests/test_a.py::test_x\n```"}],
                },
            ],
        }
        self.assertEqual(parse_responses_api_output_text(sample_resp), "```\ntests/test_a.py::test_x\n```")
        sse_stream = [
            b'event: response.created\n',
            b'data: {"type":"response.created","response":{"id":"resp_1","status":"in_progress"}}\n',
            b'\n',
            (f'data: {json.dumps({"type": "response.completed", "response": sample_resp})}\n').encode("utf-8"),
            b'data: [DONE]\n',
        ]
        decoded_sse = _decode_responses_body_or_sse_lines(sse_stream)
        self.assertEqual(parse_responses_api_output_text(decoded_sse), "```\ntests/test_a.py::test_x\n```")
        self.assertEqual(sanitize_issueexec_parsed_lines("```\n```", ["```"]), [])
        self.assertEqual(
            sanitize_issueexec_parsed_lines("```\ntests/test_a.py::test_x\n```", ["tests/test_a.py::test_x"]),
            ["tests/test_a.py::test_x"],
        )
        # Regression test: `status: "incomplete"` MUST fail closed and NEVER return `""`!
        with self.assertRaises(ValueError):
            parse_responses_api_output_text({
                "id": "resp_trunc",
                "status": "incomplete",
                "incomplete_details": {"reason": "max_output_tokens"},
                "output": [{"type": "reasoning", "summary": []}],
            })

        if not DEFAULT_ISSUEEXEC_PYTHON.is_file():
            self.skipTest("IssueExec venv python not present")

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            inv_file = d / "test_functions.json"
            dk_dir = d / "dk"
            dk_dir.mkdir()
            tid = "demo__repo__pr1"
            inv_file.write_text(
                json.dumps([
                    {
                        "name": f"tests/test_mod.py::test_case_{i}",
                        "code": f"def test_case_{i}():\n    assert fn({i})\n",
                        "comments": "",
                        "docstring": (
                            "Validate redirect policy header handling"
                            if i <= 3
                            else "Check unrelated database connection pool metric"
                        ),
                        "line_number": 10 * i,
                        "file_path": "tests/test_mod.py",
                        "class_name": None,
                        "method_name": f"test_case_{i}",
                    }
                    for i in range(1, 15)
                ]),
                encoding="utf-8",
            )
            (dk_dir / f"{tid}.json").write_text(
                json.dumps([
                    {"test_func": "tests/test_mod.py::test_case_1", "domain_knowledge_tokens": ["canonical", "watcher"]}
                ]),
                encoding="utf-8",
            )
            cmd = [
                str(DEFAULT_ISSUEEXEC_PYTHON),
                "-c",
                (
                    "import json, sys; "
                    "from pathlib import Path; "
                    f"sys.path.insert(0, {str(ROOT)!r}); "
                    "from experiment.openspec_routed.issueexec_baseline import ("
                    "_install_issueexec_runtime_shims, _patch_issueexec_offline_tokenizer); "
                    f"_install_issueexec_runtime_shims(Path({str(DEFAULT_ISSUEEXEC_ROOT)!r})); "
                    "_patch_issueexec_offline_tokenizer(); "
                    "from issueexec.localizer import RelatedTestRetriever; "
                    "from issueexec.utils.utils import setup_logger; "
                    "logger = setup_logger(sys.argv[4]); "
                    "r = RelatedTestRetriever(sys.argv[1], {}, 'Fix redirect policy header bug', "
                    "'gpt-4o-2024-05-13', 'openai', logger, test_functions_path=sys.argv[2], "
                    "expand_query=False, domain_knowledge_path=sys.argv[3], use_online_domain_knowledge=False); "
                    "found, meta, traj = r.localize(top_n=5, mock=True); "
                    "print(json.dumps({'count': len(r.test_functions), 'has_related_concepts': 'Related Concepts: canonical, watcher' in traj['prompt']}))"
                ),
                tid,
                str(inv_file),
                str(dk_dir),
                str(d / "probe.log"),
            ]
            proc = subprocess.run(cmd, check=True, capture_output=True, text=True)
            out = json.loads([ln for ln in proc.stdout.splitlines() if ln.startswith("{")][-1])
            self.assertEqual(out["count"], 10)
            self.assertTrue(out["has_related_concepts"])


if __name__ == "__main__":
    unittest.main()
