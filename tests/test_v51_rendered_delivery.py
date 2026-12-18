"""Unit tests for v5.1.5 T6a ordered location renderer & fixed-location budget scaling."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = PROJECT_ROOT / "sdd-bench/scrapy-sdd"
for p in (PROJECT_ROOT, BENCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from batch.public_static_evidence import (
    build_or_load_source_index,
    extract_task_evidence,
    render_location_pair,
)
from tests.test_v51_source_index_cache import _build_t1_repo


class TestV51RenderedDelivery(unittest.TestCase):
    def test_reversed_ordered_candidate_ids_never_reverts_to_old_rank(self) -> None:
        """T6a: Passing explicitly reversed IDs MUST render in reversed order, preserving raw D rank in trace."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _build_t1_repo(ws)
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            task_md = "# PR\n\nFix `target_api(mode='strict')` handling.\n"
            bundle = extract_task_evidence(
                task_id="t6a__rev",
                task_markdown=task_md,
                index=idx,
                canonical_p0=["tests/test_alpha.py::test_direct_api"],
            )
            orig_ids = [g.test_id for g in bundle.groups]
            self.assertGreaterEqual(len(orig_ids), 4)

            rev_4 = list(reversed(orig_ids[:4]))
            lpair = render_location_pair(
                index=idx,
                bundle=bundle,
                canonical_p0=["tests/test_alpha.py::test_direct_api"],
                max_groups=4,
                max_bytes=8192,
                ordered_candidate_ids=rev_4,
            )
            self.assertEqual(lpair.audit_errors, [])
            self.assertEqual(lpair.displayed_candidate_ids, rev_4)
            self.assertEqual(lpair.l_locations_sha256, lpair.s_locations_sha256)

            # Verify original D rank is preserved in candidate_trace
            trace_by_id = {c["test_id"]: c for c in lpair.candidate_trace}
            self.assertEqual(trace_by_id[rev_4[0]]["display_rank"], 1)
            self.assertEqual(trace_by_id[rev_4[0]]["deep_rank"], 4)
            # Candidates omitted from ordered_candidate_ids record `not_in_ordered_ids`
            if len(orig_ids) > 4:
                self.assertEqual(trace_by_id[orig_ids[4]]["drop_reason"], "not_in_ordered_ids")

    def test_fixed_location_lock_on_12kib_16kib_preserves_locations_sha256(self) -> None:
        """T6a: Locking 8 KiB displayed IDs at 12/16 KiB MUST keep locations_sha256 byte-identical."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _build_t1_repo(ws)
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            task_md = "# PR\n\nFix `target_api(mode='strict')` handling.\n"
            bundle = extract_task_evidence(
                task_id="t6a__lock",
                task_markdown=task_md,
                index=idx,
                canonical_p0=[],
            )
            ord_ids = [g.test_id for g in bundle.groups[:4]]
            lp8 = render_location_pair(index=idx, bundle=bundle, max_groups=4, max_bytes=8192, ordered_candidate_ids=ord_ids)
            lp12 = render_location_pair(index=idx, bundle=bundle, max_groups=len(lp8.displayed_candidate_ids), max_bytes=12288, ordered_candidate_ids=lp8.displayed_candidate_ids)
            lp16 = render_location_pair(index=idx, bundle=bundle, max_groups=len(lp8.displayed_candidate_ids), max_bytes=16384, ordered_candidate_ids=lp8.displayed_candidate_ids)

            self.assertEqual(lp8.locations_sha256, lp12.locations_sha256)
            self.assertEqual(lp8.locations_sha256, lp16.locations_sha256)
            self.assertEqual(lp8.displayed_candidate_ids, lp12.displayed_candidate_ids)
            self.assertEqual(lp8.displayed_candidate_ids, lp16.displayed_candidate_ids)

    def test_unknown_candidate_id_flagged_in_audit_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            _build_t1_repo(ws)
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            bundle = extract_task_evidence(task_id="t6a__unk", task_markdown="Fix `target_api`.", index=idx, canonical_p0=[])
            lp = render_location_pair(
                index=idx,
                bundle=bundle,
                max_groups=4,
                max_bytes=8192,
                ordered_candidate_ids=["tests/nonexistent.py::test_fake"],
            )
            self.assertTrue(any(e["error"] == "ordered_candidate_not_in_frozen_D" for e in lp.audit_errors))
            self.assertEqual(lp.displayed_candidate_ids, [])

    def test_t6b_export_gate_decisions_joined_by_locations_sha256(self) -> None:
        from experiment.openspec_routed.v51_rendered_delivery import export_gate_decisions_joined

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            sel_f = p / "selected-candidates.jsonl"
            sel_f.write_text(
                json.dumps({
                    "model": "deepseek-flash",
                    "task_id": "a__b__pr1",
                    "ranker": "B0",
                    "k": 8,
                    "max_bytes": 8192,
                    "locations_sha256": "deadbeef1234",
                }) + "\n",
                encoding="utf-8",
            )
            out_f = p / "gate-decisions.jsonl"
            res = export_gate_decisions_joined(
                selected_candidates_jsonl=sel_f,
                gate_decisions_records=[{
                    "model": "deepseek-flash",
                    "task_id": "a__b__pr1",
                    "ranker": "B0",
                    "k": 8,
                    "max_bytes": 8192,
                    "policy": "new_gate_b40",
                    "triggered": True,
                    "winning_entry": "G-add",
                    "block_reason": "triggered",
                }],
                output_path=out_f,
            )
            self.assertTrue(res["passed"])
            self.assertEqual(res["written_rows"], 1)
            rec = json.loads(out_f.read_text(encoding="utf-8").splitlines()[0])
            self.assertEqual(rec["locations_sha256"], "deadbeef1234")

            # Missing key must fail join audit
            res_bad = export_gate_decisions_joined(
                selected_candidates_jsonl=sel_f,
                gate_decisions_records=[{
                    "model": "deepseek-flash",
                    "task_id": "a__b__pr999",
                    "ranker": "B0",
                    "k": 8,
                    "max_bytes": 8192,
                    "policy": "new_gate_b40",
                    "triggered": False,
                }],
                output_path=p / "bad.jsonl",
            )
            self.assertFalse(res_bad["passed"])
            self.assertEqual(res_bad["join_error_count"], 1)


if __name__ == "__main__":
    unittest.main()
