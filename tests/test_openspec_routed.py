"""Unit tests for OpenSpec-Routed v1 (scorer, pre-PR issue enrichment, overlay, schema, and batch hooks)."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
BENCH = ROOT / "sdd-bench/scrapy-sdd"
for p in (str(ROOT), str(BENCH)):
    if p not in sys.path:
        sys.path.insert(0, p)

from experiment.openspec_routed import DEFAULT_ISSUE_CACHE, EXPECTED_ISSUE_CACHE_SHA256, VERSION
from experiment.openspec_routed.issue_enrichment import (
    load_verified_issue_cache,
    render_task_markdown,
    verify_pre_pr_record,
)
from experiment.openspec_routed.openspec_overlay import (
    render_openspec_config_yaml,
    render_routed_prompt_overlay,
)
from experiment.openspec_routed.scorer import score_pr_text


class TestOpenSpecRoutedV1(unittest.TestCase):
    def test_scorer_three_way_routes(self) -> None:
        # 1A Full prose complete
        s1 = score_pr_text(
            title="Fix Request.replace() handling when cookies is a list",
            pr_body=(
                "Currently `Request.replace()` raises `TypeError` when `cookies` is passed as a list "
                "of dicts because `_parse_cookies` expects a mapping. Instead of crashing, it should "
                "preserve the list order and convert entries consistently.\n\n"
                "```python\nreq = Request('https://example.com', cookies=[{'a': '1'}])\n```\n"
                "After this fix, `scrapy.http.request.Request.replace` handles both dict and list inputs."
            ),
        )
        self.assertEqual(s1["group"], "2_info_complete")
        self.assertEqual(s1["stage1_route"], "1A_FULL_PROSE")
        self.assertGreaterEqual(s1["total_score"], 7)

        # 1B Short-title strong-anchor complete
        s2 = score_pr_text(
            title="Drop Python 3.9 support in tox.ini",
            pr_body="",
        )
        self.assertEqual(s2["group"], "2_info_complete")
        self.assertEqual(s2["completeness_subtype"], "2b_short_anchored_complete")
        self.assertEqual(s2["stage1_route"], "1B_SHORT_ANCHORED")

        # 1C Info missing (open scope)
        s3 = score_pr_text(
            title="Assorted test fixes",
            pr_body="",
        )
        self.assertEqual(s3["group"], "1_info_missing")
        self.assertEqual(s3["stage1_route"], "1C_INFO_MISSING")
        self.assertLess(s3["total_score"], 5)

    def test_temporal_leakage_guard_fails_closed(self) -> None:
        bad_issue = {
            "repo": "scrapy/scrapy",
            "pr_id": 9999,
            "pr_created_at": "2026-03-01T10:00:00Z",
            "inlined_issues": [
                {"number": 100, "title": "Future issue", "body": "oops", "createdAt": "2026-03-01T10:00:00Z", "pre_pr_comments": []}
            ],
        }
        with self.assertRaisesRegex(ValueError, "Temporal leakage violation"):
            verify_pre_pr_record(bad_issue)

        bad_comment = {
            "repo": "scrapy/scrapy",
            "pr_id": 9999,
            "pr_created_at": "2026-03-01T10:00:00Z",
            "inlined_issues": [
                {
                    "number": 100,
                    "title": "Pre-PR issue",
                    "body": "ok",
                    "createdAt": "2026-02-01T10:00:00Z",
                    "pre_pr_comments": [{"createdAt": "2026-03-02T00:00:00Z", "author": "alice", "body": "post-pr comment"}],
                }
            ],
        }
        with self.assertRaisesRegex(ValueError, "Temporal leakage violation"):
            verify_pre_pr_record(bad_comment)

    def test_feature_switches_decoupling_and_baseline_invariance(self) -> None:
        sample_record = {
            "repo": "scrapy/scrapy",
            "pr_id": 7702,
            "base_sha": "a" * 40,
            "pr_created_at": "2026-03-10T00:00:00Z",
            "inlined_issues": [
                {
                    "number": 7262,
                    "title": "Use pytest -W error on latest envs",
                    "body": "We should enable `-W error` on latest tox.ini environments so warnings fail fast.",
                    "createdAt": "2026-02-16T15:17:59Z",
                    "pre_pr_comments": [
                        {"author": "bot[bot]", "createdAt": "2026-02-16T16:00:00Z", "body": "## [codecov] ignored"},
                        {"author": "wRAR", "createdAt": "2026-02-16T15:21:23Z", "body": "Deprecated modules need ignores in conftest.py so tests remain clean."},
                    ],
                }
            ],
            "skipped_pr_refs": [],
            "skipped_external_refs": [],
        }
        expected_raw = (
            "# Pull request task\n\nRepository: `scrapy/scrapy`\n\nPull request: `7702`\n\n"
            f"Base commit: `{'a' * 40}`\n\n## Title\n\nWarnings -> errors\n\n## Body\n\nCloses #7262\n"
        )

        r_off = render_task_markdown(
            repository="scrapy/scrapy", pr_id=7702, base_sha="a" * 40,
            title="Warnings -> errors", body="Closes #7262",
            inline_issues=False, routed_spec=False, cache_record=sample_record,
        )
        self.assertEqual(r_off["task_md"], expected_raw)
        self.assertEqual(r_off["inlined_issue_numbers"], [])
        self.assertIsNone(r_off["readiness_score"])

        r_iss = render_task_markdown(
            repository="scrapy/scrapy", pr_id=7702, base_sha="a" * 40,
            title="Warnings -> errors", body="Closes #7262",
            inline_issues=True, routed_spec=False, cache_record=sample_record,
        )
        self.assertIn("### Issue #7262", r_iss["task_md"])
        self.assertNotIn("codecov", r_iss["task_md"])
        self.assertNotIn("Requirement Readiness Assessment", r_iss["task_md"])
        self.assertEqual(r_iss["inlined_issue_numbers"], [7262])

        r_route = render_task_markdown(
            repository="scrapy/scrapy", pr_id=7702, base_sha="a" * 40,
            title="Warnings -> errors", body="Closes #7262",
            inline_issues=False, routed_spec=True, cache_record=sample_record,
        )
        self.assertNotIn("### Issue #7262", r_route["task_md"])
        self.assertIn("Requirement Readiness Assessment", r_route["task_md"])
        self.assertEqual(r_route["readiness_score"]["stage1_route"], "1C_INFO_MISSING")

        r_both = render_task_markdown(
            repository="scrapy/scrapy", pr_id=7702, base_sha="a" * 40,
            title="Warnings -> errors", body="Closes #7262",
            inline_issues=True, routed_spec=True, cache_record=sample_record,
        )
        self.assertIn("### Issue #7262", r_both["task_md"])
        self.assertIn("Requirement Readiness Assessment", r_both["task_md"])
        self.assertGreater(r_both["readiness_score"]["total_score"], r_route["readiness_score"]["total_score"])

    def test_openspec_config_yaml_and_prompt_overlay(self) -> None:
        raw_yaml = render_openspec_config_yaml()
        parsed = yaml.safe_load(raw_yaml)
        self.assertEqual(parsed["schema"], "spec-driven")
        self.assertIsInstance(parsed["context"], str)
        for token in (
            "1A_FULL_PROSE",
            "1B_SHORT_ANCHORED",
            "1C_INFO_MISSING",
            "2-P1",
            "2-P2",
            "2-T1",
            "2-T2",
            "T5 (Open / Indirect)",
            "Direct Evidence",
            "Indirect/Contextual Evidence",
        ):
            self.assertIn(token, parsed["context"])
        self.assertEqual(set(parsed["rules"]), {"proposal", "specs", "design", "tasks"})
        self.assertIn("do not leave `contract.py` `pending` non-empty at finalize", "\n".join(parsed["rules"]["proposal"]))

        prompt = render_routed_prompt_overlay()
        self.assertIn("OpenSpec-Routed v1", prompt)
        self.assertIn("2-T1", prompt)
        self.assertIn("T1`-`T5", prompt)

    def test_experiment_config_schema_accepts_openspec_routed(self) -> None:
        schema = json.loads((BENCH / "schemas/experiment-config-v2.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        digest = "0" * 64
        doc = {
            "schema_version": 2,
            "experiment_id": "openspec-routed-v1-test",
            "sources": [{"path": "sdd-bench/scrapy-sdd/batch/runs/x.json", "sha256": digest}],
            "prs": [7702, 8073],
            "methods": ["openspec"],
            "stages": ["detect"],
            "update_modes": [],
            "evaluation": {"kind": "detect-host", "localization_protocol": "testcase-v1"},
            "openspec_routed": {
                "version": VERSION,
                "inline_issues": True,
                "routed_spec": True,
                "issue_cache": {"path": "experiment-artifacts/openspec-routed/enriched_prs.jsonl", "sha256": digest},
                "config_overlay": {"path": "experiment-artifacts/openspec-routed/openspec-config.yaml", "sha256": digest},
                "prompt_overlay": {"path": "experiment-artifacts/openspec-routed/prompt-overlay.txt", "sha256": digest},
            },
        }
        self.assertEqual(list(validator.iter_errors(doc)), [])

    def test_verified_30pr_cache_if_present(self) -> None:
        cache_path = Path(DEFAULT_ISSUE_CACHE)
        if not cache_path.is_file():
            self.skipTest("Host issue cache not present")
        records = load_verified_issue_cache(cache_path, expected_sha256=EXPECTED_ISSUE_CACHE_SHA256)
        scrapy_30 = [
            8064, 8067, 8073, 8017, 7511, 8027, 8040, 8032, 8019, 8022,
            7702, 7808, 7841, 7846, 7879, 7886, 7918, 7920, 7948, 7966,
            7968, 7971, 7985, 7986, 7993, 7995, 8002, 8008, 8009, 8020,
        ]
        for pr in scrapy_30:
            self.assertIn(("scrapy/scrapy", pr), records)
            rec = records[("scrapy/scrapy", pr)]
            rendered = render_task_markdown(
                repository="scrapy/scrapy", pr_id=pr, base_sha=rec["base_sha"],
                title=rec["title"], body=rec["body"],
                inline_issues=True, routed_spec=True, cache_record=rec,
            )
            for forbidden in ("TEST_ONLY_PR", "MIXED_CODE_AND_TEST_PR", '"changed_files"', '"gold_test"', '"head_sha"'):
                self.assertNotIn(forbidden, rendered["task_md"])

    def test_batch_openspec_routed_tamper_detection(self) -> None:
        from batch.core import BatchError
        from batch.openspec_routed import load_config, make_task_binding, render_for_task, verify_task_binding

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            art = tmp_path / "experiment-artifacts/openspec-routed"
            art.mkdir(parents=True)
            cache = art / "enriched_prs.jsonl"
            rec = {
                "repo": "scrapy/scrapy", "pr_id": 7702, "base_sha": "b" * 40,
                "pr_created_at": "2026-03-10T00:00:00Z", "inlined_issues": [],
                "skipped_pr_refs": [], "skipped_external_refs": [],
            }
            cache.write_text(json.dumps(rec) + "\n", encoding="utf-8")
            cfg_file = art / "openspec-config.yaml"
            cfg_file.write_text(render_openspec_config_yaml(), encoding="utf-8")
            prm_file = art / "prompt-overlay.txt"
            prm_file.write_text(render_routed_prompt_overlay(), encoding="utf-8")

            def ref(p: Path) -> dict[str, str]:
                return {"path": p.relative_to(tmp_path).as_posix(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

            cfg = {
                "methods": ["openspec"],
                "openspec_routed": {
                    "version": VERSION, "inline_issues": True, "routed_spec": True,
                    "issue_cache": ref(cache), "config_overlay": ref(cfg_file), "prompt_overlay": ref(prm_file),
                },
            }
            bundle = load_config(cfg, tmp_path)
            self.assertIsNotNone(bundle)
            rendered = render_for_task(
                bundle, repository="scrapy/scrapy", pr_id=7702, base_sha="b" * 40,
                title="Warnings -> errors", body="Closes #7262", repository_root=tmp_path,
            )
            task_root = tmp_path / "task"
            (task_root / "experiment-inputs").mkdir(parents=True)
            task_md = task_root / "experiment-inputs/task.md"
            task_md.write_text(rendered["task_md"], encoding="utf-8")
            ws_cfg = task_root / "runs/openspec/detect/workspace/openspec/config.yaml"
            ws_cfg.parent.mkdir(parents=True)
            ws_cfg.write_bytes(cfg_file.read_bytes())
            binding = make_task_binding(
                bundle,
                task_md_sha256=hashlib.sha256(task_md.read_bytes()).hexdigest(),
                inlined_issue_numbers=rendered["inlined_issue_numbers"],
                readiness_score=rendered["readiness_score"],
            )
            (task_root / "openspec-routed.json").write_text(json.dumps(binding), encoding="utf-8")

            verified_binding, _ = verify_task_binding(
                task_root, repository="scrapy/scrapy", pr_id=7702, base_sha="b" * 40,
                title="Warnings -> errors", body="Closes #7262", repository_root=tmp_path,
            )
            self.assertEqual(verified_binding["version"], VERSION)

            ws_cfg.write_text("schema: tampered\n", encoding="utf-8")
            with self.assertRaises(BatchError):
                verify_task_binding(
                    task_root, repository="scrapy/scrapy", pr_id=7702, base_sha="b" * 40,
                    title="Warnings -> errors", body="Closes #7262", repository_root=tmp_path,
                )

    def test_v2_fv_overlay_schema_and_v1_invariance(self) -> None:
        from experiment.openspec_routed import VERSION_V2_FV

        v1_yaml = render_openspec_config_yaml()
        v1_yaml_explicit = render_openspec_config_yaml(fv_tools=False)
        self.assertEqual(v1_yaml, v1_yaml_explicit)
        self.assertNotIn("/run/fv-tools/fv.py", v1_yaml)

        v2_yaml = render_openspec_config_yaml(fv_tools=True)
        parsed = yaml.safe_load(v2_yaml)
        self.assertEqual(parsed["schema"], "spec-driven")
        # Slim config budget guard (v2.4): prevent openspec instructions 4x stdout bloat
        self.assertLessEqual(len(v2_yaml.encode("utf-8")), 9200)
        self.assertIn("Formal Verification Quick Reference (/run/fv-tools/fv.py", parsed["context"])
        self.assertIn("--summarize-by-file", parsed["context"])
        self.assertIn("--json-spec", parsed["context"])
        self.assertIn("frame_cases", parsed["context"])
        self.assertIn("STOP immediately", parsed["context"])
        self.assertIn("# type: ignore", parsed["context"])
        # Ensure zero Scrapy-specific overfitting in overlay rules
        self.assertNotIn("scrapy", parsed["context"].lower())
        self.assertTrue(any("/run/fv-tools/fv.py" in r for r in parsed["rules"]["tasks"]))
        self.assertTrue(any("Skip `openspec instructions design`" in r for r in parsed["rules"]["design"]))
        self.assertTrue(any("atomic clauses" in r for r in parsed["rules"]["specs"]))

        v1_prompt = render_routed_prompt_overlay(fv_tools=False)
        v2_prompt = render_routed_prompt_overlay(fv_tools=True)
        self.assertNotIn("/run/fv-tools/fv.py", v1_prompt)
        self.assertTrue(v2_prompt.startswith(v1_prompt))
        self.assertIn("/run/fv-tools/fv.py", v2_prompt)
        self.assertIn("--override-module-setting", v2_prompt)
        self.assertIn("STOP immediately", v2_prompt)

        schema = json.loads((BENCH / "schemas/experiment-config-v2.schema.json").read_text(encoding="utf-8"))
        validator = Draft202012Validator(schema)
        sample_v2_cfg = {
            "schema_version": 2,
            "experiment_id": "openspec-routed-v2-fv-r2-b2-ti",
            "sources": [{"path": "sdd-bench/scrapy-sdd/batch/sources/s.json", "sha256": "a" * 64}],
            "prs": [7918, 8017],
            "methods": ["openspec"],
            "stages": ["detect"],
            "update_modes": [],
            "evaluation": {"kind": "detect-host", "localization_protocol": "testcase-v1"},
            "openspec_routed": {
                "version": VERSION_V2_FV,
                "inline_issues": True,
                "routed_spec": True,
                "fv_tools": True,
                "issue_cache": {"path": "experiment-artifacts/a.jsonl", "sha256": "b" * 64},
                "config_overlay": {"path": "experiment-artifacts/c.yaml", "sha256": "c" * 64},
                "prompt_overlay": {"path": "experiment-artifacts/p.txt", "sha256": "d" * 64},
                "fv_runtime_manifest": {"path": "experiment-artifacts/fv.json", "sha256": "e" * 64},
            },
        }
        errors = list(validator.iter_errors(sample_v2_cfg))
        self.assertEqual(errors, [])

    def test_v2_fv_runtime_manifest_tamper_and_compose_override(self) -> None:
        from batch.core import BatchError
        from batch.openspec_routed import VERSION_V2_FV, load_config, make_task_binding, verify_fv_runtime
        from batch.stages import _codex_catalog_override

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            art = tmp_path / "experiment-artifacts/openspec-routed"
            art.mkdir(parents=True)
            fake_rt = tmp_path / "fake-fv-runtime"
            (fake_rt / "z3").mkdir(parents=True)
            key_file = fake_rt / "z3/__init__.py"
            key_file.write_text("# z3 stub\n", encoding="utf-8")

            fv_manifest = art / "fv-runtime-manifest.json"
            fv_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "runtime_dir": str(fake_rt.resolve()),
                        "pinned_files": {"z3/__init__.py": hashlib.sha256(key_file.read_bytes()).hexdigest()},
                    }
                ),
                encoding="utf-8",
            )
            cache = art / "enriched_prs.jsonl"
            cache.write_text(
                json.dumps(
                    {
                        "repo": "scrapy/scrapy", "pr_id": 7918, "base_sha": "c" * 40,
                        "pr_created_at": "2026-03-10T00:00:00Z", "inlined_issues": [],
                        "skipped_pr_refs": [], "skipped_external_refs": [],
                    }
                ) + "\n",
                encoding="utf-8",
            )
            cfg_file = art / "openspec-config.yaml"
            cfg_file.write_text(render_openspec_config_yaml(fv_tools=True), encoding="utf-8")
            prm_file = art / "prompt-overlay.txt"
            prm_file.write_text(render_routed_prompt_overlay(fv_tools=True), encoding="utf-8")

            def ref(p: Path) -> dict[str, str]:
                return {"path": p.relative_to(tmp_path).as_posix(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

            cfg = {
                "methods": ["openspec"],
                "openspec_routed": {
                    "version": VERSION_V2_FV,
                    "inline_issues": True,
                    "routed_spec": True,
                    "fv_tools": True,
                    "issue_cache": ref(cache),
                    "config_overlay": ref(cfg_file),
                    "prompt_overlay": ref(prm_file),
                    "fv_runtime_manifest": ref(fv_manifest),
                },
            }
            bundle = load_config(cfg, tmp_path)
            assert bundle is not None and bundle["fv_tools"] is True
            task_root = tmp_path / "task"
            task_root.mkdir()
            binding = make_task_binding(bundle, task_md_sha256="f" * 64, inlined_issue_numbers=[], readiness_score=None)
            (task_root / "openspec-routed.json").write_text(json.dumps(binding), encoding="utf-8")

            resolved_rt = verify_fv_runtime(task_root, tmp_path)
            self.assertEqual(resolved_rt, fake_rt.resolve())

            # Tamper a pinned runtime file -> must fail closed
            key_file.write_text("# tampered\n", encoding="utf-8")
            with self.assertRaises(BatchError):
                verify_fv_runtime(task_root, tmp_path)

            # Compose override: absent when None, both read-only binds when provided
            yaml_no_fv = _codex_catalog_override("openspec", "detect", tmp_path, tmp_path / "pub")
            self.assertNotIn("/run/fv-tools", yaml_no_fv)
            yaml_with_fv = _codex_catalog_override("openspec", "detect", tmp_path, tmp_path / "pub", tmp_path / "fv", fake_rt)
            self.assertIn("target: /run/fv-tools", yaml_with_fv)
            self.assertIn("target: /run/fv-runtime", yaml_with_fv)

    def test_v2_3_stage1_route_gated_fv(self) -> None:
        from batch.openspec_routed import (
            VERSION_V2_FV,
            load_config,
            make_task_binding,
            resolve_task_fv_mode,
            verify_fv_runtime,
        )

        # Verify typing-only mypy-diff gating text and zero Scrapy-specific overfitting
        v2_yaml = render_openspec_config_yaml(fv_tools=True)
        v2_parsed = yaml.safe_load(v2_yaml)
        v2_prompt = render_routed_prompt_overlay(fv_tools=True)
        self.assertIn("STRICTLY for typing/annotation/`mypy`/signature PRs only", v2_parsed["context"])
        self.assertIn("STRICTLY TYPING/SIGNATURE TASKS ONLY", v2_prompt)
        self.assertIn("ONLY run `fv.py mypy-diff` when the PR title/body/issue explicitly involves type annotations", v2_prompt)
        self.assertNotIn("scrapy", v2_parsed["context"].lower())
        self.assertNotIn("scrapy", v2_prompt.lower())

        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            art = tmp_path / "experiment-artifacts/openspec-routed"
            art.mkdir(parents=True)
            fake_rt = tmp_path / "fake-fv-runtime"
            (fake_rt / "z3").mkdir(parents=True)
            key_file = fake_rt / "z3/__init__.py"
            key_file.write_text("# z3 stub\n", encoding="utf-8")

            fv_manifest = art / "fv-runtime-manifest.json"
            fv_manifest.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "runtime_dir": str(fake_rt.resolve()),
                        "pinned_files": {"z3/__init__.py": hashlib.sha256(key_file.read_bytes()).hexdigest()},
                    }
                ),
                encoding="utf-8",
            )
            cache = art / "enriched_prs.jsonl"
            cache.write_text(
                json.dumps(
                    {
                        "repo": "scrapy/scrapy", "pr_id": 8064, "base_sha": "d" * 40,
                        "pr_created_at": "2026-03-10T00:00:00Z", "inlined_issues": [],
                        "skipped_pr_refs": [], "skipped_external_refs": [],
                    }
                ) + "\n",
                encoding="utf-8",
            )
            v1_cfg = art / "openspec-config.yaml"
            v1_cfg.write_text(render_openspec_config_yaml(fv_tools=False), encoding="utf-8")
            v1_prm = art / "prompt-overlay.txt"
            v1_prm.write_text(render_routed_prompt_overlay(fv_tools=False), encoding="utf-8")
            fv_cfg = art / "openspec-config-fv.yaml"
            fv_cfg.write_text(v2_yaml, encoding="utf-8")
            fv_prm = art / "prompt-overlay-fv.txt"
            fv_prm.write_text(v2_prompt, encoding="utf-8")

            def ref(p: Path) -> dict[str, str]:
                return {"path": p.relative_to(tmp_path).as_posix(), "sha256": hashlib.sha256(p.read_bytes()).hexdigest()}

            cfg = {
                "schema_version": 2,
                "experiment_id": "openspec-routed-v2.3-gated-test",
                "sources": [{"path": "sdd-bench/scrapy-sdd/batch/sources/s.json", "sha256": "a" * 64}],
                "prs": [8064],
                "methods": ["openspec"],
                "stages": ["detect"],
                "update_modes": [],
                "evaluation": {"kind": "detect-host", "localization_protocol": "testcase-v1"},
                "openspec_routed": {
                    "version": VERSION_V2_FV,
                    "inline_issues": True,
                    "routed_spec": True,
                    "fv_tools": True,
                    "fv_gate_policy": "stage1-route-gated-v1",
                    "issue_cache": ref(cache),
                    "config_overlay": ref(v1_cfg),
                    "prompt_overlay": ref(v1_prm),
                    "fv_config_overlay": ref(fv_cfg),
                    "fv_prompt_overlay": ref(fv_prm),
                    "fv_runtime_manifest": ref(fv_manifest),
                },
            }
            schema = json.loads((BENCH / "schemas/experiment-config-v2.schema.json").read_text(encoding="utf-8"))
            self.assertEqual(list(Draft202012Validator(schema).iter_errors(cfg)), [])

            bundle = load_config(cfg, tmp_path)
            assert bundle is not None

            # 1B_SHORT_ANCHORED -> FV gated OFF, uses v1 config & prompt, verify_fv_runtime returns None
            fv_1b, cfg_bytes_1b, cfg_ref_1b, prm_ref_1b = resolve_task_fv_mode(
                bundle, {"stage1_route": "1B_SHORT_ANCHORED", "total_score": 12}
            )
            self.assertFalse(fv_1b)
            self.assertEqual(cfg_bytes_1b, v1_cfg.read_bytes())
            self.assertEqual(cfg_ref_1b["path"], ref(v1_cfg)["path"])
            self.assertEqual(prm_ref_1b["path"], ref(v1_prm)["path"])

            task_1b = tmp_path / "task-1b"
            task_1b.mkdir()
            b_1b = make_task_binding(
                bundle,
                task_md_sha256="e" * 64,
                inlined_issue_numbers=[],
                readiness_score={"stage1_route": "1B_SHORT_ANCHORED", "total_score": 12},
            )
            self.assertFalse(b_1b["task_fv_enabled"])
            self.assertEqual(b_1b["config_overlay"], ref(v1_cfg))
            self.assertEqual(b_1b["prompt_overlay"], ref(v1_prm))
            (task_1b / "openspec-routed.json").write_text(json.dumps(b_1b), encoding="utf-8")
            self.assertIsNone(verify_fv_runtime(task_1b, tmp_path))

            # 1A_FULL_PROSE & 1C_INFO_MISSING -> FV gated ON, uses FV config & prompt, verify_fv_runtime returns runtime
            for route in ("1A_FULL_PROSE", "1C_INFO_MISSING"):
                fv_on, cfg_bytes_on, cfg_ref_on, prm_ref_on = resolve_task_fv_mode(
                    bundle, {"stage1_route": route, "total_score": 8}
                )
                self.assertTrue(fv_on)
                self.assertEqual(cfg_bytes_on, fv_cfg.read_bytes())
                self.assertEqual(cfg_ref_on["path"], ref(fv_cfg)["path"])
                self.assertEqual(prm_ref_on["path"], ref(fv_prm)["path"])

                task_on = tmp_path / f"task-{route}"
                task_on.mkdir()
                b_on = make_task_binding(
                    bundle,
                    task_md_sha256="f" * 64,
                    inlined_issue_numbers=[],
                    readiness_score={"stage1_route": route, "total_score": 8},
                )
                self.assertTrue(b_on["task_fv_enabled"])
                self.assertIn("fv_runtime_manifest", b_on)
                (task_on / "openspec-routed.json").write_text(json.dumps(b_on), encoding="utf-8")
                self.assertEqual(verify_fv_runtime(task_on, tmp_path), fake_rt.resolve())


if __name__ == "__main__":
    unittest.main()
