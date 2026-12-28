"""Offline unit tests for v5.2 Phase 2 (T13a/T13b structured contract & T13c single-arm runner)."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v52_single_arm_runner import (
    execute_v52_single_arm,
    preflight_v52_single_arm_run,
)
from experiment.openspec_routed.v52_structured_contract import (
    V52_SINGLE_ARM,
    apply_v52_structured_delta,
    load_sanitized_v52_gate_decisions,
    parse_v52_structured_delta,
    prepare_v52_single_arm_materials,
    render_v52_selective_prompt_with_offsets,
)
from tests.test_v51_static_evidence import _build_synthetic_repo


class TestV52StructuredContract(unittest.TestCase):
    def test_parse_structured_delta_all_four_motives_and_quarantines(self) -> None:
        raw = """Here is my verification result:
```json
{
  "add": [
    {
      "test_id": "tests/sub/test_table.py::test_single_line_dup_cols",
      "reason_type": "in_place_case_or_param_extension",
      "source_ref": "tests/sub/test_table.py:L10-L18",
      "evidence": "Owns @parametrize table for parse_table single-line inputs; regex \\\\d+ or \\d+ check."
    },
    "tests/sub/test_table.py::bare_string_rejected",
    {
      "test_id": "tests/sub/test_table.py::placeholder_ref_rejected",
      "reason_type": "direct_behavior_or_contract_conflict",
      "source_ref": "N/A",
      "evidence": "Long enough text but invalid placeholder source_ref."
    }
  ],
  "remove": [
    {
      "test_id": "tests/sub/test_table.py::test_multiline_with_newline",
      "counterevidence_type": "input_or_default_not_triggered",
      "source_ref": "tests/sub/test_table.py:L22-L30",
      "counterevidence": "Always passes trailing \\n input, never hits single-line EOF branch."
    },
    {
      "test_id": "tests/sub/test_table.py::keep_me_safe",
      "counterevidence_type": "scope_or_target_mismatch",
      "source_ref": "none",
      "counterevidence": "short"
    }
  ],
  "notes": "Verified against /workspace."
}
```"""
        delta, err = parse_v52_structured_delta(raw)
        self.assertIsNone(err)
        assert delta is not None
        self.assertTrue(delta["json_backslash_repaired"])
        self.assertEqual(delta["add"], ["tests/sub/test_table.py::test_single_line_dup_cols"])
        self.assertEqual(delta["structured_add"][0]["reason_type"], "in_place_case_or_param_extension")
        self.assertEqual(len(delta["unsubstantiated_add"]), 2)
        self.assertEqual(delta["remove"], ["tests/sub/test_table.py::test_multiline_with_newline"])
        self.assertEqual(len(delta["unsubstantiated_remove"]), 1)

    def test_prompt_rendering_byte_offsets_and_symmetric_null_guard(self) -> None:
        ev = '### Static Evidence\n\n```json\n{"locations": []}\n```\n'
        ptxt, off = render_v52_selective_prompt_with_offsets(
            routed_evidence_arm="S+Repo",
            task_markdown="Add optional `timeout` parameter defaulting to `None`.",
            canonical_p0=[],
            evidence_block=ev,
            section_offsets={"base_json": (29, 46)},
        )
        pb = ptxt.encode("utf-8")
        self.assertEqual(len(pb), off["total_bytes"])
        self.assertIn("Symmetric Null Hypothesis", ptxt)
        self.assertIn("Net-New Feature & Compatible-Default Protection", ptxt)
        self.assertIn("in_place_case_or_param_extension", ptxt)
        js, je = off["base_json_span"]
        self.assertEqual(json.loads(pb[js:je].decode("utf-8")), {"locations": []})

    def test_sanitized_gate_csv_rejects_host_leakage_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_csv = Path(tmp) / "bad.csv"
            bad_csv.write_text(
                "model,task_id,triggered,routed_arm,gold_count\n"
                "deepseek-flash,t1,True,S,2\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                load_sanitized_v52_gate_decisions(sanitized_gate_csv=bad_csv, model_profile="deepseek-flash")

    def test_single_arm_prepare_preflight_fallback_and_t12c_guardrail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tp = Path(tmp)
            tid = "synth__pr1"
            s1_root = tp / "stage1/deepseek-flash"
            t_dir = s1_root / "train157__A_stage1/tasks" / tid
            _build_synthetic_repo(t_dir / "workspace")
            # Add 4 extra sibling dummy tests in test_table.py to test T12c same-file sibling flood suppression
            extra_tests = "\n".join(
                f"def test_extra_sibling_{i}():\n    assert 1 == 1\n" for i in range(4)
            )
            tf = t_dir / "workspace/tests/sub/test_table.py"
            tf.write_text(tf.read_text(encoding="utf-8") + "\n" + extra_tests, encoding="utf-8")

            (t_dir / "experiment-inputs").mkdir(parents=True, exist_ok=True)
            (t_dir / "experiment-inputs/task.md").write_text(
                "# Pull request task\n\n## Title\n\n"
                "BUG: `parse_table(engine=\"pyarrow\")` fails on single line without newline\n",
                encoding="utf-8",
            )
            (s1_root / "train157__A_stage1/plan.json").write_text(
                json.dumps({"targets": [{"task_id": tid, "task_dir": str(t_dir)}]}), encoding="utf-8"
            )
            (s1_root / "native-train-seals.jsonl").write_text(
                json.dumps({
                    "task_id": tid,
                    "dataset": "train_pos157",
                    "model_profile": "deepseek-flash",
                    "sealed": True,
                    "canonical_p0": ["tests/sub/test_table.py::test_multiline_with_newline"],
                }) + "\n",
                encoding="utf-8",
            )

            ev_txt = '### Static Evidence\n\n```json\n{"locations": []}\n```'
            arms_f = tp / "arms-text.jsonl"
            arms_f.write_text(
                json.dumps({
                    "model": "deepseek-flash",
                    "task_id": tid,
                    "ranker": "B0",
                    "k": 8,
                    "arm_texts": {"R": "", "L": ev_txt, "S": ev_txt, "S+Repo": ev_txt, "S+Repo+CS": ev_txt},
                }) + "\n",
                encoding="utf-8",
            )
            from experiment.openspec_routed.multirepo_runner import sha256_file
            t9d_f = tp / "t9d.json"
            t9d_f.write_text(
                json.dumps({"passed": True, "failed_configs": 0, "arms_text_sha256": sha256_file(arms_f)}),
                encoding="utf-8",
            )
            man_f = tp / "prompt-manifest.jsonl"
            man_f.write_text(
                json.dumps({
                    "model": "deepseek-flash",
                    "task_id": tid,
                    "ranker": "B0",
                    "k": 8,
                    "base_sha": "abc123",
                    "locations_sha256": "loc123",
                    "displayed_candidate_ids": ["tests/sub/test_table.py::test_single_line_dup_cols"],
                    "rendered_repo_facts": [],
                    "rendered_cs_questions": [],
                    "section_offsets": {"S+Repo": {"base_json": [29, 46]}},
                }) + "\n",
                encoding="utf-8",
            )
            gate_csv = tp / "gate.csv"
            gate_csv.write_text(
                f"model,task_id,triggered,routed_arm\ndeepseek-flash,{tid},True,S+Repo\n",
                encoding="utf-8",
            )

            mat_dir = tp / "materials"
            plan = prepare_v52_single_arm_materials(
                stage1_model_root=s1_root,
                prompt_manifest_jsonl=man_f,
                arms_text_jsonl=arms_f,
                t9d_audit_json=t9d_f,
                sanitized_v52_gate_csv=gate_csv,
                output_dir=mat_dir,
                model_profile="deepseek-flash",
            )
            self.assertEqual(plan["planned_unique_physical_runs"], 1)

            plan_path = mat_dir / "v52-plan.json"
            ids_path = mat_dir / "pilot-ids.json"
            pre = preflight_v52_single_arm_run(
                plan_path=plan_path,
                pilot_ids_path=ids_path,
                model_profile="deepseek-flash",
                max_runs=5,
            )
            self.assertEqual(pre["status"], "PREFLIGHT_PASS")

            # Authorize=False never calls executor
            called = []
            dry = execute_v52_single_arm(
                plan_path=plan_path,
                pilot_ids_path=ids_path,
                model_profile="deepseek-flash",
                output_dir=tp / "out_dry",
                authorize_live=False,
                executor_fn=lambda j: called.append(j) or {},
            )
            self.assertEqual(dry["dispatched_unique_physical_runs"], 0)
            self.assertEqual(called, [])

            # Mock live execution proposing 4 uncoupled same-file siblings + 1 direct target test
            def mock_exec(job: dict) -> dict:
                adds = [
                    {
                        "test_id": "tests/sub/test_table.py::test_single_line_dup_cols",
                        "reason_type": "direct_behavior_or_contract_conflict",
                        "source_ref": "tests/sub/test_table.py:L10-L15",
                        "evidence": "Calls parse_table(engine='pyarrow') on single line without trailing newline.",
                    }
                ] + [
                    {
                        "test_id": f"tests/sub/test_table.py::test_extra_sibling_{i}",
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": f"tests/sub/test_table.py:L{30+i}-L{32+i}",
                        "evidence": "Neighboring test in the same file without target call.",
                    }
                    for i in range(3)
                ]
                return {
                    "returncode": 0,
                    "raw_response": json.dumps({"add": adds, "remove": [], "notes": "test"}),
                    "failure_reason": None,
                    "started_at": "2026-12-22T05:00:00Z",
                    "finished_at": "2026-12-22T05:00:08Z",
                    "elapsed_seconds": 8.0,
                    "usage": None,
                }

            out_dir = tp / "out_live"
            comp = execute_v52_single_arm(
                plan_path=plan_path,
                pilot_ids_path=ids_path,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                public_features_jsonl=None,
                source_index_cache_dir=None,
                executor_fn=mock_exec,
            )
            self.assertEqual(comp["dispatched_unique_physical_runs"], 1)
            row = json.loads((out_dir / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()[0])
            rec = row["arms"][V52_SINGLE_ARM]
            # Structured-only had 4 additions; T12c rejected the 3 uncoupled same-file siblings and kept the target call test!
            self.assertEqual(len(rec["valid_add_structured_only"]), 4)
            self.assertIn("tests/sub/test_table.py::test_single_line_dup_cols", rec["valid_add"])
            self.assertEqual(len(rec["t12c_rejected_add"]), 3)
            self.assertEqual(rec["usage"]["usage_status"], "MISSING")
            self.assertIsNone(rec["usage"]["input_tokens"])

            # Second call resumes from ledger with 0 new dispatches
            comp2 = execute_v52_single_arm(
                plan_path=plan_path,
                pilot_ids_path=ids_path,
                model_profile="deepseek-flash",
                output_dir=out_dir,
                authorize_live=True,
                public_features_jsonl=None,
                source_index_cache_dir=None,
                executor_fn=lambda j: (_ for _ in ()).throw(AssertionError("Should not re-dispatch!")),
            )
            self.assertEqual(comp2["dispatched_unique_physical_runs"], 0)
            self.assertEqual(comp2["reused_ledger_arm_runs"], 1)

            # Live runner with enable_t12c_v2_w6_contract=True rejects 1-item uncoupled sibling addition,
            # records t12c_rejected_remove + json_trailing_comma_repaired, and fails closed on v1<->v2 ledger mismatch
            with self.assertRaises(RuntimeError):
                execute_v52_single_arm(
                    plan_path=plan_path,
                    pilot_ids_path=ids_path,
                    model_profile="deepseek-flash",
                    output_dir=out_dir,
                    authorize_live=True,
                    public_features_jsonl=None,
                    source_index_cache_dir=None,
                    enable_t12c_v2_w6_contract=True,
                    executor_fn=lambda j: {},
                )

            out_dir_v2 = tp / "out_live_v2"
            comp_v2 = execute_v52_single_arm(
                plan_path=plan_path,
                pilot_ids_path=ids_path,
                model_profile="deepseek-flash",
                output_dir=out_dir_v2,
                authorize_live=True,
                public_features_jsonl=None,
                source_index_cache_dir=None,
                enable_t12c_v2_w6_contract=True,
                executor_fn=lambda j: {
                    "returncode": 0,
                    "raw_response": (
                        '{"add": [{"test_id": "tests/sub/test_table.py::test_extra_sibling_0", '
                        '"reason_type": "in_place_case_or_param_extension", '
                        '"source_ref": "tests/sub/test_table.py:L30-L31", '
                        '"evidence": "Single uncoupled sibling test without target call.",}], '
                        '"remove": [{"test_id": "tests/sub/test_table.py::test_multiline_with_newline", '
                        '"counterevidence_type": "already_handles_behavior", '
                        '"source_ref": "tests/sub/test_table.py:L20-L24", '
                        '"counterevidence": "Attempts unreviewed P0 removal outside displayed list.",}], '
                        '"notes": "single uncoupled test",}'
                    ),
                    "failure_reason": None,
                    "started_at": "2026-12-28T06:00:00Z",
                    "finished_at": "2026-12-28T06:00:05Z",
                    "elapsed_seconds": 5.0,
                    "usage": None,
                },
            )
            self.assertEqual(comp_v2["dispatched_unique_physical_runs"], 1)
            row_v2 = json.loads((out_dir_v2 / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()[0])
            rec_v2 = row_v2["arms"][V52_SINGLE_ARM]
            self.assertTrue(rec_v2["fingerprint"].get("t12c_v2_w6_contract"))
            self.assertTrue(rec_v2["json_trailing_comma_repaired"])
            self.assertEqual(rec_v2["valid_add_structured_only"], ["tests/sub/test_table.py::test_extra_sibling_0"])
            self.assertEqual(rec_v2["valid_add"], [])
            self.assertEqual(rec_v2["t12c_rejected_add"], ["tests/sub/test_table.py::test_extra_sibling_0"])
            self.assertEqual(rec_v2["t12c_rejected_remove"], ["tests/sub/test_table.py::test_multiline_with_newline"])


if __name__ == "__main__":
    unittest.main()
