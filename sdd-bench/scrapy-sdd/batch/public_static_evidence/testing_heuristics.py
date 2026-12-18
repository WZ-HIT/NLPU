"""Conditional verification check directives & strict semantic verifier for v5.1.5 T9a.2 (v2).

Strict architectural boundaries:
1. Directives contain ONLY frozen `template_id`, `clause_id`, 1-based `candidate_indices`,
   dependent `fact_ids`, and verified `ref_ids` (ZERO free-text prose, ZERO source snippets,
   ZERO benchmark repo hardcoding).
2. `blocked_by_audit_errors`: if `comparison_bundle['audit_errors']` is non-empty, package
   publication is BLOCKED (`blocked_by_audit_errors = True`, `directives = []`), kept strictly
   separate from natural `fallback_to_previous_layer` (when clean facts simply yield no
   applicable directive).
3. Semantic & provenance verifier (`validate_comparison_and_heuristics`):
   - Checks `(model, task_id, base_sha, test_id, fact_kind, file_sha256, lines, candidate_index)`
     on every ref.
   - Rejects swapped method refs, mismatched helper/callback callsite-vs-definition pairs,
     incomplete ownership refs, unverified same-object claims, and unsupported case-org templates.
"""
from __future__ import annotations

import hashlib
from typing import Any

from .candidate_comparison import (
    ALLOWED_CASE_ORG_RELATIONS,
    ALLOWED_INPUT_ORG_KINDS,
    _LOCAL_ASSERT_REF_KINDS,
    _ref_matches_scope,
)

HEURISTICS_RULE_VERSION = "v515-testing-heuristics-v3"

# Frozen v3 catalog of semantically exact templates & clauses (no "this table" for lists/loops!)
FROZEN_HEURISTIC_TEMPLATES: dict[str, tuple[str, ...]] = {
    "H_CASE_ORG_COMPARE": (
        "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES",
        "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP",
        "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_UNPARAMETRIZED_BODY",
        "CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE",
        "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE",
    ),
    "H_ASSERT_MODE_VERIFIED_ORIGIN": (
        "CLAUSE_COMPARE_ASSERT_STRENGTH_VERIFIED_ORIGIN",
        "CLAUSE_COMPARE_EXACT_COUNT_VERIFIED_ORIGIN",
    ),
    "H_CHECK_OWNERSHIP_BOUNDARY": (
        "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP",
        "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK",
    ),
}

# Explicit mapping from clause_id -> allowed Repo F-line template IDs (prevents wrong-type F linking!)
REQUIRED_FACT_TEMPLATES_BY_CLAUSE: dict[str, tuple[str, ...]] = {
    "CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE": ("F_INPUT_STATIC_PARAM",),
    "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE": ("F_INPUT_EXPLICIT_LIST",),
    "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES": ("F_CMP_TWO_STATIC_PARAM",),
    "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP": ("F_CMP_PARAM_VS_DYN",),
    "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_UNPARAMETRIZED_BODY": ("F_CMP_PARAM_VS_UNPARAM",),
    "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP": ("F_OWNERSHIP_SHARED", "F_OWNERSHIP_CALLBACK"),
    "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK": ("F_CMP_OWNERSHIP",),
}

_MAX_DIRECTIVES_PER_TASK = 8


def _make_directive_id(template_id: str, clause_id: str, cands: list[int], fact_ids: list[str]) -> str:
    raw = f"{template_id}|{clause_id}|{cands}|{fact_ids}"
    return "hd_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_testing_heuristics(
    *,
    comparison_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
    max_directives: int | None = _MAX_DIRECTIVES_PER_TASK,
) -> dict[str, Any]:
    """Generate frozen-template conditional check directives strictly from verified v2 `comparison_bundle`."""
    model = str(comparison_bundle.get("model") or "")
    task_id = str(comparison_bundle.get("task_id") or "")
    base_sha = str(comparison_bundle.get("base_sha") or "")
    disp_ids: list[str] = list(comparison_bundle.get("displayed_candidate_ids") or [])
    audit_errs = list(comparison_bundle.get("audit_errors") or [])

    # Audit errors BLOCK publication cleanly (distinct from natural fallback!)
    if audit_errs:
        return {
            "rule_version": HEURISTICS_RULE_VERSION,
            "model": model,
            "task_id": task_id,
            "base_sha": base_sha,
            "blocked_by_audit_errors": True,
            "audit_error_count": len(audit_errs),
            "fallback_to_previous_layer": False,
            "directives": [],
        }

    single_facts: list[dict[str, Any]] = list(comparison_bundle.get("single_candidate_facts") or [])
    pairwise: list[dict[str, Any]] = list(comparison_bundle.get("pairwise_comparisons") or [])
    idx_to_tid = {int(sf["candidate"]): str(sf["test_id"]) for sf in single_facts}
    if disp_ids:
        for i, cid in enumerate(disp_ids, start=1):
            idx_to_tid.setdefault(i, cid)

    def _refs_valid_for_cands(ref_ids: list[str], cands: list[int]) -> bool:
        if not ref_ids:
            return False
        allowed_tids = {idx_to_tid[c] for c in cands if c in idx_to_tid}
        for rid in ref_ids:
            ref = fact_refs_by_id.get(rid)
            if ref is None:
                return False
            tid_r = str(ref.get("test_id") or "")
            if allowed_tids and tid_r not in allowed_tids:
                return False
            if not _ref_matches_scope(
                ref,
                expected_model=model,
                expected_task_id=task_id,
                expected_base_sha=base_sha,
                expected_test_id=tid_r,
            ):
                return False
        return True

    directives: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, tuple[int, ...]]] = set()

    def _add(
        template_id: str,
        clause_id: str,
        cands: list[int],
        fact_ids: list[str],
        ref_ids: list[str],
        context_ref_ids: list[str] | None = None,
    ) -> None:
        if max_directives is not None and len(directives) >= max_directives:
            return
        if template_id not in FROZEN_HEURISTIC_TEMPLATES or clause_id not in FROZEN_HEURISTIC_TEMPLATES[template_id]:
            return
        if not fact_ids or not _refs_valid_for_cands(ref_ids, cands):
            return
        key = (template_id, clause_id, tuple(cands))
        if key in seen_keys:
            return
        seen_keys.add(key)
        min_refs = list(dict.fromkeys(ref_ids))
        ctx_refs = [r for r in dict.fromkeys(context_ref_ids or []) if r not in min_refs]
        directives.append({
            "directive_id": _make_directive_id(template_id, clause_id, cands, fact_ids),
            "template_id": template_id,
            "clause_id": clause_id,
            "required_fact_templates": list(REQUIRED_FACT_TEMPLATES_BY_CLAUSE.get(clause_id) or ()),
            "candidate_indices": list(cands),
            "fact_ids": list(fact_ids),
            "ref_ids": min_refs,
            "context_ref_ids": ctx_refs,
        })

    # 1. Pairwise comparisons (strictly mapped to semantically exact v3 clauses!)
    for cmp_obj in pairwise:
        ckind = str(cmp_obj.get("comparison_kind") or "")
        cands = [int(cmp_obj["cand_a"]), int(cmp_obj["cand_b"])]
        fids = [str(cmp_obj["fact_id"])]
        rids = list(cmp_obj.get("ref_ids") or [])
        if ckind == "assertion_mode_verified_origin_diff" and cmp_obj.get("target_alignment_basis") == "verified_call_origin":
            _add("H_ASSERT_MODE_VERIFIED_ORIGIN", "CLAUSE_COMPARE_ASSERT_STRENGTH_VERIFIED_ORIGIN", cands, fids, rids)
        elif ckind == "exact_count_verified_origin_diff" and cmp_obj.get("target_alignment_basis") == "verified_call_origin":
            _add("H_ASSERT_MODE_VERIFIED_ORIGIN", "CLAUSE_COMPARE_EXACT_COUNT_VERIFIED_ORIGIN", cands, fids, rids)
        elif ckind == "case_organization_diff":
            rel = str(cmp_obj.get("case_org_relation") or "")
            if rel == "both_static_parametrize_diff_rows":
                _add("H_CASE_ORG_COMPARE", "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES", cands, fids, rids)
            elif rel == "static_parametrize_vs_dynamic_or_loop":
                _add("H_CASE_ORG_COMPARE", "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP", cands, fids, rids)
            elif rel == "static_parametrize_vs_unparametrized_body":
                _add("H_CASE_ORG_COMPARE", "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_UNPARAMETRIZED_BODY", cands, fids, rids)
        elif ckind == "check_ownership_diff":
            _add("H_CHECK_OWNERSHIP_BOUNDARY", "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK", cands, fids, rids)

    # 2. Single-candidate structural safeguards (minimal necessary ref_ids ONLY; background refs in context_ref_ids!)
    for sf in single_facts:
        idx = int(sf["candidate"])
        fids = [str(sf["fact_id"])]
        all_rids = list(sf.get("ref_ids") or [])
        org = str(sf.get("input_org_kind") or "no_detected_table_or_loop")

        if org == "static_parametrize" and (sf.get("parametrize_max_rows_known") or 0) >= 3:
            p_refs = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
            if p_refs:
                _add("H_CASE_ORG_COMPARE", "CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE", [idx], fids, p_refs, context_ref_ids=all_rids)
        elif org == "explicit_input_list" and (sf.get("explicit_list_max_len") or 0) >= 3:
            e_refs = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "explicit_input_list"]
            if e_refs:
                _add("H_CASE_ORG_COMPARE", "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE", [idx], fids, e_refs, context_ref_ids=all_rids)

        if sf.get("ownership_mode") in ("shared_helper_only", "callback_assisted"):
            hc_refs: list[str] = []
            for h in sf.get("shared_helpers") or []:
                if h.get("helper_has_assertion"):
                    hc_refs.extend([str(h["callsite_ref_id"]), str(h["definition_ref_id"])])
            for cb in sf.get("callback_paths") or []:
                if cb.get("callback_has_assertion"):
                    hc_refs.extend([str(cb["callsite_ref_id"]), str(cb["definition_ref_id"])])
            if hc_refs:
                _add("H_CHECK_OWNERSHIP_BOUNDARY", "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP", [idx], fids, hc_refs, context_ref_ids=all_rids)

    fallback = (len(directives) == 0)
    return {
        "rule_version": HEURISTICS_RULE_VERSION,
        "model": model,
        "task_id": task_id,
        "base_sha": base_sha,
        "blocked_by_audit_errors": False,
        "audit_error_count": 0,
        "fallback_to_previous_layer": fallback,
        "directives": directives,
    }


def _verify_paired_ownership_side(
    *,
    mode: str,
    side_test_id: str,
    ref_ids_set: set[str],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> str | None:
    """Verify that `ref_ids_set` contains complete role-matched refs for `side_test_id` under `mode`."""
    side_refs = [fact_refs_by_id[rid] for rid in ref_ids_set if rid in fact_refs_by_id and str(fact_refs_by_id[rid].get("test_id") or "") == side_test_id]
    has_local = any(str(r.get("fact_kind") or "") in _LOCAL_ASSERT_REF_KINDS for r in side_refs)

    helper_cs = {str(r.get("detail") or "") for r in side_refs if r.get("fact_kind") == "helper_callsite"}
    helper_df = {str(r.get("detail") or "") for r in side_refs if r.get("fact_kind") == "helper_definition"}
    has_paired_helper = bool(helper_cs & helper_df)

    cb_cs = {str(r.get("detail") or "").split("->", 1)[-1] for r in side_refs if r.get("fact_kind") == "callback_callsite" and "->" in str(r.get("detail") or "")}
    cb_df = {str(r.get("detail") or "") for r in side_refs if r.get("fact_kind") == "callback_definition"}
    has_paired_cb = bool(cb_cs & cb_df)

    if mode == "local_only":
        return None if has_local else f"missing_local_assert_ref_for_{side_test_id}"
    if mode == "shared_helper_only":
        return None if has_paired_helper else f"missing_paired_helper_callsite_def_for_{side_test_id}"
    if mode == "callback_assisted":
        return None if has_paired_cb else f"missing_paired_callback_callsite_def_for_{side_test_id}"
    if mode == "local_and_shared_helper":
        if not has_local:
            return f"missing_local_assert_ref_for_mixed_{side_test_id}"
        if not (has_paired_helper or has_paired_cb):
            return f"missing_paired_helper_or_cb_ref_for_mixed_{side_test_id}"
        return None
    return f"unsupported_ownership_mode:{mode}"


def validate_comparison_and_heuristics(
    *,
    comparison_bundle: dict[str, Any],
    heuristics_bundle: dict[str, Any],
    displayed_count: int,
    expected_base_sha: str,
    fact_refs_by_id: dict[str, dict[str, Any]],
    expected_model: str = "",
    expected_task_id: str = "",
    displayed_candidate_ids: list[str] | None = None,
) -> list[str]:
    """Fail-closed semantic & provenance verifier for T9a.2."""
    errors: list[str] = []
    model = expected_model or str(comparison_bundle.get("model") or "")
    task_id = expected_task_id or str(comparison_bundle.get("task_id") or "")
    disp_list = list(displayed_candidate_ids or comparison_bundle.get("displayed_candidate_ids") or [])

    if expected_base_sha and str(comparison_bundle.get("base_sha") or "") != expected_base_sha:
        errors.append("comparison_base_sha_mismatch")
    if expected_base_sha and str(heuristics_bundle.get("base_sha") or "") != expected_base_sha:
        errors.append("heuristics_base_sha_mismatch")
    if comparison_bundle.get("audit_errors"):
        errors.append(f"comparison_has_{len(comparison_bundle['audit_errors'])}_audit_errors")

    sf_by_id: dict[str, dict[str, Any]] = {}
    sf_by_idx: dict[int, dict[str, Any]] = {}
    cmp_by_id: dict[str, dict[str, Any]] = {}

    for sf in comparison_bundle.get("single_candidate_facts") or []:
        c = int(sf.get("candidate", 0))
        if not (1 <= c <= displayed_count):
            errors.append(f"single_fact_oob_candidate:{c}")
            continue
        tid = str(sf.get("test_id") or "")
        if disp_list and len(disp_list) >= c and disp_list[c - 1] != tid:
            errors.append(f"single_fact_candidate_test_id_mismatch:{c}:{tid}!={disp_list[c - 1]}")
        fid = str(sf.get("fact_id") or "")
        if not fid:
            errors.append("single_fact_missing_fact_id")
        else:
            sf_by_id[fid] = sf
        sf_by_idx[c] = sf
        for rid in sf.get("ref_ids") or []:
            if not _ref_matches_scope(
                fact_refs_by_id.get(rid),
                expected_model=model,
                expected_task_id=task_id,
                expected_base_sha=expected_base_sha,
                expected_test_id=tid,
            ):
                errors.append(f"single_fact_invalid_or_swapped_ref:{rid}")

    for cmp_obj in comparison_bundle.get("pairwise_comparisons") or []:
        ca, cb = int(cmp_obj.get("cand_a", 0)), int(cmp_obj.get("cand_b", 0))
        if not (1 <= ca <= displayed_count and 1 <= cb <= displayed_count and ca != cb):
            errors.append(f"pairwise_oob_candidates:{ca},{cb}")
            continue
        fid = str(cmp_obj.get("fact_id") or "")
        if not fid:
            errors.append("pairwise_missing_fact_id")
        else:
            cmp_by_id[fid] = cmp_obj
        tid_a = str((sf_by_idx.get(ca) or {}).get("test_id") or (disp_list[ca - 1] if len(disp_list) >= ca else ""))
        tid_b = str((sf_by_idx.get(cb) or {}).get("test_id") or (disp_list[cb - 1] if len(disp_list) >= cb else ""))
        rids = list(cmp_obj.get("ref_ids") or [])
        if not rids:
            errors.append(f"pairwise_missing_refs:{fid}")
        for rid in rids:
            ref = fact_refs_by_id.get(rid)
            ok_a = _ref_matches_scope(ref, expected_model=model, expected_task_id=task_id, expected_base_sha=expected_base_sha, expected_test_id=tid_a)
            ok_b = _ref_matches_scope(ref, expected_model=model, expected_task_id=task_id, expected_base_sha=expected_base_sha, expected_test_id=tid_b)
            if not (ok_a or ok_b):
                errors.append(f"pairwise_invalid_or_swapped_ref:{rid}")

        ckind = str(cmp_obj.get("comparison_kind") or "")
        if ckind == "case_organization_diff":
            rel = str(cmp_obj.get("case_org_relation") or "")
            ia, ib = str(cmp_obj.get("cand_a_input_org_kind") or ""), str(cmp_obj.get("cand_b_input_org_kind") or "")
            if rel not in ALLOWED_CASE_ORG_RELATIONS or ia not in ALLOWED_INPUT_ORG_KINDS or ib not in ALLOWED_INPUT_ORG_KINDS:
                errors.append(f"invalid_case_org_enum:{fid}")
            if rel == "static_parametrize_vs_unparametrized_body" and "no_detected_table_or_loop" not in (ia, ib):
                errors.append(f"unsupported_unparametrized_claim:{fid}")
            if rel == "both_static_parametrize_diff_rows" and not (ia == "static_parametrize" and ib == "static_parametrize"):
                errors.append(f"unsupported_both_static_claim:{fid}")
        elif ckind in ("assertion_mode_verified_origin_diff", "exact_count_verified_origin_diff"):
            if cmp_obj.get("target_alignment_basis") != "verified_call_origin" or not cmp_obj.get("verified_origin_callee"):
                errors.append(f"unverified_same_object_claim:{fid}")
        elif ckind == "check_ownership_diff":
            rset = set(rids)
            err_a = _verify_paired_ownership_side(mode=str(cmp_obj.get("cand_a_ownership_mode") or ""), side_test_id=tid_a, ref_ids_set=rset, fact_refs_by_id=fact_refs_by_id)
            err_b = _verify_paired_ownership_side(mode=str(cmp_obj.get("cand_b_ownership_mode") or ""), side_test_id=tid_b, ref_ids_set=rset, fact_refs_by_id=fact_refs_by_id)
            if err_a:
                errors.append(f"ownership_ref_incomplete_a:{err_a}")
            if err_b:
                errors.append(f"ownership_ref_incomplete_b:{err_b}")

    directives = list(heuristics_bundle.get("directives") or [])
    blocked = bool(heuristics_bundle.get("blocked_by_audit_errors"))
    if blocked and directives:
        errors.append("blocked_bundle_must_have_zero_directives")
    if (not blocked) and (bool(heuristics_bundle.get("fallback_to_previous_layer")) != (len(directives) == 0)):
        errors.append("fallback_flag_inconsistent_with_directives")

    known_fact_ids = set(sf_by_id.keys()) | set(cmp_by_id.keys())
    for d in directives:
        tid = str(d.get("template_id") or "")
        cid = str(d.get("clause_id") or "")
        if tid not in FROZEN_HEURISTIC_TEMPLATES or cid not in FROZEN_HEURISTIC_TEMPLATES[tid]:
            errors.append(f"invalid_template_or_clause:{tid}/{cid}")
        cands = [int(x) for x in (d.get("candidate_indices") or [])]
        for idx in cands:
            if not (1 <= idx <= displayed_count):
                errors.append(f"directive_oob_candidate:{idx}")
        fids = list(d.get("fact_ids") or [])
        if not fids or any(f not in known_fact_ids for f in fids):
            errors.append(f"directive_dangling_fact_id:{fids}")
        rids = list(d.get("ref_ids") or [])
        allowed_tids = {
            str((sf_by_idx.get(c) or {}).get("test_id") or (disp_list[c - 1] if len(disp_list) >= c else ""))
            for c in cands
        }
        if not rids:
            errors.append(f"directive_missing_refs:{d.get('directive_id')}")
        for rid in rids:
            ref = fact_refs_by_id.get(rid)
            tid_r = str(ref.get("test_id") or "") if ref else ""
            if not _ref_matches_scope(
                ref,
                expected_model=model,
                expected_task_id=task_id,
                expected_base_sha=expected_base_sha,
                expected_test_id=tid_r,
            ) or (allowed_tids and tid_r not in allowed_tids):
                errors.append(f"directive_invalid_or_swapped_ref:{rid}")

        # Semantic check on directive clause vs underlying fact
        if cid == "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK" and fids and fids[0] in cmp_by_id:
            co = cmp_by_id[fids[0]]
            ca, cb = int(co["cand_a"]), int(co["cand_b"])
            ta = str((sf_by_idx.get(ca) or {}).get("test_id") or (disp_list[ca - 1] if len(disp_list) >= ca else ""))
            tb = str((sf_by_idx.get(cb) or {}).get("test_id") or (disp_list[cb - 1] if len(disp_list) >= cb else ""))
            ea = _verify_paired_ownership_side(mode=str(co.get("cand_a_ownership_mode") or ""), side_test_id=ta, ref_ids_set=set(rids), fact_refs_by_id=fact_refs_by_id)
            eb = _verify_paired_ownership_side(mode=str(co.get("cand_b_ownership_mode") or ""), side_test_id=tb, ref_ids_set=set(rids), fact_refs_by_id=fact_refs_by_id)
            if ea or eb:
                errors.append(f"directive_ownership_refs_incomplete:{ea or eb}")

    return errors
