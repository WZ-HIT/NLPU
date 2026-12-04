"""Tests for bundle building, SHA-256 sealing, standalone bounded reader, caching, and CLI."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest

from ti_toolkit.bundle import build_bundle, validate_bundle
from ti_toolkit.caching import build_bases_parallel, build_or_load_base_corpus
from ti_toolkit.cli import main as cli_main
from ti_toolkit.reader import paginate_bounded


def _create_repo(root: Path) -> Path:
    (root / "src" / "demo").mkdir(parents=True)
    (root / "src" / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "demo" / "engine.py").write_text(
        textwrap.dedent(
            """\
            def run_job(timeout: int = 30, retries: int = 2) -> str:
                return f"ok:{timeout}:{retries}"
            """
        ),
        encoding="utf-8",
    )
    (root / "tests").mkdir(parents=True)
    # Include a large comment/literal block so one test exercises bounded fragment paging.
    long_literal = "x" * 3200
    (root / "tests" / "test_engine.py").write_text(
        textwrap.dedent(
            f"""\
            from demo.engine import run_job

            class TestEngine:
                def test_timeout_behavior(self):
                    result = run_job(timeout=15)
                    assert result.startswith("ok:15")

                def test_large_payload(self):
                    payload = "{long_literal}"
                    result = run_job(retries=5)
                    assert len(payload) > 100 and result.endswith(":5")
            """
        ),
        encoding="utf-8",
    )
    return root


class TestBundleReaderAndCLI(unittest.TestCase):
    def test_fast10_and_full18_bundles_and_standalone_reader(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _create_repo(tmp_path / "repo")

            # 1. Build fast10 bundle
            b_fast = tmp_path / "bundle-fast10"
            info_fast = build_bundle(repo, b_fast, mode="fast10", weights="b2_unified_4repo")
            self.assertEqual(info_fast["test_count"], 2)
            validate_bundle(b_fast)

            # 2. Build full18 bundle with JSONL export
            b_full = tmp_path / "bundle-full18"
            info_full = build_bundle(
                repo, b_full, mode="full18", weights="g_four_repo_recall100", write_jsonl=True
            )
            self.assertEqual(info_full["test_count"], 2)
            self.assertTrue((b_full / "all-ti.jsonl").is_file())
            validate_bundle(b_full)

            # 3. Run the bundle's standalone read.py with EMPTY PYTHONPATH (true zero coupling!)
            def run_reader(bundle: Path, *args: str) -> dict:
                proc = subprocess.run(
                    [sys.executable, str(bundle / "read.py"), *args],
                    capture_output=True,
                    text=True,
                    env={"PATH": ""},
                    check=True,
                )
                return json.loads(proc.stdout)

            # Compact search + cursor pagination
            res = run_reader(b_full, "search", "--query", "run_job", "--limit", "1", "--bounded")
            self.assertEqual(res["matched_test_count"], 2)
            self.assertEqual(len(res["items"]), 1)
            self.assertIsNotNone(res["next_cursor"])
            self.assertIn("snippet", res["items"][0])

            res_p2 = run_reader(
                b_full, "search", "--query", "run_job", "--limit", "1", "--cursor", res["next_cursor"]
            )
            self.assertEqual(len(res_p2["items"]), 1)
            self.assertNotEqual(res_p2["items"][0]["identity"], res["items"][0]["identity"])
            self.assertIsNone(res_p2["next_cursor"])

            # Stale cursor rejection when query changes
            stale = subprocess.run(
                [
                    sys.executable,
                    str(b_full / "read.py"),
                    "search",
                    "--query",
                    "timeout",
                    "--cursor",
                    res["next_cursor"],
                ],
                capture_output=True,
                text=True,
                env={"PATH": ""},
            )
            self.assertEqual(stale.returncode, 1)
            self.assertIn("STALE_OR_INVALID_CURSOR", stale.stdout)

            # Query-time weight preset override without rebuilding SQLite
            res_uniform = run_reader(b_full, "search", "--query", "timeout", "--preset", "uniform")
            res_b0 = run_reader(b_full, "search", "--query", "timeout", "--preset", "b0_manual")
            self.assertNotEqual(res_uniform["items"][0]["score"], res_b0["items"][0]["score"])

            # Logical Page 1 + Page 2 reconstructs the exact full record
            tid = "tests/test_engine.py::TestEngine.test_timeout_behavior"
            page1 = run_reader(b_full, "show", tid, "--page", "1")
            page2 = run_reader(b_full, "show", tid, "--page", "2")
            full_rec = run_reader(b_full, "show", tid, "--full")
            self.assertEqual(set(page1) & set(page2), set())
            self.assertEqual({**page1, **page2}, full_rec)

            # Menu & JSON Pointer single-field lookup
            menu = run_reader(b_full, "menu", tid)
            self.assertEqual(menu["test"], tid)
            self.assertIn("facts.calls", menu["test_intention"]["page1"])
            self.assertIn("inputs", menu["test_intention"]["page2"])

            matched = run_reader(b_full, "match", tid, "--ref", "/facts/calls")
            self.assertEqual(matched["value"], full_rec["facts"]["calls"])

            # Verified source reading
            src = run_reader(b_full, "source", tid, "--repository", str(repo))
            self.assertTrue(any("def test_timeout_behavior" in row["source"] for row in src["items"]))

            # Tampering detection on bundle validation
            (b_fast / "README.md").write_text("tampered", encoding="utf-8")
            with self.assertRaises(ValueError):
                validate_bundle(b_fast)

    def test_bounded_fragment_pagination_reassembles_large_record_without_loss(self) -> None:
        huge_record = {"id": "big", "payload": "A" * 5000}
        first_page = paginate_bounded([huge_record], offset=0, limit=50, max_bytes=4096)
        self.assertTrue(all(item.get("format") == "json-text-fragment" for item in first_page["items"]))

        fragments = list(first_page["items"])
        next_off = first_page["next_offset"]
        while next_off is not None:
            nxt = paginate_bounded([huge_record], offset=next_off, limit=50, max_bytes=4096)
            fragments.extend(nxt["items"])
            next_off = nxt["next_offset"]

        reassembled = json.loads("".join(f["text"] for f in fragments))
        self.assertEqual(reassembled, huge_record)

    def test_base_corpus_caching_and_parallel_builder(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _create_repo(tmp_path / "repo")
            cache_dir = tmp_path / "cache"

            first = build_or_load_base_corpus(repo, "org/demo", "a" * 40, cache_dir, mode="fast10")
            self.assertFalse(first["cache_hit"])
            self.assertEqual(first["tests"], 2)

            second = build_or_load_base_corpus(repo, "org/demo", "a" * 40, cache_dir, mode="fast10")
            self.assertTrue(second["cache_hit"])
            self.assertEqual(first["sha256"], second["sha256"])

            batch = build_bases_parallel(
                [
                    {"repository": repo, "repo_name": "org/demo", "base_sha": "a" * 40, "cache_dir": cache_dir},
                    {"repository": repo, "repo_name": "org/demo", "base_sha": "b" * 40, "cache_dir": cache_dir},
                ],
                max_workers=2,
            )
            self.assertEqual(len(batch), 2)
            self.assertTrue(batch[0]["cache_hit"])
            self.assertFalse(batch[1]["cache_hit"])

    def test_cli_end_to_end_build_fit_joint_and_fit_recall(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _create_repo(tmp_path / "repo")
            tasks_file = tmp_path / "tasks.json"
            tasks_file.write_text(
                json.dumps(
                    [
                        {
                            "task_id": "org__demo__pr1",
                            "repo": "org/demo",
                            "base_sha": "1" * 40,
                            "repository": str(repo),
                            "title": "Update timeout behavior in run_job",
                            "body": "Ensure timeout=15 returns ok:15",
                            "gold_testcases": [
                                "tests/test_engine.py::TestEngine.test_timeout_behavior"
                            ],
                        },
                        {
                            "task_id": "org__demo__pr2",
                            "repo": "org/demo",
                            "base_sha": "2" * 40,
                            "repository": str(repo),
                            "title": "Adjust retries handling in run_job",
                            "body": "Verify large payload retries=5 behavior",
                            "gold_testcases": [
                                "tests/test_engine.py::TestEngine.test_large_payload"
                            ],
                        },
                    ]
                ),
                encoding="utf-8",
            )

            cache_dir = tmp_path / "fit-cache"
            joint_out = tmp_path / "joint.json"
            recall_out = tmp_path / "recall.json"
            bundle_out = tmp_path / "bundle-custom"

            self.assertEqual(
                cli_main(
                    [
                        "fit-joint",
                        "--tasks",
                        str(tasks_file),
                        "--cache-dir",
                        str(cache_dir),
                        "--output",
                        str(joint_out),
                        "--restarts",
                        "2",
                        "--sweeps",
                        "2",
                    ]
                ),
                0,
            )
            self.assertEqual(
                cli_main(
                    [
                        "fit-recall",
                        "--tasks",
                        str(tasks_file),
                        "--cache-dir",
                        str(cache_dir),
                        "--output",
                        str(recall_out),
                    ]
                ),
                0,
            )
            joint_payload = json.loads(joint_out.read_text(encoding="utf-8"))
            recall_payload = json.loads(recall_out.read_text(encoding="utf-8"))
            self.assertEqual(len(joint_payload["weights"]), 10)
            self.assertEqual(len(recall_payload["primary_pr_macro_weights"]), 10)

            # Plug the newly fitted weights file directly into `build`
            self.assertEqual(
                cli_main(
                    [
                        "build",
                        "--repository",
                        str(repo),
                        "--output",
                        str(bundle_out),
                        "--mode",
                        "fast10",
                        "--weights-file",
                        str(joint_out),
                    ]
                ),
                0,
            )
            self.assertEqual(cli_main(["validate", str(bundle_out)]), 0)


if __name__ == "__main__":
    unittest.main()
