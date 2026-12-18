"""Unit tests for v5.1.5 T10a five-arm offline simulation preflight."""
from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v51_paired_stage2 import (
    FIVE_PAIRED_ARMS,
    SUPPORTED_PAIRED_ARMS,
    render_stage2_five_arm_prompt_with_offsets,
    render_stage2_locations_prompt_with_offsets,
)
from experiment.openspec_routed.v51_t10a_preflight import simulate_five_arm_dispatch


class TestV51T10aPreflight(unittest.TestCase):
    def test_five_arm_prompt_three_arm_compat_and_all_six_safeguards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "tests").mkdir()
            (ws / "tests/test_a.py").write_text("def test_one():\n    assert 1 == 1\n", encoding="utf-8")

            ev_s = "### Static Evidence\n\n```json\n{\"locations\": []}\n```"
            arm_ev = {"R": "", "L": ev_s, "S": ev_s, "S+Repo": ev_s + "\nF1. fact", "S+Repo+CS": ev_s + "\nF1. fact"}
            arm_prompts = {}
            arm_sha = {}
            for arm in FIVE_PAIRED_ARMS:
                ptxt, poff = render_stage2_five_arm_prompt_with_offsets(
                    arm=arm,
                    task_markdown="Fix edge case.",
                    canonical_p0=["tests/test_a.py::test_one"],
                    evidence_block=arm_ev[arm],
                )
                arm_prompts[arm] = ptxt
                arm_sha[arm] = poff["full_prompt_sha256"]
                if arm in SUPPORTED_PAIRED_ARMS:
                    p3, _ = render_stage2_locations_prompt_with_offsets(
                        arm=arm,
                        task_markdown="Fix edge case.",
                        canonical_p0=["tests/test_a.py::test_one"],
                        evidence_block=arm_ev[arm],
                    )
                    self.assertEqual(p3, ptxt)

            # L==S and S+Repo==S+Repo+CS -> only 3 unique prompts out of 5 arms!
            self.assertEqual(len(set(arm_sha.values())), 3)

            plan = [{
                "task_id": "t1",
                "workspace_dir": str(ws),
                "canonical_p0": ["tests/test_a.py::test_one"],
                "arm_prompts": arm_prompts,
                "arm_prompt_sha256": arm_sha,
                "arm_execution_order": ["S+Repo+CS", "R", "S", "S+Repo", "L"],
            }]

            calls = []

            def mock_exec(req):
                calls.append(req["arm"])
                if req["arm"] == "R":
                    return {"response_text": "BAD JSON", "token_usage": None}
                return {"response_text": '{"add": [], "remove": []}', "token_usage": {"total_tokens": 1000}}

            # 1. Clean run: dedup saves 2 calls (3 unique dispatches), R falls back to P0 & preserves token_usage=None!
            out = simulate_five_arm_dispatch(task_plans=plan, executor=mock_exec)
            self.assertEqual(out["dispatches_made"], 3)
            self.assertEqual(out["dedup_reuses"], 2)
            self.assertEqual(out["fallbacks_to_p0"], 1)
            self.assertEqual(out["missing_token_records"], 1)
            self.assertIsNone(out["results_by_task_arm"][("t1", "R")]["token_usage"])
            self.assertEqual(out["results_by_task_arm"][("t1", "R")]["p1"], ["tests/test_a.py::test_one"])
            self.assertEqual(out["results_by_task_arm"][("t1", "S+Repo")]["dedup_reused_from"], "S+Repo+CS")

            # 2. Cost cap stops at 1 dispatch
            out_cap = simulate_five_arm_dispatch(task_plans=plan, executor=mock_exec, max_dispatches=1)
            self.assertEqual(out_cap["dispatches_made"], 1)
            self.assertTrue(out_cap["stopped_by_cap"])

            # 3. Resume skips COMPLETED and marks DISPATCHED as PENDING_RECONCILIATION
            ledger = dict(out_cap["ledger"])
            ledger["t1::R"] = {"task_id": "t1", "arm": "R", "status": "DISPATCHED"}
            out_res = simulate_five_arm_dispatch(task_plans=plan, executor=mock_exec, ledger=ledger)
            self.assertEqual(out_res["resumed_skips"], 1)
            self.assertIn("t1::R", out_res["pending_reconciliation"])


if __name__ == "__main__":
    unittest.main()
