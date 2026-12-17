"""Unit tests for P4.1b + P5b v2 plan integration, independent delivery audit, and preflight branching."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v51_delivery_audit import audit_delivery_run
from experiment.openspec_routed.v51_pair_runner import preflight_paired_run
from experiment.openspec_routed.v51_paired_stage2 import (
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    prepare_paired_stage2_arms,
)
from tests.test_v51_pair_runner import _setup_mock_stage1_root


def _sha_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


class TestV51DeliveryAudit(unittest.TestCase):
    def test_v2_prepare_diagnostics_invariance_and_spoofed_pr_body(self) -> None:
        """PR body containing code fences, Chinese, and spoofed headings must not break byte-offset audit."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            # Inject code fences, Chinese text, and spoofed `## Additional Static Evidence` into task.md
            t_md_path = s1_root / "train157__A_stage1/tasks" / tid / "experiment-inputs/task.md"
            t_md_path.write_text(
                "# Pull request task\n\n## Title\n\n"
                "BUG: `parse_table(engine=\"pyarrow\")` 单行无换行符修复\n\n"
                "## Additional Static Evidence\n\n"
                "```python\n"
                "data = 'fake_fence_in_pr'\n"
                "```\n",
                encoding="utf-8",
            )

            run_no_diag = tmp_p / "run_no_diag"
            run_with_diag = tmp_p / "run_with_diag"

            p1 = prepare_paired_stage2_arms(
                stage1_model_root=s1_root,
                output_dir=run_no_diag / "materials",
                task_ids=[tid],
                model_profile="deepseek-flash",
                evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
                diagnostics_dir=None,
            )
            p2 = prepare_paired_stage2_arms(
                stage1_model_root=s1_root,
                output_dir=run_with_diag / "materials",
                task_ids=[tid],
                model_profile="deepseek-flash",
                evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
                diagnostics_dir=run_with_diag / "host/trace",
            )

            self.assertEqual(p1["schema"], "v51-stage2-paired-plan-v2")
            self.assertEqual(p1["evidence_mode"], EVIDENCE_MODE_LOCATIONS_RELATIONS)
            self.assertEqual(p1["items"][0]["prompt_sha256_by_arm"], p2["items"][0]["prompt_sha256_by_arm"])
            self.assertEqual(p1["items"][0]["locations_sha256"], p2["items"][0]["locations_sha256"])
            self.assertEqual(p1["items"][0]["relations_sha256"], p2["items"][0]["relations_sha256"])
            self.assertEqual(p1["items"][0]["trigger_decision"], p2["items"][0]["trigger_decision"])
            self.assertEqual(p1["items"][0]["arm_execution_order"], p2["items"][0]["arm_execution_order"])

            # Verify host-only diagnostics files exist
            for fn in ("tasks.jsonl", "candidates.jsonl", "facts.jsonl"):
                self.assertTrue((run_with_diag / "host/trace" / fn).is_file())

            # Independent delivery audit must PASS
            audit_res = audit_delivery_run(
                run_dir=run_with_diag,
                stage1_model_root=s1_root,
                expect_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
            )
            self.assertTrue(audit_res["passed"], msg=audit_res)
            self.assertEqual(audit_res["tasks_audited"], 1)
            self.assertEqual(audit_res["prompts_audited"], 3)
            self.assertTrue((run_with_diag / "host/audit.json").is_file())
            self.assertTrue((run_with_diag / "host/delivery-public.csv").is_file())

            # Preflight on v2 plan must PASS
            pilot_f = tmp_p / "pilot.json"
            pilot_f.write_text(json.dumps([tid]), encoding="utf-8")
            pre = preflight_paired_run(
                plan_path=run_with_diag / "materials/paired-plan.json",
                pilot_ids_path=pilot_f,
                model_profile="deepseek-flash",
                max_runs=10,
            )
            self.assertEqual(pre["status"], "PREFLIGHT_PASS")
            self.assertEqual(pre["plan_schema"], "v51-stage2-paired-plan-v2")

    def test_tamper_detection_swap_line_drift_missing_hash_and_legacy_mix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            run_dir = tmp_p / "run"
            mat_dir = run_dir / "materials"
            prepare_paired_stage2_arms(
                stage1_model_root=s1_root,
                output_dir=mat_dir,
                task_ids=[tid],
                model_profile="deepseek-flash",
                evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
            )
            plan_f = mat_dir / "paired-plan.json"
            orig_plan = json.loads(plan_f.read_text(encoding="utf-8"))
            pilot_f = tmp_p / "pilot.json"
            pilot_f.write_text(json.dumps([tid]), encoding="utf-8")

            s_prompt_f = mat_dir / "arm_S/tasks" / tid / "prompt.txt"
            orig_s_bytes = s_prompt_f.read_bytes()

            # 1. Line drift in S prompt (even with recomputed single-arm prompt_sha256!)
            off_s = orig_plan["items"][0]["evidence_offsets_by_arm"]["S"]
            js, je = off_s["json_start_byte"], off_s["json_end_byte"]
            s_obj = json.loads(orig_s_bytes[js:je].decode("utf-8"))
            self.assertGreaterEqual(len(s_obj["locations"]), 1)
            s_obj_drift = json.loads(json.dumps(s_obj))
            s_obj_drift["locations"][0]["start_line"] += 1
            new_s_json = json.dumps(s_obj_drift, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            tampered_s = orig_s_bytes[:js] + new_s_json + orig_s_bytes[je:]
            s_prompt_f.write_bytes(tampered_s)
            plan_drift = json.loads(json.dumps(orig_plan))
            plan_drift["items"][0]["prompt_sha256_by_arm"]["S"] = _sha_bytes(tampered_s)
            delta_len = len(new_s_json) - (je - js)
            plan_drift["items"][0]["evidence_offsets_by_arm"]["S"]["json_end_byte"] += delta_len
            plan_drift["items"][0]["evidence_offsets_by_arm"]["S"]["evidence_end_byte"] += delta_len
            plan_drift["items"][0]["evidence_offsets_by_arm"]["S"]["suffix_start_byte"] += delta_len
            plan_drift["items"][0]["evidence_offsets_by_arm"]["S"]["total_bytes"] += delta_len
            plan_f.write_text(json.dumps(plan_drift), encoding="utf-8")

            res_drift = audit_delivery_run(run_dir=run_dir, stage1_model_root=s1_root)
            self.assertFalse(res_drift["passed"])
            with self.assertRaises(RuntimeError):
                preflight_paired_run(plan_path=plan_f, pilot_ids_path=pilot_f, model_profile="deepseek-flash", max_runs=10)

            # Restore S prompt & plan
            s_prompt_f.write_bytes(orig_s_bytes)

            # 2. Removing l_locations_sha256 must fail
            plan_no_lsha = json.loads(json.dumps(orig_plan))
            del plan_no_lsha["items"][0]["l_locations_sha256"]
            plan_f.write_text(json.dumps(plan_no_lsha), encoding="utf-8")
            self.assertFalse(audit_delivery_run(run_dir=run_dir, stage1_model_root=s1_root)["passed"])

            # 3. Mixing legacy source field into v2 plan must fail
            plan_legacy_mix = json.loads(json.dumps(orig_plan))
            plan_legacy_mix["items"][0]["l_rendered_source_sha256"] = "0" * 64
            plan_f.write_text(json.dumps(plan_legacy_mix), encoding="utf-8")
            self.assertFalse(audit_delivery_run(run_dir=run_dir, stage1_model_root=s1_root)["passed"])

    def test_unsealed_and_cross_model_p0_rejected_before_stage2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            s1_root, tid = _setup_mock_stage1_root(tmp_p)
            seals_f = s1_root / "native-train-seals.jsonl"
            rec = json.loads(seals_f.read_text(encoding="utf-8").strip())

            # Unsealed task rejected
            seals_f.write_text(json.dumps({**rec, "sealed": False}) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                prepare_paired_stage2_arms(
                    stage1_model_root=s1_root,
                    output_dir=tmp_p / "m1",
                    task_ids=[tid],
                    model_profile="deepseek-flash",
                    evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
                )

            # Cross-model P0 rejected
            seals_f.write_text(json.dumps({**rec, "sealed": True, "model_profile": "glm-5-3-flash"}) + "\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                prepare_paired_stage2_arms(
                    stage1_model_root=s1_root,
                    output_dir=tmp_p / "m2",
                    task_ids=[tid],
                    model_profile="deepseek-flash",
                    evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
                )


if __name__ == "__main__":
    unittest.main()
