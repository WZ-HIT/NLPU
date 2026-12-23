"""Unit tests for Phase 3.1 telemetry `truncated_stdout` exclusion, missing-usage preservation, and Pilot-32 sampling."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v53_factorial_runner import extract_v53_scratch_telemetry
from experiment.openspec_routed.v532_phase31_audit import _reaccount_usage, sample_stratified_pilot32


class TestV532Phase31Audit(unittest.TestCase):
    def test_extract_telemetry_ignores_truncated_stdout_summary(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test-v532-trunc-") as td:
            sc = Path(td)
            full_vr = {
                "schema": "v53-machine-verification-report-v2.1",
                "pair_results": [
                    {
                        "clause_id": "C1",
                        "test_id": "tests/test_a.py::test_x",
                        "scope_status": "UNKNOWN",
                        "conflict_status": "UNKNOWN",
                        "weak_assertion_status": "UNKNOWN",
                        "caller_preserved_status": "UNKNOWN",
                        "impact_state": "UNKNOWN",
                        "extension_state": "UNKNOWN",
                        "joint_decision": "KEEP_INDEPENDENT_EVIDENCE_JUDGMENT",
                        "funnel_stage": "2_drop_no_target_callsite",
                    }
                ],
                "per_test_summary": {
                    "tests/test_a.py::test_x": {"overall_recommendation": "DO_NOT_AUTO_REMOVE_KEEP_CONSERVATIVE"}
                },
                "verification_metrics": {"total_pairs": 1, "satisfiability_rate": 1.0},
            }
            trunc_vr = {
                "schema": "v53-machine-verification-report-v2.1",
                "truncated_stdout": True,
                "full_report_saved_to": "/scratch/verification_report.json",
                "verification_metrics": {"total_pairs": 1, "satisfiability_rate": 1.0},
                "per_test_summary": {
                    "tests/test_a.py::test_x": {"overall_recommendation": "DO_NOT_AUTO_REMOVE_KEEP_CONSERVATIVE"}
                },
            }
            (sc / "verification_report.json").write_text(json.dumps(full_vr), encoding="utf-8")
            (sc / "verification_stdout.json").write_text(json.dumps(trunc_vr), encoding="utf-8")

            import hashlib

            compact = [
                {
                    "clause_id": "C1",
                    "test_id": "tests/test_a.py::test_x",
                    "scope_status": "UNKNOWN",
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "caller_preserved_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                    "extension_state": "UNKNOWN",
                    "joint_decision": "KEEP_INDEPENDENT_EVIDENCE_JUDGMENT",
                    "funnel_stage": "2_drop_no_target_callsite",
                }
            ]
            rsha = hashlib.sha256(
                json.dumps(compact, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            (sc / ".v53_telemetry.jsonl").write_text(
                json.dumps({"event": "machine_verify_check", "report_sha256": rsha, "compact_pairs": compact}) + "\n",
                encoding="utf-8",
            )

            telem = extract_v53_scratch_telemetry(sc, [])
            self.assertEqual(telem["truncated_stdout_summary_files_ignored"], 1)
            self.assertEqual(telem["saved_verification_report_file_count"], 1)
            self.assertTrue(telem["ledger_reconciliation"]["reconciled"])
            self.assertEqual(telem["ledger_reconciliation"]["truncated_stdout_summaries_ignored"], 1)

    def test_reaccount_usage_preserves_missing_as_none_subtotal(self) -> None:
        rows = {
            "org__repo__pr1": {
                "arms": {
                    "F0": {"status": "OK", "usage": {"usage_status": "COMPLETE", "input_tokens": 1_000_000, "cached_input_tokens": 0, "uncached_input_tokens": 1_000_000, "output_tokens": 0}},
                    "F0_plus": {"status": "OK", "usage": {"usage_status": "COMPLETE", "input_tokens": 0, "cached_input_tokens": 0, "uncached_input_tokens": 0, "output_tokens": 1_000_000}},
                    "F1": {"status": "FAILED_FALLBACK", "failure_reason": "container_exit_1", "usage": {"usage_status": "MISSING", "input_tokens": None, "output_tokens": None}},
                    "F1_plus": {"status": "OK", "usage": {"usage_status": "COMPLETE", "input_tokens": 1_000_000, "cached_input_tokens": 1_000_000, "uncached_input_tokens": 0, "output_tokens": 0}},
                }
            }
        }
        res = _reaccount_usage(rows, set())
        self.assertEqual(res["complete_usage_runs_new_724"], 3)
        self.assertEqual(len(res["missing_usage_runs"]), 1)
        self.assertEqual(res["missing_usage_runs"][0]["arm"], "F1")
        self.assertIsNone(res["missing_usage_runs"][0]["input_tokens"])
        self.assertAlmostEqual(res["recorded_new_cost_subtotal_usd"], 0.28 + 0.42 + 0.028, places=4)

    def test_sample_stratified_pilot32_excludes_pilot16_and_balances_strata(self) -> None:
        seals: dict[str, dict] = {}
        labels: dict[str, set[str]] = {}
        repos = ["orgA__r1", "orgB__r2", "orgC__r3"]
        for i in range(10):
            r = repos[i % 3]
            for st, dset, p0, gold in (
                ("e", "train_pos157", [], {"tests/t.py::t1"}),
                ("s", "train_pos157", ["tests/t.py::t1"], {"tests/t.py::t1"}),
                ("m", "train_pos157", ["tests/t.py::t1", "tests/t.py::t2"], {"tests/t.py::t1"}),
                ("n", "train_neg40", [], set()),
            ):
                tid = f"{r}__pr{st}{i}"
                seals[tid] = {"dataset": dset, "canonical_p0": p0}
                labels[tid] = gold
        excluded = {"orgA__r1__pre0", "orgB__r2__prs1"}
        m1 = sample_stratified_pilot32(seals_by_tid=seals, labels_by_tid=labels, exclude_ids=excluded)
        m2 = sample_stratified_pilot32(seals_by_tid=seals, labels_by_tid=labels, exclude_ids=excluded)
        self.assertEqual(m1["pilot_32_task_ids"], m2["pilot_32_task_ids"])
        self.assertEqual(len(m1["pilot_32_task_ids"]), 32)
        self.assertEqual(len(set(m1["pilot_32_task_ids"]) & excluded), 0)
        for st_k, tids in m1["selected_by_stratum"].items():
            self.assertEqual(len(tids), 8, st_k)


if __name__ == "__main__":
    unittest.main()
