"""Offline unit tests for `v53_routed_info_stage2_suite` (Unified Top-N + 3 Validated Stage-2 Rules)."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from experiment.openspec_routed.v52_structured_contract import (
    apply_v52_structured_delta,
    render_v52_selective_prompt_with_offsets,
)
from experiment.openspec_routed.v52_w6_ranker import fit_unified_single_pool_policy
from experiment.openspec_routed.v53_routed_info_stage2_suite import (
    classify_routed_info_profile,
    decide_routed_info_gate_and_slots,
    render_default_delta_contract_block,
    render_routed_info_evidence_block,
)
from public_static_evidence import (
    DEFAULT_TOTAL_MAX_BYTES,
    build_or_load_source_index,
    extract_base_prod_implicit_spec,
    extract_task_clues,
    extract_task_convention_context,
    extract_unified_task_evidence_and_features,
)


class TestV53RoutedInfoStage2Upgrade(unittest.TestCase):
    def _make_synthetic_repo(self, root: Path) -> tuple[Path, str]:
        (root / "pkg").mkdir()
        (root / "tests").mkdir()
        (root / "pkg/__init__.py").write_text("", encoding="utf-8")
        (root / "pkg/validator.py").write_text(
            "def coerce_values(items, strict: bool = False, allow_nan: bool = True):\n"
            "    if strict and items is None:\n"
            "        raise ValueError('items cannot be None in strict mode')\n"
            "    return list(items or [])\n",
            encoding="utf-8",
        )
        (root / "tests/conftest.py").write_text(
            "import pytest\n\n"
            "@pytest.fixture\n"
            "def strict_ctx():\n"
            "    return {'strict': True}\n",
            encoding="utf-8",
        )
        (root / "tests/test_validator.py").write_text(
            "import pytest\n"
            "from pkg.validator import coerce_values\n\n"
            "@pytest.mark.parametrize('payload', [[1, 2], (3, 4)])\n"
            "def test_coerce_values_list_partitions(payload):\n"
            "    assert coerce_values(payload, strict=True) == list(payload)\n\n"
            "@pytest.mark.parametrize('bad_in', [None])\n"
            "def test_coerce_values_strict_rejects(bad_in, strict_ctx):\n"
            "    with pytest.raises(ValueError):\n"
            "        coerce_values(bad_in, strict=strict_ctx['strict'])\n\n"
            "def test_p0_direct_explicit_call():\n"
            "    assert coerce_values([5], strict=True, allow_nan=False) == [5]\n\n"
            "def test_unrelated_neighbor_helper():\n"
            "    assert 2 + 2 == 4\n",
            encoding="utf-8",
        )
        task_md = (
            "# Title\nExtend `coerce_values` when `allow_nan=False` for tuple/array input partitions\n\n"
            "## Description\nEnsure `coerce_values` validates list-like partitions when `allow_nan=False`.\n"
        )
        return root, task_md

    def test_rule1_coherent_lock_and_zero_review_slot_liberation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, task_md = self._make_synthetic_repo(Path(td))
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            p0 = ["tests/test_validator.py::test_p0_direct_explicit_call"]
            _, rows_by_id, _ = extract_unified_task_evidence_and_features(
                task_id="synth__pr1",
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0,
            )
            # Ensure P0 has direct call & no omitted default, while an out-of-P0 candidate has >=3 channels
            rows_by_id[p0[0]]["ep_symbol_call"] = True
            rows_by_id[p0[0]]["b_has_omitted_default"] = False
            rows_by_id[p0[0]]["qualified_review_hook"] = False

            fn_cid = "tests/test_validator.py::test_coerce_values_list_partitions"
            rows_by_id[fn_cid]["eqrrf_channels_hit"] = 4
            rows_by_id[fn_cid]["ch_call_rank"] = 1

            entries = [
                {
                    "repo_fold": "r1",
                    "task": {"pr_weight": 1.0, "candidates": rows_by_id},
                    "target": {"is_positive": True, "fn_candidate_ids": [fn_cid], "fp_candidate_ids": []},
                },
                {
                    "repo_fold": "r2",
                    "task": {"pr_weight": 1.0, "candidates": rows_by_id},
                    "target": {"is_positive": True, "fn_candidate_ids": [fn_cid], "fp_candidate_ids": []},
                },
            ]
            u_state = fit_unified_single_pool_policy(entries, widths=(8,), l2=25.0)

            # Case A: Strong uncovered gap exists -> wakes in Addition-Only mode (`allow_remove=False`, `rev_ids=[]`)
            dec_wake = decide_routed_info_gate_and_slots(
                option_a_triggered=True,
                canonical_p0=p0,
                rows_by_id=rows_by_id,
                unified_state=u_state,
                n_budget=8,
            )
            self.assertTrue(dec_wake["wake"])
            self.assertFalse(dec_wake["allow_remove"])
            self.assertEqual(dec_wake["rev_ids"], [])
            self.assertNotIn(p0[0], dec_wake["displayed_ids"])
            self.assertIn(fn_cid, dec_wake["add_ids"])

            # Case B: When Option-A is not triggered -> `wake=False` while still computing full Top-8 shortlist
            dec_unwoken = decide_routed_info_gate_and_slots(
                option_a_triggered=False,
                canonical_p0=p0,
                rows_by_id=rows_by_id,
                unified_state=u_state,
                n_budget=8,
            )
            self.assertFalse(dec_unwoken["wake"])
            self.assertEqual(dec_unwoken["lock_reason"], "option_a_not_triggered")
            self.assertIn(fn_cid, dec_unwoken["displayed_ids"])

            # Case C: Multi-item P0 with an omitted-default pass-through -> `allow_remove=True`
            p0_omitted = [p0[0], "tests/test_validator.py::test_unrelated_neighbor_helper"]
            _, rows_omitted, _ = extract_unified_task_evidence_and_features(
                task_id="synth__pr1b",
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0_omitted,
            )
            rows_omitted[p0_omitted[0]]["ep_symbol_call"] = True
            rows_omitted[p0_omitted[0]]["a_target_call_match"] = "exact_prod_binding"
            rows_omitted[p0_omitted[0]]["b_has_explicit_task_kwarg"] = True
            rows_omitted[p0_omitted[1]]["ep_symbol_call"] = False
            rows_omitted[p0_omitted[1]]["b_has_omitted_default"] = True
            rows_omitted[p0_omitted[1]]["qualified_review_hook"] = True
            dec_rev = decide_routed_info_gate_and_slots(
                option_a_triggered=True,
                canonical_p0=p0_omitted,
                rows_by_id=rows_omitted,
                unified_state=u_state,
                n_budget=8,
            )
            self.assertTrue(dec_rev["wake"])
            self.assertTrue(dec_rev["allow_remove"])
            self.assertIn(p0_omitted[1], dec_rev["rev_ids"])
            self.assertNotIn(p0_omitted[0], dec_rev["rev_ids"])

    def test_rule2_contract_routed_cards_and_8kib_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, task_md = self._make_synthetic_repo(Path(td))
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            clues = extract_task_clues(task_md)
            spec = extract_base_prod_implicit_spec(task_md, idx, clues=clues)
            conv_ctx = extract_task_convention_context(task_md, idx, clues=clues, spec=spec)
            p0 = ["tests/test_validator.py::test_p0_direct_explicit_call"]
            disp = [
                "tests/test_validator.py::test_coerce_values_list_partitions",
                "tests/test_validator.py::test_coerce_values_strict_rejects",
            ]
            bundle, _, _ = extract_unified_task_evidence_and_features(
                task_id="synth__pr2",
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0,
            )

            # Extension-dominated contract + 2 @parametrize hosts -> routes to `S+ExtHost`
            ext_contract = {
                "normalized_clauses": [
                    {
                        "clause_id": "C1",
                        "clause_kind": "in_place_partition_extension",
                        "summary": "Extend coerce_values list-like partition handling when allow_nan=False.",
                        "target_anchor": {"symbol": "coerce_values", "file_path": "pkg/validator.py"},
                    }
                ]
            }
            arm = classify_routed_info_profile(
                contract_doc=ext_contract,
                clues=clues,
                spec=spec,
                displayed_candidate_ids=disp,
                index=idx,
            )
            self.assertEqual(arm, "S+ExtHost")

            for test_arm in ("S+ExtHost", "S+ConflictE4"):
                ev_blk, meta = render_routed_info_evidence_block(
                    routed_arm=test_arm,
                    ws=ws,
                    index=idx,
                    bundle=bundle,
                    clues=clues,
                    spec=spec,
                    conv_ctx=conv_ctx,
                    canonical_p0=p0,
                    displayed_ids=disp,
                )
                self.assertLessEqual(meta["evidence_bytes"], DEFAULT_TOTAL_MAX_BYTES)
                self.assertEqual(meta["audit_errors"], [])
                if test_arm == "S+ExtHost":
                    self.assertIn("Candidate Input-Partition & Extension-Host Ledger", ev_blk)
                    self.assertIn("Displayed Suite Convention Topology", ev_blk)
                ptxt, poff = render_v52_selective_prompt_with_offsets(
                    routed_evidence_arm=test_arm,
                    task_markdown=task_md,
                    canonical_p0=p0,
                    evidence_block=ev_blk,
                    section_offsets=meta["section_offsets"],
                    allow_remove=False,
                    default_delta_contract_block=render_default_delta_contract_block(
                        contract_doc=ext_contract, spec=spec
                    ),
                )
                self.assertIn("Draft Deletion Lock (`allow_remove = false`)", ptxt)
                js, je = poff["base_json_span"]
                parsed = json.loads(ptxt.encode("utf-8")[js:je].decode("utf-8"))
                self.assertIn("locations", parsed)

    def test_rule3_allow_remove_lock_and_extension_host_verifier(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ws, task_md = self._make_synthetic_repo(Path(td))
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            p0 = ["tests/test_validator.py::test_p0_direct_explicit_call"]
            host_cid = "tests/test_validator.py::test_coerce_values_list_partitions"
            unrel_cid = "tests/test_validator.py::test_unrelated_neighbor_helper"
            _, rows_by_id, _ = extract_unified_task_evidence_and_features(
                task_id="synth__pr3",
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0,
            )

            delta = {
                "add": [host_cid, unrel_cid],
                "remove": [p0[0]],
                "structured_add": [
                    {
                        "test_id": host_cid,
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": "tests/test_validator.py:L4-L6",
                        "evidence": "Parametrized list/tuple host omits allow_nan=False partition.",
                    },
                    {
                        "test_id": unrel_cid,
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": "tests/test_validator.py:L15-L16",
                        "evidence": "Same file helper test.",
                    },
                ],
                "structured_remove": [
                    {
                        "test_id": p0[0],
                        "counterevidence_type": "already_handles_behavior",
                        "source_ref": "tests/test_validator.py:L12-L13",
                        "counterevidence": "Model mistakenly tried to delete P0.",
                    }
                ],
            }
            res = apply_v52_structured_delta(
                repo_root=ws,
                canonical_p0=p0,
                delta=delta,
                task_markdown=task_md,
                d_features_by_id=rows_by_id,
                displayed_candidate_ids=[host_cid],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=False,
                enable_extension_host_allowance=True,
            )
            # 1) P0 deletion blocked by allow_remove=False!
            self.assertEqual(res["valid_remove"], [])
            self.assertIn(p0[0], res["t12c_rejected_remove"])
            self.assertIn(p0[0], res["p1"])
            # 2) Verified Top-8 @parametrize host kept, uncoupled neighbor rejected!
            self.assertEqual(res["valid_add"], [host_cid])
            self.assertIn(unrel_cid, res["t12c_rejected_add"])

    def test_for_loop_and_subtest_table_host_alignment_on_empty_p0(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/headers.py").write_text(
                "class BadHeaderValue(ValueError):\n"
                "    pass\n\n"
                "def check_header(name: str, val: object) -> None:\n"
                "    if not isinstance(val, str):\n"
                "        raise BadHeaderValue('bad header')\n",
                encoding="utf-8",
            )
            (root / "tests/test_headers.py").write_text(
                "import pytest\n"
                "import unittest\n"
                "from pkg.headers import BadHeaderValue, check_header\n\n"
                "def test_loop_table_bad_values():\n"
                "    for bad in (123, ['a'], {'k': 1}):\n"
                "        with pytest.raises(ValueError):\n"
                "            check_header('X-Test', bad)\n\n"
                "class HeaderSubTestSuite(unittest.TestCase):\n"
                "    def test_subtest_table(self):\n"
                "        for v in (1, 2):\n"
                "            with self.subTest(v=v):\n"
                "                with self.assertRaises(ValueError):\n"
                "                    check_header('X', v)\n\n"
                "def test_custom_exc_without_error_suffix():\n"
                "    with pytest.raises(BadHeaderValue):\n"
                "        check_header('X-Custom', 999)\n\n"
                "def test_single_case_no_loop():\n"
                "    check_header('X-Ok', 'ok')\n",
                encoding="utf-8",
            )
            task_md = "# Include header key name in `BadHeaderValue` raised by `check_header`\n"
            idx = build_or_load_source_index(root, use_disk_cache=False)
            loop_cid = "tests/test_headers.py::test_loop_table_bad_values"
            sub_cid = "tests/test_headers.py::HeaderSubTestSuite.test_subtest_table"
            custom_exc_cid = "tests/test_headers.py::test_custom_exc_without_error_suffix"
            single_cid = "tests/test_headers.py::test_single_case_no_loop"
            _, rows_by_id, _ = extract_unified_task_evidence_and_features(
                task_id="synth__loop_host",
                task_markdown=task_md,
                index=idx,
                canonical_p0=[],
            )
            delta = {
                "add": [loop_cid, sub_cid, custom_exc_cid, single_cid],
                "remove": [],
                "structured_add": [
                    {
                        "test_id": loop_cid,
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": "tests/test_headers.py:L5-L8",
                        "evidence": "Iterates bad header values in a for-loop table and checks ValueError.",
                    },
                    {
                        "test_id": sub_cid,
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": "tests/test_headers.py:L11-L15",
                        "evidence": "Iterates bad header values in a unittest subTest table.",
                    },
                    {
                        "test_id": custom_exc_cid,
                        "reason_type": "direct_assertion_or_return_conflict",
                        "source_ref": "tests/test_headers.py:L17-L19",
                        "evidence": "Asserts custom exception BadHeaderValue whose message contract changes.",
                    },
                    {
                        "test_id": single_cid,
                        "reason_type": "in_place_case_or_param_extension",
                        "source_ref": "tests/test_headers.py:L21-L22",
                        "evidence": "Single valid call with no contract coupling or table loop.",
                    },
                ],
                "structured_remove": [],
            }
            res = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=[],
                delta=delta,
                task_markdown=task_md,
                d_features_by_id=rows_by_id,
                displayed_candidate_ids=[loop_cid, sub_cid, custom_exc_cid, single_cid],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res["valid_add"], [sub_cid, custom_exc_cid, loop_cid])
            self.assertIn(single_cid, res["t12c_rejected_add"])


if __name__ == "__main__":
    unittest.main()
