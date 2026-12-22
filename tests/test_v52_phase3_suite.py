"""Offline unit tests for v5.2 Phase 3 method freeze, unseen-split preflight, and A/B/E runner."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_ranker import DualPoolRanker
from experiment.openspec_routed.v52_phase3_suite import (
    V52_FREEZE_SCHEMA,
    _deserialize_dual_pool_ranker,
    _serialize_logistic_model,
    execute_v52_phase3_abe,
    parse_lightweight_delta_with_backslash_guard,
    prepare_v52_phase3_split_preflight,
)
from tests.test_v51_static_evidence import _build_synthetic_repo


class TestV52Phase3Suite(unittest.TestCase):
    def test_lightweight_delta_backslash_repair(self) -> None:
        raw = '```json\n{"add": ["tests/test_a.py::test_one"], "remove": [], "notes": "Matches regex \\d+ and \\w+"}\n```'
        delta, err, repaired = parse_lightweight_delta_with_backslash_guard(raw)
        self.assertIsNone(err)
        self.assertTrue(repaired)
        assert delta is not None
        self.assertEqual(delta["add"], ["tests/test_a.py::test_one"])

    def test_unseen_split_zero_label_preflight_and_abe_separation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            # Build synthetic freeze JSON forcing low thresholds so synthetic pos & neg tasks trigger cleanly
            rk = DualPoolRanker(pack="B0", l2=50.0)
            rk.add_model.degenerate_prob = 0.5
            rk.review_model.degenerate_prob = 0.5
            freeze_f = tp / "v52-freeze.json"
            freeze_f.write_text(
                json.dumps({
                    "schema": V52_FREEZE_SCHEMA,
                    "method_name": "v5.2-HostVerified",
                    "dual_pool_ranker": {
                        "pack": "B0",
                        "l2": 50.0,
                        "width_k": 8,
                        "max_bytes": 8192,
                        "add_model": _serialize_logistic_model(rk.add_model),
                        "review_model": _serialize_logistic_model(rk.review_model),
                    },
                    "c2_entry_gate": {
                        "budget": 0.40,
                        "base_unified_threshold": 0.1,
                        "thr_empty": 0.1,
                        "thr_add": 0.1,
                        "thr_review": 0.1,
                        "ref_empty": [0.1, 0.5],
                        "ref_add": [0.1, 0.5],
                        "ref_review": [0.1, 0.5],
                    },
                    "v52_tri_state_gate": {
                        "gate_type": "G_C2_Plus_T12a",
                        "empty_auth_threshold": -10.0,
                        "single_guard_threshold": 0.0,
                        "enable_p2_nonempty_rescue": True,
                        "enable_1b_bugfix_rescue": True,
                    },
                    "v52_evidence_router": {
                        "router_name": "R3_DualLayer_v52",
                        "question_policy": "Q0",
                    },
                }),
                encoding="utf-8",
            )
            rk_loaded = _deserialize_dual_pool_ranker(json.loads(freeze_f.read_text(encoding="utf-8"))["dual_pool_ranker"])
            self.assertEqual(rk_loaded.pack, "B0")

            # Build synthetic Stage-1 sealed Dev root (1 pos task + 1 neg task)
            s1_root = tp / "dev_stage1"
            for sub, tid, p0_list in (
                ("pos_dev33__A_stage1", "synth__pr_pos", ["tests/sub/test_table.py::test_multiline_with_newline"]),
                ("neg_dev30__A_stage1", "synth__pr_neg", []),
            ):
                bdir = s1_root / "deepseek-flash" / sub
                tdir = bdir / "tasks" / tid
                _build_synthetic_repo(tdir / "workspace")
                extra_tests = "\n".join(f"def test_sib_{i}():\n    assert 1 == 1\n" for i in range(4))
                tf = tdir / "workspace/tests/sub/test_table.py"
                tf.write_text(tf.read_text(encoding="utf-8") + "\n" + extra_tests, encoding="utf-8")
                (tdir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
                (tdir / "experiment-inputs/task.md").write_text(
                    "# Pull request task\n\n## Title\n\n"
                    "BUG: Fix `parse_table(engine=\"pyarrow\")` single line without trailing newline\n\n"
                    "## Body\n\nWhen `parse_table(engine=\"pyarrow\")` reads a single line without trailing newline, "
                    "it drops duplicate column headers instead of returning the expected parsed table.\n",
                    encoding="utf-8",
                )
                (tdir / "output").mkdir(parents=True, exist_ok=True)
                (tdir / "output/agent.jsonl").write_text('{"type":"turn.completed"}\n', encoding="utf-8")
                (bdir / "plan.json").write_text(
                    json.dumps({"targets": [{"task_id": tid, "task_dir": str(tdir), "base_sha": "deadbeef"}]}),
                    encoding="utf-8",
                )
                (bdir / "completion.json").write_text(json.dumps({"status": "COMPLETE"}), encoding="utf-8")
                (bdir / "v5-r2-p0-triage.json").write_text(
                    json.dumps({
                        "items": [{
                            "task_id": tid,
                            "p0_sealed": True,
                            "stage1_state": "DETECT_SEALED",
                            "a_raw": p0_list,
                            "p0": p0_list,
                        }]
                    }),
                    encoding="utf-8",
                )

            out_pre = tp / "preflight_out"
            pre_doc = prepare_v52_phase3_split_preflight(
                freeze_json=freeze_f,
                eval_stage1_root=s1_root,
                split_subdirs=(("pos_dev33__A_stage1", "dev_pos33"), ("neg_dev30__A_stage1", "dev_neg30")),
                models=("deepseek-flash",),
                output_dir=out_pre,
                workers=1,
            )
            ms = pre_doc["models"]["deepseek-flash"]
            self.assertEqual(ms["dry_run_status"], "PREFLIGHT_PASS")
            # Mode 1: 1 pos task (B+E = 2 runs) + 1 neg task (E-only = 1 run) = 3 physical runs!
            self.assertEqual(ms["mode1_pos_BE_neg_E_only"]["physical_runs"], 3)
            self.assertEqual(ms["mode2_all_triggered_BE"]["physical_runs"], 4)

            plan_f = Path(ms["plan_path"])
            ids_f = Path(ms["pilot_ids_path"])

            # Mock execution: both B and E propose 1 target test + 3 uncoupled same-file siblings;
            # verify B keeps all 4 (pure free review R) whereas E strips the 3 siblings via T12c!
            flood_payload = json.dumps({
                "add": [
                    "tests/sub/test_table.py::test_single_line_dup_cols",
                    "tests/sub/test_table.py::test_sib_0",
                    "tests/sub/test_table.py::test_sib_1",
                    "tests/sub/test_table.py::test_sib_2",
                ],
                "remove": [],
                "notes": "mock flood",
            })

            dispatched = []

            def fake_exec(job: dict) -> dict:
                dispatched.append((job["task_id"], job["arm"]))
                return {
                    "returncode": 0,
                    "raw_response": ('{"add": [], "remove": []}' if "neg" in job["task_id"] else flood_payload),
                    "failure_reason": None,
                    "started_at": "2026-12-22T10:00:00Z",
                    "finished_at": "2026-12-22T10:00:05Z",
                    "elapsed_seconds": 5.0,
                    "usage": None,
                }

            run_out = tp / "abe_runs"
            comp = execute_v52_phase3_abe(
                plan_path=plan_f,
                pilot_ids_path=ids_f,
                model_profile="deepseek-flash",
                output_dir=run_out,
                max_runs=3,
                neg_arms=("E",),
                authorize_live=True,
                public_features_jsonl=out_pre / "public-static/public-features.jsonl",
                source_index_cache_dir=out_pre / "source-index-cache",
                executor_fn=fake_exec,
            )
            self.assertEqual(comp["dispatched_unique_physical_runs"], 3)
            rows = {
                r["task_id"]: r
                for r in (json.loads(ln) for ln in (run_out / "phase3-abe-runs.jsonl").read_text(encoding="utf-8").splitlines())
            }
            # Negative task ran ONLY arm E (not arm B!)
            self.assertEqual(list(rows["synth__pr_neg"]["arms"].keys()), ["E"])
            # Positive task ran BOTH arm B (raw 4 adds) and arm E (T12c filtered 3 siblings -> 1 target add!)
            self.assertEqual(len(rows["synth__pr_pos"]["arms"]["B"]["valid_add"]), 4)
            self.assertEqual(rows["synth__pr_pos"]["arms"]["E"]["valid_add"], ["tests/sub/test_table.py::test_single_line_dup_cols"])
            self.assertEqual(len(rows["synth__pr_pos"]["arms"]["E"]["t12c_rejected_add"]), 3)


if __name__ == "__main__":
    unittest.main()
