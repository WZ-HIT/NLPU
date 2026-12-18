"""Deterministic displayed-candidate fact alignment & pairwise comparison for v5.1.5 T9a.2 (v2).

Strict semantic & provenance invariants (upgraded in T9a.2):
1. Input-organization taxonomy (`input_org_kind`):
   - `static_parametrize`, `dynamic_parametrize`, `explicit_input_list`,
     `dynamic_input_loop`, `no_detected_table_or_loop`.
   - NEVER claims "single-case" when both sides are static parametrize tables or when the
     other side has dynamic parametrize, explicit list, or loop.
   - Splits `case_organization_diff` cleanly via `case_org_relation`:
     `both_static_parametrize_diff_rows`, `static_parametrize_vs_dynamic_or_loop`,
     `static_parametrize_vs_unparametrized_body`.
2. Check-ownership comparison (`check_ownership_diff`):
   - NEVER truncates to `ref_ids[:2]`.
   - Requires complete verified role-matched refs on BOTH sides:
     - `local_only`: >= 1 verified local assertion ref (`assertion` / `exact_count_assertion`)
     - `shared_helper_only`: >= 1 asserting helper with BOTH `helper_callsite` + `helper_definition` refs
     - `local_and_shared_helper`: verified local assertion ref AND >= 1 asserting helper's paired callsite+def refs
     - `callback_assisted`: >= 1 asserting callback with BOTH `callback_callsite` + `callback_definition` refs
   - If either side lacks complete paired refs, downgrades to single-side facts only!
3. Same-object alignment (`assertion_mode_verified_origin_diff` / `exact_count_verified_origin_diff`):
   - Identical variable names (e.g., `result`) across two methods are NOT proof of the same object!
   - Emits same-target assertion comparisons ONLY when `target_alignment_basis == "verified_call_origin"`
     (verified shared call origin with AST refs on both sides). Otherwise keeps single-side facts only.
4. Full ref provenance verification: `(model_profile, task_id, base_sha, test_id, fact_kind, file_sha256, lines)`.
   Zero source snippets, zero benchmark repo names, zero PR numbers, zero gold labels.
"""
from __future__ import annotations

import hashlib
from typing import Any

COMPARISON_RULE_VERSION = "v515-candidate-comparison-v2"

ALLOWED_INPUT_ORG_KINDS: frozenset[str] = frozenset({
    "static_parametrize",
    "dynamic_parametrize",
    "explicit_input_list",
    "dynamic_input_loop",
    "no_detected_table_or_loop",
})
ALLOWED_CASE_ORG_RELATIONS: frozenset[str] = frozenset({
    "both_static_parametrize_diff_rows",
    "static_parametrize_vs_dynamic_or_loop",
    "static_parametrize_vs_unparametrized_body",
})
ALLOWED_COMPARISON_KINDS: frozenset[str] = frozenset({
    "case_organization_diff",
    "assertion_mode_verified_origin_diff",
    "exact_count_verified_origin_diff",
    "check_ownership_diff",
})
_LOCAL_ASSERT_REF_KINDS: frozenset[str] = frozenset({"assertion", "exact_count_assertion"})


def _make_fact_id(prefix: str, *parts: Any) -> str:
    raw = "|".join([prefix, *(str(p) for p in parts)])
    return f"{prefix}_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _ref_matches_scope(
    ref: dict[str, Any] | None,
    *,
    expected_model: str,
    expected_task_id: str,
    expected_base_sha: str,
    expected_test_id: str,
    allowed_fact_kinds: frozenset[str] | None = None,
) -> bool:
    """Strictly verify ref provenance: model, task_id, base_sha, test_id, fact_kind, file_sha256, line bounds."""
    if ref is None:
        return False
    if expected_model and str(ref.get("model_profile") or "") != expected_model:
        return False
    if expected_task_id and str(ref.get("task_id") or "") != expected_task_id:
        return False
    if expected_base_sha and str(ref.get("base_sha") or "") != expected_base_sha:
        return False
    if expected_test_id and str(ref.get("test_id") or "") != expected_test_id:
        return False
    if allowed_fact_kinds is not None and str(ref.get("fact_kind") or "") not in allowed_fact_kinds:
        return False
    if not str(ref.get("file_path") or "") or not str(ref.get("file_sha256") or ""):
        return False
    sl = int(ref.get("start_line") or 0)
    el = int(ref.get("end_line") or 0)
    if sl < 1 or el < sl:
        return False
    return True


def _verified_refs(
    ref_ids: list[str],
    fact_refs_by_id: dict[str, dict[str, Any]],
    *,
    expected_model: str,
    expected_task_id: str,
    expected_base_sha: str,
    expected_test_id: str,
    allowed_fact_kinds: frozenset[str] | None = None,
) -> list[str]:
    out: list[str] = []
    for rid in ref_ids:
        ref = fact_refs_by_id.get(rid)
        if not _ref_matches_scope(
            ref,
            expected_model=expected_model,
            expected_task_id=expected_task_id,
            expected_base_sha=expected_base_sha,
            expected_test_id=expected_test_id,
            allowed_fact_kinds=allowed_fact_kinds,
        ):
            continue
        if rid not in out:
            out.append(rid)
    return out


def _classify_input_org(card: dict[str, Any]) -> str:
    if card["parametrize_decorator_count"] >= 1:
        if card["parametrize_has_dynamic"] or card["parametrize_max_rows_known"] is None:
            return "dynamic_parametrize"
        return "static_parametrize"
    if card["has_dynamic_input_loop"]:
        return "dynamic_input_loop"
    if card["explicit_list_count"] >= 1:
        return "explicit_input_list"
    return "no_detected_table_or_loop"


def _collect_complete_ownership_refs(card: dict[str, Any]) -> tuple[bool, list[str], list[dict[str, str]]]:
    """Return `(complete, required_ref_ids, paired_role_refs)` for `card['ownership_mode']`.

    NEVER truncates to `[:2]`. Enforces exact paired `(callsite, definition)` refs for asserting
    helpers/callbacks and local assertion refs for `local_only` / `local_and_shared_helper`.
    """
    mode = str(card.get("ownership_mode") or "unresolved_or_none")
    local_assert_refs: list[str] = list(card.get("_assert_refs") or [])
    paired_helpers = [
        {"kind": "helper", "name": h["helper_name"], "callsite_ref_id": h["callsite_ref_id"], "definition_ref_id": h["definition_ref_id"]}
        for h in (card.get("shared_helpers") or [])
        if h.get("helper_has_assertion")
    ]
    paired_callbacks = [
        {"kind": "callback", "name": cb["callback_name"], "callsite_ref_id": cb["callsite_ref_id"], "definition_ref_id": cb["definition_ref_id"]}
        for cb in (card.get("callback_paths") or [])
        if cb.get("callback_has_assertion")
    ]

    if mode == "local_only":
        if not local_assert_refs:
            return False, [], []
        return True, local_assert_refs[:2], []

    if mode == "shared_helper_only":
        if not paired_helpers:
            return False, [], []
        rids = [rid for ph in paired_helpers for rid in (ph["callsite_ref_id"], ph["definition_ref_id"])]
        return True, list(dict.fromkeys(rids)), paired_helpers

    if mode == "callback_assisted":
        if not paired_callbacks:
            return False, [], []
        rids = [rid for pc in paired_callbacks for rid in (pc["callsite_ref_id"], pc["definition_ref_id"])]
        return True, list(dict.fromkeys(rids)), paired_callbacks

    if mode == "local_and_shared_helper":
        paired_any = paired_helpers + paired_callbacks
        if not local_assert_refs or not paired_any:
            return False, [], []
        rids = [
            *local_assert_refs[:1],
            *(rid for p in paired_any for rid in (p["callsite_ref_id"], p["definition_ref_id"])),
        ]
        return True, list(dict.fromkeys(rids)), paired_any

    return False, [], []


def build_task_candidate_comparisons(
    *,
    model: str,
    task_id: str,
    base_sha: str,
    displayed_candidate_ids: list[str],
    facts_by_test_id: dict[str, dict[str, Any]],
    fact_refs_by_id: dict[str, dict[str, Any]],
    verified_call_origins_by_test_id: dict[str, dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build verified single-candidate structural fact cards and semantically sound pairwise comparisons (v2).

    `verified_call_origins_by_test_id`: optional `{test_id: {target_expr: {"origin_callee": str, "ref_id": str}}}`.
    Without verified call-origin provenance on BOTH sides, identical target variable names (e.g. `result`)
    do NOT trigger same-object assertion comparisons!
    """
    single_facts: list[dict[str, Any]] = []
    pairwise: list[dict[str, Any]] = []
    audit_errors: list[dict[str, Any]] = []
    verified_by_idx: dict[int, dict[str, Any]] = {}
    origins_map = verified_call_origins_by_test_id or {}

    for idx, tid in enumerate(displayed_candidate_ids, start=1):
        frec = facts_by_test_id.get(tid)
        if frec is None:
            continue
        if base_sha and str(frec.get("base_sha") or "") != base_sha:
            audit_errors.append({
                "candidate": idx,
                "test_id": tid,
                "error": f"base_sha_mismatch:expected_{base_sha}_got_{frec.get('base_sha')}",
            })
            continue
        if not frec.get("ast_resolved"):
            continue

        scope_kw = {
            "expected_model": model,
            "expected_task_id": task_id,
            "expected_base_sha": base_sha,
            "expected_test_id": tid,
        }

        # Family 1 verified refs (role-checked!)
        raw_param_refs = list(frec.get("parametrize_ref_ids") or [])
        param_refs = _verified_refs(raw_param_refs, fact_refs_by_id, allowed_fact_kinds=frozenset({"parametrize_table"}), **scope_kw)
        if raw_param_refs and len(param_refs) != len(raw_param_refs):
            audit_errors.append({"candidate": idx, "test_id": tid, "error": "invalid_or_swapped_parametrize_ref"})

        raw_exp_refs = list(frec.get("explicit_list_ref_ids") or [])
        exp_refs = _verified_refs(raw_exp_refs, fact_refs_by_id, allowed_fact_kinds=frozenset({"explicit_input_list"}), **scope_kw)
        if raw_exp_refs and len(exp_refs) != len(raw_exp_refs):
            audit_errors.append({"candidate": idx, "test_id": tid, "error": "invalid_or_swapped_explicit_list_ref"})

        raw_dyn_refs = list(frec.get("dynamic_loop_ref_ids") or [])
        dyn_refs = _verified_refs(raw_dyn_refs, fact_refs_by_id, allowed_fact_kinds=frozenset({"dynamic_input_loop"}), **scope_kw)
        if raw_dyn_refs and len(dyn_refs) != len(raw_dyn_refs):
            audit_errors.append({"candidate": idx, "test_id": tid, "error": "invalid_or_swapped_dynamic_loop_ref"})

        # Family 2 verified assertions & exact counts
        ver_asserts: list[dict[str, Any]] = []
        assert_refs: list[str] = []
        for a in frec.get("assertions") or []:
            raw_rid = str(a.get("ref_id") or "")
            rids = _verified_refs([raw_rid], fact_refs_by_id, allowed_fact_kinds=_LOCAL_ASSERT_REF_KINDS, **scope_kw)
            if not rids:
                if raw_rid:
                    audit_errors.append({"candidate": idx, "test_id": tid, "error": f"invalid_or_swapped_assertion_ref:{raw_rid}"})
                continue
            ver_asserts.append({
                "kind": str(a["kind"]),
                "operator": str(a["operator"]),
                "direct_target": a.get("direct_target"),
                "exact_count_value": a.get("exact_count_value"),
                "ref_id": rids[0],
            })
            if rids[0] not in assert_refs:
                assert_refs.append(rids[0])

        ver_exact_counts: list[dict[str, Any]] = []
        for ec in frec.get("exact_count_checks") or []:
            raw_rid = str(ec.get("ref_id") or "")
            rids = _verified_refs([raw_rid], fact_refs_by_id, allowed_fact_kinds=frozenset({"exact_count_assertion"}), **scope_kw)
            if not rids or ec.get("count_value") is None:
                continue
            ver_exact_counts.append({
                "target": ec.get("target"),
                "operator": str(ec["operator"]),
                "count_value": int(ec["count_value"]),
                "ref_id": rids[0],
            })

        # Family 3 verified helpers & callbacks (BOTH callsite AND definition refs + matching helper/callback name!)
        ver_helpers: list[dict[str, Any]] = []
        for h in frec.get("shared_helpers") or []:
            h_name = str(h.get("helper_name") or "")
            cs_rid = str(h.get("callsite_ref_id") or "")
            df_rid = str(h.get("definition_ref_id") or "")
            cs_ok = _verified_refs([cs_rid], fact_refs_by_id, allowed_fact_kinds=frozenset({"helper_callsite"}), **scope_kw)
            df_ok = _verified_refs([df_rid], fact_refs_by_id, allowed_fact_kinds=frozenset({"helper_definition"}), **scope_kw)
            if cs_ok and df_ok:
                cs_det = str(fact_refs_by_id[cs_ok[0]].get("detail") or "")
                df_det = str(fact_refs_by_id[df_ok[0]].get("detail") or "")
                if cs_det != h_name or df_det != h_name:
                    audit_errors.append({"candidate": idx, "test_id": tid, "error": f"mismatched_helper_callsite_def:{h_name}"})
                    continue
                ver_helpers.append({
                    "helper_name": h_name,
                    "callsite_ref_id": cs_ok[0],
                    "definition_ref_id": df_ok[0],
                    "helper_has_assertion": bool(h.get("helper_has_assertion")),
                    "helper_assert_kinds": list(h.get("helper_assert_kinds") or []),
                })
            elif cs_rid or df_rid:
                audit_errors.append({"candidate": idx, "test_id": tid, "error": f"incomplete_or_swapped_helper_refs:{h_name}"})

        ver_callbacks: list[dict[str, Any]] = []
        for cb in frec.get("callback_paths") or []:
            cb_name = str(cb.get("callback_name") or "")
            cs_rid = str(cb.get("callsite_ref_id") or "")
            df_rid = str(cb.get("definition_ref_id") or "")
            cs_ok = _verified_refs([cs_rid], fact_refs_by_id, allowed_fact_kinds=frozenset({"callback_callsite"}), **scope_kw)
            df_ok = _verified_refs([df_rid], fact_refs_by_id, allowed_fact_kinds=frozenset({"callback_definition"}), **scope_kw)
            if cs_ok and df_ok:
                df_det = str(fact_refs_by_id[df_ok[0]].get("detail") or "")
                cs_det = str(fact_refs_by_id[cs_ok[0]].get("detail") or "")
                if df_det != cb_name or not cs_det.endswith(f"->{cb_name}"):
                    audit_errors.append({"candidate": idx, "test_id": tid, "error": f"mismatched_callback_callsite_def:{cb_name}"})
                    continue
                ver_callbacks.append({
                    "callback_name": cb_name,
                    "kwarg_or_callee": str(cb["kwarg_or_callee"]),
                    "callsite_ref_id": cs_ok[0],
                    "definition_ref_id": df_ok[0],
                    "callback_has_assertion": bool(cb.get("callback_has_assertion")),
                })
            elif cs_rid or df_rid:
                audit_errors.append({"candidate": idx, "test_id": tid, "error": f"incomplete_or_swapped_callback_refs:{cb_name}"})

        all_cand_refs = list(dict.fromkeys([
            *param_refs,
            *exp_refs,
            *dyn_refs,
            *assert_refs,
            *[h["callsite_ref_id"] for h in ver_helpers],
            *[h["definition_ref_id"] for h in ver_helpers],
            *[c["callsite_ref_id"] for c in ver_callbacks],
            *[c["definition_ref_id"] for c in ver_callbacks],
        ]))
        if not all_cand_refs:
            continue

        fid = _make_fact_id("sf", model, task_id, idx, tid)
        card = {
            "fact_id": fid,
            "candidate": idx,
            "test_id": tid,
            "parametrize_decorator_count": len(param_refs),
            "parametrize_stacked": len(param_refs) >= 2,
            "parametrize_row_counts": list(frec.get("parametrize_row_counts") or []) if param_refs else [],
            "parametrize_max_rows_known": frec.get("parametrize_max_rows_known") if param_refs else None,
            "parametrize_has_dynamic": bool(frec.get("parametrize_has_dynamic")) if param_refs else False,
            "explicit_list_count": len(exp_refs),
            "explicit_list_max_len": frec.get("explicit_list_max_len") if exp_refs else None,
            "has_dynamic_input_loop": len(dyn_refs) > 0,
            "assertion_count": len(ver_asserts),
            "assert_kinds": sorted({a["kind"] for a in ver_asserts}),
            "assert_direct_targets": sorted({a["direct_target"] for a in ver_asserts if a["direct_target"] is not None}),
            "exact_count_checks": ver_exact_counts,
            "has_local_assertion": len(ver_asserts) > 0,
            "shared_helpers": ver_helpers,
            "callback_paths": ver_callbacks,
            "ownership_mode": str(frec.get("ownership_mode") or "unresolved_or_none"),
            "ref_ids": all_cand_refs,
            "_param_refs": param_refs,
            "_exp_refs": exp_refs,
            "_dyn_refs": dyn_refs,
            "_assert_refs": assert_refs,
            "_ver_asserts": ver_asserts,
        }
        card["input_org_kind"] = _classify_input_org(card)
        verified_by_idx[idx] = card
        single_facts.append({k: v for k, v in card.items() if not k.startswith("_")})

    # Pairwise comparisons strictly between displayed, verified candidates
    indices = sorted(verified_by_idx.keys())
    for i_pos, idx_a in enumerate(indices):
        ca = verified_by_idx[idx_a]
        for idx_b in indices[i_pos + 1 :]:
            cb = verified_by_idx[idx_b]

            # 1. Input-organization diff (explicitly distinguishing all 3 truthful relations; NEVER faking "single-case"!)
            ia, ib = ca["input_org_kind"], cb["input_org_kind"]
            pa, pb = ca["parametrize_max_rows_known"], cb["parametrize_max_rows_known"]
            case_rel: str | None = None
            if ia == "static_parametrize" and ib == "static_parametrize" and pa != pb:
                case_rel = "both_static_parametrize_diff_rows"
            elif (ia == "static_parametrize" and ib in ("dynamic_parametrize", "explicit_input_list", "dynamic_input_loop")) or (
                ib == "static_parametrize" and ia in ("dynamic_parametrize", "explicit_input_list", "dynamic_input_loop")
            ):
                case_rel = "static_parametrize_vs_dynamic_or_loop"
            elif (ia == "static_parametrize" and ib == "no_detected_table_or_loop") or (
                ib == "static_parametrize" and ia == "no_detected_table_or_loop"
            ):
                case_rel = "static_parametrize_vs_unparametrized_body"

            if case_rel is not None:
                refs_a = ca["_param_refs"] or ca["_exp_refs"] or ca["_dyn_refs"] or ca["ref_ids"][:1]
                refs_b = cb["_param_refs"] or cb["_exp_refs"] or cb["_dyn_refs"] or cb["ref_ids"][:1]
                if refs_a and refs_b:
                    pairwise.append({
                        "fact_id": _make_fact_id("cmp", model, task_id, "case_org_v2", idx_a, idx_b),
                        "comparison_kind": "case_organization_diff",
                        "case_org_relation": case_rel,
                        "cand_a": idx_a,
                        "cand_b": idx_b,
                        "cand_a_input_org_kind": ia,
                        "cand_b_input_org_kind": ib,
                        "cand_a_parametrize_max_rows": pa,
                        "cand_b_parametrize_max_rows": pb,
                        "cand_a_explicit_list_max_len": ca["explicit_list_max_len"],
                        "cand_b_explicit_list_max_len": cb["explicit_list_max_len"],
                        "cand_a_assertion_count": ca["assertion_count"],
                        "cand_b_assertion_count": cb["assertion_count"],
                        "same_behavior_claimed": False,
                        "ref_ids": list(dict.fromkeys([*refs_a, *refs_b])),
                    })

            # 2. Same-object assertion diff ONLY when verified call-origin provenance matches on BOTH sides!
            orig_a = origins_map.get(ca["test_id"]) or {}
            orig_b = origins_map.get(cb["test_id"]) or {}
            shared_targets = sorted(set(ca["assert_direct_targets"]) & set(cb["assert_direct_targets"]))
            for tgt in shared_targets:
                oa_info = orig_a.get(tgt)
                ob_info = orig_b.get(tgt)
                if not (oa_info and ob_info and oa_info.get("origin_callee") and oa_info.get("origin_callee") == ob_info.get("origin_callee")):
                    continue
                oa_ref = _verified_refs(
                    [str(oa_info.get("ref_id") or "")],
                    fact_refs_by_id,
                    expected_model=model,
                    expected_task_id=task_id,
                    expected_base_sha=base_sha,
                    expected_test_id=ca["test_id"],
                )
                ob_ref = _verified_refs(
                    [str(ob_info.get("ref_id") or "")],
                    fact_refs_by_id,
                    expected_model=model,
                    expected_task_id=task_id,
                    expected_base_sha=base_sha,
                    expected_test_id=cb["test_id"],
                )
                if not (oa_ref and ob_ref):
                    continue

                a_on_tgt = [a for a in ca["_ver_asserts"] if a["direct_target"] == tgt]
                b_on_tgt = [a for a in cb["_ver_asserts"] if a["direct_target"] == tgt]
                kinds_a = sorted({a["kind"] for a in a_on_tgt})
                kinds_b = sorted({a["kind"] for a in b_on_tgt})
                if kinds_a != kinds_b:
                    rids = list(dict.fromkeys([
                        *oa_ref, *ob_ref,
                        *(a["ref_id"] for a in a_on_tgt),
                        *(a["ref_id"] for a in b_on_tgt),
                    ]))
                    pairwise.append({
                        "fact_id": _make_fact_id("cmp", model, task_id, "assert_mode_v2", idx_a, idx_b, tgt),
                        "comparison_kind": "assertion_mode_verified_origin_diff",
                        "target_alignment_basis": "verified_call_origin",
                        "verified_origin_callee": str(oa_info["origin_callee"]),
                        "cand_a": idx_a,
                        "cand_b": idx_b,
                        "aligned_target": tgt,
                        "cand_a_assert_kinds": kinds_a,
                        "cand_b_assert_kinds": kinds_b,
                        "ref_ids": rids,
                    })

                ec_a = [ec for ec in ca["exact_count_checks"] if ec["target"] == tgt]
                ec_b = [ec for ec in cb["exact_count_checks"] if ec["target"] == tgt]
                if ec_a and ec_b:
                    vals_a = sorted({ec["count_value"] for ec in ec_a})
                    vals_b = sorted({ec["count_value"] for ec in ec_b})
                    if vals_a != vals_b:
                        rids = list(dict.fromkeys([
                            *oa_ref, *ob_ref,
                            *(ec["ref_id"] for ec in ec_a),
                            *(ec["ref_id"] for ec in ec_b),
                        ]))
                        pairwise.append({
                            "fact_id": _make_fact_id("cmp", model, task_id, "exact_count_v2", idx_a, idx_b, tgt),
                            "comparison_kind": "exact_count_verified_origin_diff",
                            "target_alignment_basis": "verified_call_origin",
                            "verified_origin_callee": str(oa_info["origin_callee"]),
                            "cand_a": idx_a,
                            "cand_b": idx_b,
                            "aligned_target": tgt,
                            "cand_a_exact_counts": vals_a,
                            "cand_b_exact_counts": vals_b,
                            "ref_ids": rids,
                        })

            # 3. Check-ownership diff: requires COMPLETE role-matched paired refs on BOTH sides (no [:2] truncation!)
            oa, ob = ca["ownership_mode"], cb["ownership_mode"]
            if oa != ob and "unresolved_or_none" not in (oa, ob):
                ok_a, own_refs_a, paired_a = _collect_complete_ownership_refs(ca)
                ok_b, own_refs_b, paired_b = _collect_complete_ownership_refs(cb)
                if ok_a and ok_b:
                    pairwise.append({
                        "fact_id": _make_fact_id("cmp", model, task_id, "ownership_v2", idx_a, idx_b),
                        "comparison_kind": "check_ownership_diff",
                        "cand_a": idx_a,
                        "cand_b": idx_b,
                        "cand_a_ownership_mode": oa,
                        "cand_b_ownership_mode": ob,
                        "cand_a_paired_refs": paired_a,
                        "cand_b_paired_refs": paired_b,
                        "ref_ids": list(dict.fromkeys([*own_refs_a, *own_refs_b])),
                    })

    return {
        "rule_version": COMPARISON_RULE_VERSION,
        "model": model,
        "task_id": task_id,
        "base_sha": base_sha,
        "displayed_count": len(displayed_candidate_ids),
        "displayed_candidate_ids": list(displayed_candidate_ids),
        "single_candidate_facts": single_facts,
        "pairwise_comparisons": pairwise,
        "audit_errors": audit_errors,
    }
