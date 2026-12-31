"""Offline unit tests for `v5.6` Funnel FN-Rescue Suite (`AST Micro-Slice`, `Primary Card Promotion`, `Add-Only Wake`, `Budget Guard`)."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_EVIDENCE_PARENT = PROJECT_ROOT / "sdd-bench/scrapy-sdd/batch"
for _p in (str(PROJECT_ROOT), str(STATIC_EVIDENCE_PARENT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from experiment.openspec_routed.v52_structured_contract import (  # noqa: E402
    _v52_prompt_prefix_and_suffix,
    apply_v52_structured_delta,
    render_v52_selective_prompt_with_offsets,
    verify_assembled_v52_single_arm_prompt,
)
from experiment.openspec_routed.v56_funnel_fn_rescue_suite import (  # noqa: E402
    check_budget_before_wave,
    extract_test_ast_micro_slice,
    record_wave_measured_cost,
    render_micro_sliced_ondemand_menu,
    select_promoted_primary_cards_and_menu,
    should_wake_locked_task_add_only,
    splice_menu_onto_existing_w6_prompt,
)
from public_static_evidence import (  # noqa: E402
    DynamicCoverageHit,
    PreTaskCoChangeLedger,
    TaskDynamicTraceLedger,
    build_or_load_source_index,
    make_unavailable_dynamic_ledger,
)


class TestV56FunnelFNRescue(unittest.TestCase):
    def test_budget_guardrail_blocks_over_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            record_wave_measured_cost(
                output_root=out,
                wave_name="w1",
                ds_runs=40,
                glm_runs=40,
                ds_cny=3.2,
                glm_cny=6.4,
            )
            ok = check_budget_before_wave(output_root=out, wave_name="w2", ds_runs=30, glm_runs=20)
            self.assertLess(ok["prior_spent_cny"] + ok["estimated_wave_cny"], 95.0)

            record_wave_measured_cost(
                output_root=out,
                wave_name="huge",
                ds_runs=100,
                glm_runs=100,
                ds_cny=45.0,
                glm_cny=45.0,
            )
            with self.assertRaises(RuntimeError):
                check_budget_before_wave(output_root=out, wave_name="blocked", ds_runs=50, glm_runs=50)

    def test_ast_micro_slice_and_primary_card_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/__init__.py").write_text("", encoding="utf-8")
            (root / "pkg/codec.py").write_text(
                "def parse_header(raw: str, strict: bool = False) -> str:\n    return raw.strip()\n",
                encoding="utf-8",
            )
            (root / "tests/test_codec.py").write_text(
                "import pytest\n"
                "from pkg.codec import parse_header\n\n"
                "def test_p0_basic():\n"
                "    assert parse_header('a') == 'a'\n\n"
                "@pytest.mark.parametrize('val', ['', '  '])\n"
                "def test_promoted_dyn_strict(val):\n"
                "    with pytest.raises(ValueError):\n"
                "        parse_header(val, strict=True)\n\n"
                "def test_menu_extra_case():\n"
                "    assert parse_header(' x ', strict=False) == 'x'\n"
                + "".join(
                    f"\ndef test_filler_{i}():\n    assert {i} == {i}\n"
                    for i in range(1, 8)
                ),
                encoding="utf-8",
            )
            idx = build_or_load_source_index(root, use_disk_cache=False)
            c_p0 = "tests/test_codec.py::test_p0_basic"
            c_dyn = "tests/test_codec.py::test_promoted_dyn_strict"
            c_menu = "tests/test_codec.py::test_menu_extra_case"
            fillers = [f"tests/test_codec.py::test_filler_{i}" for i in range(1, 8)]

            ms = extract_test_ast_micro_slice(
                ws=root,
                index=idx,
                test_id=c_dyn,
                focal_tokens={"parse_header"},
            )
            self.assertIn("@parametrize(val)", ms)
            self.assertIn("parse_header", ms)
            self.assertIn("raises", ms)

            menu_txt, menu_b, ren_ids = render_micro_sliced_ondemand_menu(
                ws=root,
                index=idx,
                representative_files=["tests/test_codec.py"],
                menu_ids_by_file={"tests/test_codec.py": [c_dyn, c_menu]},
                menu_tags_by_id={c_dyn: ["D:4", "Tbl"], c_menu: ["D:4"]},
                primary_top8_set=set(),
                focal_tokens={"parse_header"},
                max_files=2,
                max_methods_per_file=3,
                max_micro_sliced_items=4,
                max_bytes=680,
            )
            self.assertLessEqual(menu_b, 680)
            self.assertIn("AST Micro-Slices", menu_txt)
            self.assertEqual(ren_ids, [c_dyn, c_menu])

            # Rule A (`|P0| >= 1`): Rule 1 slot liberation promotes `c_dyn` directly into `displayed_ids` with ZERO bottom menu!
            rows_by_id = {
                c_p0: {"test_id": c_p0, "ep_symbol_call": True, "a_local_assertion": True, "b_has_omitted_default": False},
            }
            dyn_hits = {
                c_dyn: DynamicCoverageHit(
                    test_id=c_dyn,
                    bridge_channel="D1_target_exec",
                    focal_prod_def="pkg/codec.py::parse_header",
                    covering_test_count=4,
                    min_call_depth=1,
                    seed_test_id="",
                    dynamic_score=13.5,
                    summary_tag="D:4",
                ),
                c_menu: DynamicCoverageHit(
                    test_id=c_menu,
                    bridge_channel="D1_target_exec",
                    focal_prod_def="pkg/codec.py::parse_header",
                    covering_test_count=4,
                    min_call_depth=1,
                    seed_test_id="",
                    dynamic_score=11.8,
                    summary_tag="D:4",
                ),
            }
            sel = select_promoted_primary_cards_and_menu(
                ws=root,
                index=idx,
                task_markdown="## Title\n\nValidate `strict` whitespace in `parse_header`\n",
                canonical_p0=[c_p0],
                base_top8_ids=[c_p0, *fillers],
                pool_rows_by_id=rows_by_id,
                cochange_ledger=None,
                indirect_hits_by_id={},
                dynamic_hits_by_id=dyn_hits,
                conv_profiles_by_id={},
                net_new_api_veto=False,
                has_inlined_issue=True,
            )
            self.assertFalse(sel["allow_remove"])
            self.assertNotIn(c_p0, sel["displayed_ids"])
            self.assertIn(c_dyn, sel["displayed_ids"])
            self.assertIn(c_dyn, sel["promoted_ids"])
            self.assertEqual(sel["menu_bytes"], 0)
            self.assertEqual(sel["menu_markdown"], "")

            # Rule A (`|P0| >= 1`, `allow_remove = True`): 100% untouched W6 cards & zero menu
            sel_rem = select_promoted_primary_cards_and_menu(
                ws=root,
                index=idx,
                task_markdown="## Title\n\nValidate `strict` whitespace in `parse_header`\n",
                canonical_p0=[c_p0],
                base_top8_ids=[c_p0, *fillers],
                pool_rows_by_id={c_p0: {"test_id": c_p0, "ep_symbol_call": False}},
                cochange_ledger=None,
                indirect_hits_by_id={},
                dynamic_hits_by_id=dyn_hits,
                conv_profiles_by_id={},
                net_new_api_veto=False,
                has_inlined_issue=True,
            )
            self.assertTrue(sel_rem["allow_remove"])
            self.assertFalse(sel_rem["prompt_changed"])
            self.assertEqual(sel_rem["displayed_ids"], [c_p0, *fillers])
            self.assertEqual(sel_rem["menu_bytes"], 0)

    def test_surgical_addonly_wake_gate_w_add1_and_w_add2(self) -> None:
        unavail = make_unavailable_dynamic_ledger("0" * 40, "test")
        # W-Add1: Empty P0 concentrated Top-8 -> wake
        w1, r1 = should_wake_locked_task_add_only(
            canonical_p0=[],
            base_top8_ids=["tests/test_a.py::test_1", "tests/test_a.py::test_2"],
            pool_rows_by_id={},
            net_new_api_veto=False,
            dynamic_hits_by_id={},
            dyn_ledger=unavail,
        )
        self.assertTrue(w1)
        self.assertEqual(r1, "W_Add1_locked_empty_p0_grounded")

        # Singleton P0 (`|P0| == 1`) without uncovered ultra-specific RQ4 D1 -> stays LOCKED (protects exact_p0!)
        w_lock, r_lock = should_wake_locked_task_add_only(
            canonical_p0=["tests/test_a.py::test_1"],
            base_top8_ids=["tests/test_b.py::test_2"],
            pool_rows_by_id={"tests/test_b.py::test_2": {"a_target_call_match": "exact_prod_binding"}},
            net_new_api_veto=False,
            dynamic_hits_by_id={},
            dyn_ledger=unavail,
        )
        self.assertFalse(w_lock)
        self.assertEqual(r_lock, "keep_locked")

        # W-Add2a: 2 <= |P0| <= 4 with cross-file `exact_prod_binding` -> wake!
        w2, r2 = should_wake_locked_task_add_only(
            canonical_p0=["tests/test_a.py::test_1", "tests/test_a.py::test_2"],
            base_top8_ids=["tests/test_b.py::test_partner"],
            pool_rows_by_id={"tests/test_b.py::test_partner": {"a_target_call_match": "exact_prod_binding"}},
            net_new_api_veto=False,
            dynamic_hits_by_id={},
            dyn_ledger=unavail,
        )
        self.assertTrue(w2)
        self.assertEqual(r2, "W_Add2_cross_file_exact_prod_partner")

        # Dropped W-Add2b: singleton P0 even with RQ4 D1 hit stays locked (zero exact_p0 trap!)
        dyn_l = TaskDynamicTraceLedger.from_dict(
            {
                "version": "v1",
                "source_kind": "test",
                "base_sha": "0" * 40,
                "collection_status": "ok",
                "target_test_files": ["tests/test_b.py"],
                "test_status_by_id": {"tests/test_b.py::test_d1": "complete"},
                "test_to_production_depths": {"tests/test_b.py::test_d1": {"pkg/a.py::foo": 1}},
                "production_to_tests": {"pkg/a.py::foo": ["tests/test_b.py::test_d1"]},
                "elapsed_seconds": 0.1,
                "diagnostic_note": "",
            }
        )
        w2b, r2b = should_wake_locked_task_add_only(
            canonical_p0=["tests/test_a.py::test_1"],
            base_top8_ids=["tests/test_a.py::test_1"],
            pool_rows_by_id={},
            net_new_api_veto=False,
            dynamic_hits_by_id={
                "tests/test_b.py::test_d1": DynamicCoverageHit(
                    test_id="tests/test_b.py::test_d1",
                    bridge_channel="D1_target_exec",
                    focal_prod_def="pkg/a.py::foo",
                    covering_test_count=2,
                    min_call_depth=1,
                    seed_test_id="",
                    dynamic_score=14.0,
                    summary_tag="D:2",
                )
            },
            dyn_ledger=dyn_l,
        )
        self.assertFalse(w2b)
        self.assertEqual(r2b, "keep_locked")

    def test_empty_p0_rule5_text_and_splice_offsets_and_t12cv31(self) -> None:
        _, suff_empty = _v52_prompt_prefix_and_suffix(
            task_markdown="Fix bug in `foo`",
            canonical_p0=[],
            allow_remove=False,
        )
        self.assertIn("Empty Initial Draft (`P0 == []`)", suff_empty)
        self.assertNotIn("Every method in `P0` has pre-verified direct target binding", suff_empty)

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pkg").mkdir()
            (root / "tests").mkdir()
            (root / "pkg/f.py").write_text("def foo(x=1):\n    return x\n", encoding="utf-8")
            (root / "tests/test_f.py").write_text(
                "from pkg.f import foo\n"
                "def test_p0():\n    assert foo() == 1\n"
                "def test_sib():\n    assert foo(2) == 2\n",
                encoding="utf-8",
            )
            ev = '```json\n{"locations":[{"test_id":"tests/test_f.py::test_p0"}],"relations":[]}\n```'
            ptxt, poff = render_v52_selective_prompt_with_offsets(
                routed_evidence_arm="S",
                task_markdown="Update `foo(x)` behavior",
                canonical_p0=[],
                evidence_block=ev,
                section_offsets={"base_json": (8, len(ev) - 4)},
                allow_remove=True,
            )
            orig_item = {
                "task_id": "t1",
                "canonical_p0": [],
                "routed_evidence_arm": "S",
                "displayed_candidate_ids": ["tests/test_f.py::test_p0"],
                "prompt_sha256_by_arm": {"V52": poff["full_prompt_sha256"]},
                "prompt_bytes_by_arm": {"V52": poff["total_bytes"]},
                "prompt_offsets_by_arm": {"V52": poff},
            }
            new_pb, rmeta = splice_menu_onto_existing_w6_prompt(
                orig_item=orig_item,
                orig_pb=ptxt.encode("utf-8"),
                allow_remove=False,
                menu_markdown="## Additional Multi-Modal Gap-Fill Candidates\n- [F1] `tests/test_f.py`:\n  * `test_sib` [L3-L4]",
                task_markdown="Update `foo(x)` behavior",
                canonical_p0=[],
                default_delta_contract_block="## Pre-Task Expected Behavioral Delta Specification\n- **Modification Obligation**: FV-Extension",
            )
            pf = root / "arm_V52/tasks/t1/prompt.txt"
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_bytes(new_pb)
            vres = verify_assembled_v52_single_arm_prompt(item=rmeta["item"], materials_dir=root)
            self.assertTrue(vres["ok"], vres)
            self.assertIn(b"Empty Initial Draft (`P0 == []`)", new_pb)
            self.assertIn(b"FV-Extension", new_pb)

            # T12c-v3.1: base_p0_ep_symbol_call=False allows legitimate P0 FP removal even if re-extracted ep_symbol_call=True
            res_rem = apply_v52_structured_delta(
                repo_root=root,
                canonical_p0=["tests/test_f.py::test_p0"],
                delta={
                    "add": [],
                    "remove": ["tests/test_f.py::test_p0"],
                    "structured_add": [],
                    "structured_remove": [
                        {
                            "test_id": "tests/test_f.py::test_p0",
                            "counterevidence_type": "scope_or_target_mismatch",
                            "source_ref": "tests/test_f.py:L2-L3",
                            "counterevidence": "Calls unrelated helper without target option.",
                        }
                    ],
                },
                task_markdown="Update `foo`",
                d_features_by_id={
                    "tests/test_f.py::test_p0": {
                        "test_id": "tests/test_f.py::test_p0",
                        "ep_symbol_call": True,
                        "base_p0_ep_symbol_call": False,
                    }
                },
                displayed_candidate_ids=["tests/test_f.py::test_p0"],
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=True,
                enable_extension_host_allowance=True,
            )
            self.assertEqual(res_rem["valid_remove"], ["tests/test_f.py::test_p0"])

            # Rule A deficit gate (v5.6.2): <= 1 P0 slot + >= 3 non-P0 exact_prod_binding slots preserves W6 untouched!
            idx_f = build_or_load_source_index(root, use_disk_cache=False)
            (root / "tests/test_f.py").write_text(
                "from pkg.f import foo\n"
                + "".join(f"def test_c{i}():\n    assert foo({i}) == {i}\n" for i in range(1, 10)),
                encoding="utf-8",
            )
            idx_f = build_or_load_source_index(root, use_disk_cache=False)
            c1 = "tests/test_f.py::test_c1"
            c_rest = [f"tests/test_f.py::test_c{i}" for i in range(2, 9)]
            c9 = "tests/test_f.py::test_c9"
            rich_rows = {
                c1: {"test_id": c1, "ep_symbol_call": True, "a_local_assertion": True, "b_has_omitted_default": False},
                **{c: {"test_id": c, "a_target_call_match": "exact_prod_binding", "ep_symbol_call": True} for c in c_rest[:4]},
            }
            sel_rich = select_promoted_primary_cards_and_menu(
                ws=root,
                index=idx_f,
                task_markdown="Update `foo`",
                canonical_p0=[c1],
                base_top8_ids=[c1, *c_rest],
                pool_rows_by_id=rich_rows,
                cochange_ledger=None,
                indirect_hits_by_id={},
                dynamic_hits_by_id={
                    c9: DynamicCoverageHit(
                        test_id=c9,
                        bridge_channel="D1_target_exec",
                        focal_prod_def="pkg/f.py::foo",
                        covering_test_count=2,
                        min_call_depth=1,
                        seed_test_id="",
                        dynamic_score=14.0,
                        summary_tag="D:2",
                    )
                },
                conv_profiles_by_id={},
                net_new_api_veto=False,
                has_inlined_issue=True,
                mode="woken_w6",
                orig_w6_arm="S+Repo",
            )
            self.assertFalse(sel_rich["allow_remove"])
            self.assertFalse(sel_rich["prompt_changed"])
            self.assertEqual(sel_rich["gate_reason"], "ruleA_rich_w6_exact_preserve")


if __name__ == "__main__":
    unittest.main()
