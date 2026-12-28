"""Offline unit and integration tests for `tools/exp_tracker` (stdlib unittest & pytest compatible)."""

from __future__ import annotations

from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from tools.exp_tracker.cli import main as cli_main
from tools.exp_tracker.rewriter import (
    check_numeric_consistency,
    decompose_and_rewrite_markdown,
    rewrite_experiment_card,
    synthesize_node_summary,
)
from tools.exp_tracker.scanner import (
    adopt_inbox_item,
    adopt_inbox_items_batch,
    ignore_inbox_item,
    ignore_inbox_items_batch,
    scan_latest_progress,
)
from tools.exp_tracker.schema import validate_project
from tools.exp_tracker.seed_data import ensure_seeded
from tools.exp_tracker.server import create_http_handler
from tools.exp_tracker.storage import REPO_ROOT, TrackerStorage, read_safe_artifact


class ExpTrackerTest(unittest.TestCase):
    def test_fallback_seed_and_project_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = TrackerStorage(Path(tmp) / "tracker-db")
            info = ensure_seeded(storage, allow_global_bundle=False)
            self.assertEqual(info["seeded_projects"], ["nlpu-localization"])

            proj = storage.load_project("nlpu-localization")
            self.assertEqual(validate_project(proj), [])
            self.assertGreaterEqual(len(proj["nodes"]), 3)
            self.assertGreaterEqual(len(proj["experiments"]), 1)
            self.assertGreaterEqual(len(storage.load_glossary()), 5)

            broken = json.loads(json.dumps(proj))
            broken["nodes"][1]["parent_id"] = "non-existent-node"
            broken["experiments"][0]["relations"].append(
                {"target_exp_id": "missing-exp", "relation_type": "evolves_from", "note": ""}
            )
            errs = validate_project(broken)
            self.assertTrue(any("missing parent_id" in e for e in errs))
            self.assertTrue(any("missing target_exp_id" in e for e in errs))

    def test_snapshots_created_on_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            storage = TrackerStorage(Path(tmp) / "tracker-db")
            ensure_seeded(storage, allow_global_bundle=False)
            proj = storage.load_project("nlpu-localization")
            proj["subtitle"] = "Updated subtitle"
            storage.save_project(proj, reason="unit-test-edit")

            snaps = storage.list_snapshots("nlpu-localization")
            self.assertGreaterEqual(len(snaps), 1)
            self.assertIn("unit-test-edit", snaps[0]["filename"])

    def test_artifact_preview_whitelist_and_gold_protection(self) -> None:
        res = read_safe_artifact(REPO_ROOT / "AGENTS.md")
        self.assertEqual(res["kind"], "file")
        self.assertIn("NLPU", res["content"])

        with self.assertRaises(PermissionError):
            read_safe_artifact("/etc/passwd")

        with tempfile.TemporaryDirectory() as tmp:
            allowed_dir = Path(tmp) / "allowed"
            allowed_dir.mkdir()

            secret_file = allowed_dir / "deepseek-api-key.txt"
            secret_file.write_text("sk-secret", encoding="utf-8")
            with self.assertRaises(PermissionError):
                read_safe_artifact(secret_file, extra_allowed_roots=(allowed_dir,))

            raw_prs_dir = allowed_dir / "raw_prs"
            raw_prs_dir.mkdir()
            (raw_prs_dir / "pr1.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(PermissionError):
                read_safe_artifact(raw_prs_dir / "pr1.json", extra_allowed_roots=(allowed_dir,))

            sample_json = allowed_dir / "sample_record.json"
            sample_json.write_text(
                json.dumps({"pr_id": 101, "title": "Fix bug", "gold_test": "def test_secret(): pass"}),
                encoding="utf-8",
            )
            redacted = read_safe_artifact(sample_json, extra_allowed_roots=(allowed_dir,))
            self.assertTrue(redacted["redacted_gold"])
            self.assertNotIn("test_secret", redacted["content"])
            self.assertIn("[REDACTED_HIDDEN_GOLD]", redacted["content"])

    def test_numeric_consistency_and_mocked_rewriter(self) -> None:
        raw = "实验组达到 62.50% 准确率，留空 20/28，统计检验 p=0.0040，开销 $1.80。"
        good_plain = "在同批样本上取得 62.50%，负例留空 20/28（p=0.0040，开销 $1.80）。"
        bad_plain = "在测试集上效果明显提升且成本更低。"
        self.assertEqual(check_numeric_consistency(raw, good_plain), [])
        warnings = check_numeric_consistency(raw, bad_plain)
        self.assertTrue(any("62.50%" in w for w in warnings))
        self.assertTrue(any("20/28" in w for w in warnings))

        with tempfile.TemporaryDirectory() as tmp:
            storage = TrackerStorage(Path(tmp) / "tracker-db")
            ensure_seeded(storage, allow_global_bundle=False)
            captured_prompts: list[str] = []

            def fake_transport(*, base_url: str, api_key: str, model: str, system_prompt: str, user_prompt: str) -> str:
                captured_prompts.append(user_prompt)
                return json.dumps(
                    {
                        "problem": "大白话问题说明。",
                        "experiment": "大白话实验步骤说明。",
                        "data_analyzed": "大白话数据集说明。",
                        "results": "大白话结果说明。",
                        "relations_prose": "大白话关联说明。",
                    },
                    ensure_ascii=False,
                )

            proj_before = storage.load_project("nlpu-localization")
            target_before = proj_before["experiments"][0]
            orig_raw_problem = target_before["problem"]["raw"]

            updated_exp = rewrite_experiment_card(
                storage,
                project_id="nlpu-localization",
                exp_id=target_before["id"],
                runtime_api_key="test-dummy-key",
                custom_instruction="突出对比口径",
                transport=fake_transport,
            )
            self.assertEqual(updated_exp["problem"]["raw"], orig_raw_problem)
            self.assertIn("大白话问题说明", updated_exp["problem"]["plain"])
            self.assertIn("突出对比口径", captured_prompts[0])
            self.assertIn("P0 / Native", captured_prompts[0])

            def fake_decompose_transport(**kwargs: str) -> str:
                return json.dumps(
                    {
                        "code": "Mock-Exp-1",
                        "title": "拆解测试实验",
                        "suggested_node_id": "g5-3-v53-v54",
                        "evidence_level": "offline_replay",
                        "metrics": {"dataset_split": "Dev-Split", "denominator_key": "dev", "positive_macro_f1": 61.2},
                        "raw_excerpt": {"problem": "raw p", "experiment": "raw e", "data_analyzed": "raw d", "results": "61.2%", "relations_prose": "raw r"},
                        "plain": {"problem": "plain p", "experiment": "plain e", "data_analyzed": "plain d", "results": "61.2%", "relations_prose": "plain r"},
                    }
                )

            draft = decompose_and_rewrite_markdown(
                storage,
                project_id="nlpu-localization",
                markdown_text="# 实验报告\n取得 61.2% F1。",
                runtime_api_key="test-dummy-key",
                transport=fake_decompose_transport,
            )
            self.assertEqual(draft["code"], "Mock-Exp-1")
            self.assertEqual(draft["numeric_warnings"], [])

            def fake_syn_transport(**kwargs: str) -> str:
                return json.dumps({"headline_metric": "最新汇总指标", "plain_summary": "通俗分支汇总正文"})

            updated_node = synthesize_node_summary(
                storage,
                project_id="nlpu-localization",
                node_id="g1-benchmark",
                runtime_api_key="test-dummy-key",
                transport=fake_syn_transport,
            )
            self.assertEqual(updated_node["summary"]["plain"], "通俗分支汇总正文")

    def test_five_source_scanner_and_inbox_adoption(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            storage = TrackerStorage(tmp_path / "tracker-db")
            ensure_seeded(storage, allow_global_bundle=False)

            wt_root = tmp_path / "worktrees"
            exp_root = tmp_path / "experiments"
            ana_root = tmp_path / "analysis"
            wt_root.mkdir()
            exp_root.mkdir()
            ana_root.mkdir()

            (exp_root / "v515-cache-review-abc").mkdir()

            new_exp = exp_root / "v54-strict-filter-20261225-v1"
            (new_exp / "host-eval").mkdir(parents=True)
            (new_exp / "host-eval" / "summary.json").write_text(
                json.dumps({"schema": "eval-v1", "live_model_calls_made": 0, "macro_positive": {"f1": 0.6200}}),
                encoding="utf-8",
            )

            new_wt = wt_root / "autoresearch-gate"
            (new_wt / "lab").mkdir(parents=True)
            (new_wt / "lab" / "results.tsv").write_text(
                "commit\tloro_macro_f1\tneg_clean_empty\tstatus\tdescription\n"
                "abc1234\t0.612500\t22/28\tkeep\tStrict conflict union gate\n",
                encoding="utf-8",
            )

            scan_res = scan_latest_progress(
                storage,
                project_id="nlpu-localization",
                worktrees_root=wt_root,
                experiments_root=exp_root,
                analysis_root=ana_root,
                repo_root=tmp_path,
                pending_candidates_root=tmp_path / "no-pending",
                check_processes=False,
            )
            self.assertEqual(scan_res["pending_inbox_count"], 2)
            titles = [item["title"] for item in scan_res["pending_items"]]
            self.assertTrue(any("v54-strict-filter" in t for t in titles))
            self.assertFalse(any("v515-cache" in t for t in titles))

            first_id = scan_res["pending_items"][0]["id"]
            second_id = scan_res["pending_items"][1]["id"]
            adopted_card = adopt_inbox_item(
                storage,
                project_id="nlpu-localization",
                inbox_item_id=first_id,
            )
            self.assertEqual(adopted_card["node_id"], "g5-3-v53-v54")

            ignored_item = ignore_inbox_item(storage, inbox_item_id=second_id)
            self.assertEqual(ignored_item["status"], "ignored")

            # Batch adopt test with two additional discovered items
            (exp_root / "v54-batch-item-1").mkdir()
            (exp_root / "v54-batch-item-2").mkdir()
            scan_res2 = scan_latest_progress(
                storage,
                project_id="nlpu-localization",
                worktrees_root=wt_root,
                experiments_root=exp_root,
                analysis_root=ana_root,
                repo_root=tmp_path,
                pending_candidates_root=tmp_path / "no-pending",
                check_processes=False,
            )
            self.assertEqual(scan_res2["pending_inbox_count"], 2)
            batch_out = adopt_inbox_items_batch(storage, project_id="nlpu-localization", items_spec=None)
            self.assertEqual(batch_out["adopted_count"], 2)
            self.assertEqual(len(batch_out["experiments"]), 2)
            after_inbox = storage.load_inbox()
            self.assertEqual(sum(1 for i in after_inbox["items"] if i["status"] == "pending"), 0)

            # Batch ignore test
            (exp_root / "v54-noise-1").mkdir()
            scan_res3 = scan_latest_progress(
                storage,
                project_id="nlpu-localization",
                worktrees_root=wt_root,
                experiments_root=exp_root,
                analysis_root=ana_root,
                repo_root=tmp_path,
                pending_candidates_root=tmp_path / "no-pending",
                check_processes=False,
            )
            ign_out = ignore_inbox_items_batch(
                storage,
                inbox_item_ids=[i["id"] for i in scan_res3["pending_items"]],
            )
            self.assertEqual(ign_out["ignored_count"], 1)

    def test_http_server_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_dir = tmp_path / "tracker-db"
            out_html = tmp_path / "offline.html"
            ensure_seeded(TrackerStorage(db_dir), allow_global_bundle=False)

            self.assertEqual(cli_main(["--data-dir", str(db_dir), "validate"]), 0)
            self.assertEqual(
                cli_main(
                    [
                        "--data-dir",
                        str(db_dir),
                        "add-exp",
                        "--node",
                        "g5-3-v53-v54",
                        "--code",
                        "CLI-Smoke-1",
                        "--title",
                        "CLI 登记冒烟测试实验",
                        "--f1",
                        "61.50",
                        "--problem",
                        "测试 CLI 自动登记",
                        "--experiment",
                        "执行 add-exp 子命令",
                        "--data",
                        "Dev-Split",
                        "--results",
                        "Macro F1 61.50%",
                    ]
                ),
                0,
            )
            self.assertEqual(cli_main(["--data-dir", str(db_dir), "export-html", "--out", str(out_html)]), 0)
            html_text = out_html.read_text(encoding="utf-8")
            self.assertIn("window.__STANDALONE_DATA__", html_text)
            self.assertIn("CLI-Smoke-1", html_text)
            self.assertIn('class="sub-nav-bar"', html_text)
            self.assertIn('class="rq-binding-card"', html_text)
            self.assertNotIn(".slice(0, 48)", html_text)
            header_segment = html_text.split("</header>", 1)[0]
            self.assertNotIn('class="nav-tabs"', header_segment)

            proj_checked = TrackerStorage(db_dir).load_project("nlpu-localization")
            self.assertTrue(all(len(n["rqs"]) >= 1 for n in proj_checked["nodes"]))

            storage = TrackerStorage(db_dir)
            server = ThreadingHTTPServer(("127.0.0.1", 0), create_http_handler(storage))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/bootstrap", timeout=5) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["project"]["project_id"], "nlpu-localization")
                self.assertTrue(any(e["code"] == "CLI-Smoke-1" for e in payload["project"]["experiments"]))

                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/api/artifact?path=/etc/passwd", timeout=5)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
