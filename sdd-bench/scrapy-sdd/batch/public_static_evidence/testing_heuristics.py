"""Conditional verification check directives for v5.1.5 T9a (`S+Repo+CS`).

Strict architectural boundaries:
1. Directives contain ONLY frozen `template_id`, `clause_id`, 1-based `candidate_indices`,
   dependent `fact_ids`, and verified `ref_ids` (ZERO free-text prose, ZERO source snippets,
   ZERO benchmark repo hardcoding).
2. Fail-closed fallback: if no verified facts/comparisons meet the strict preconditions or
   any referenced `ref_id` is missing, returns `directives = []` and
   `fallback_to_previous_layer = True`.
"""
from __future__ import annotations

import hashlib
from typing import Any

HEURISTICS_RULE_VERSION = "v515-testing-heuristics-v1"

# Frozen catalog of allowed (template_id -> allowed clause_ids)
FROZEN_HEURISTIC_TEMPLATES: dict[str, tuple[str, ...]] = {
    "H_CASE_ORG_COMPARE": (
        "CLAUSE_COMPARE_PARAMETRIZE_VS_SINGLE",
        "CLAUSE_CHECK_MULTI_CASE_COVERAGE",
    ),
    "H_ASSERT_MODE_SAME_TARGET": (
        "CLAUSE_COMPARE_ASSERT_STRENGTH_SAME_TARGET",
        "CLAUSE_COMPARE_EXACT_COUNT_SAME_TARGET",
    ),
    "H_CHECK_OWNERSHIP_BOUNDARY": (
        "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP",
        "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK",
    ),
}

_MAX_DIRECTIVES_PER_TASK = 8


def _make_directive_id(template_id: str, clause_id: str, cands: list[int], fact_ids: list[str]) -> str:
    raw = f"{template_id}|{clause_id}|{cands}|{fact_ids}"
    return "hd_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def build_testing_heuristics(
    *,
    comparison_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Generate frozen-template conditional check directives strictly from verified `comparison_bundle`.

    If no verified directives can be formed (or `audit_errors` is non-empty), sets
    `fallback_to_previous_layer = True`.
    """
    base_sha = str(comparison_bundle.get("base_sha") or "")
    single_facts: list[dict[str, Any]] = list(comparison_bundle.get("single_candidate_facts") or [])
    pairwise: list[dict[str, Any]] = list(comparison_bundle.get("pairwise_comparisons") or [])

    def _refs_valid(ref_ids: list[str]) -> bool:
        if not ref_ids:
            return False
        for rid in ref_ids:
            ref = fact_refs_by_id.get(rid)
            if ref is None:
                return False
            if base_sha and str(ref.get("base_sha") or "") != base_sha:
                return False
        return True

    directives: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, tuple[int, ...]]] = set()

    def _add(template_id: str, clause_id: str, cands: list[int], fact_ids: list[str], ref_ids: list[str]) -> None:
        if len(directives) >= _MAX_DIRECTIVES_PER_TASK:
            return
        if template_id not in FROZEN_HEURISTIC_TEMPLATES or clause_id not in FROZEN_HEURISTIC_TEMPLATES[template_id]:
            return
        if not fact_ids or not _refs_valid(ref_ids):
            return
        key = (template_id, clause_id, tuple(cands))
        if key in seen_keys:
            return
        seen_keys.add(key)
        directives.append({
            "directive_id": _make_directive_id(template_id, clause_id, cands, fact_ids),
            "template_id": template_id,
            "clause_id": clause_id,
            "candidate_indices": list(cands),
            "fact_ids": list(fact_ids),
            "ref_ids": list(dict.fromkeys(ref_ids)),
        })

    # 1. Pairwise comparisons first (highest signal when aligned!)
    for cmp_obj in pairwise:
        ckind = str(cmp_obj.get("comparison_kind") or "")
        cands = [int(cmp_obj["cand_a"]), int(cmp_obj["cand_b"])]
        fids = [str(cmp_obj["fact_id"])]
        rids = list(cmp_obj.get("ref_ids") or [])
        if ckind == "assertion_mode_same_target_diff":
            _add("H_ASSERT_MODE_SAME_TARGET", "CLAUSE_COMPARE_ASSERT_STRENGTH_SAME_TARGET", cands, fids, rids)
        elif ckind == "exact_count_same_target_diff":
            _add("H_ASSERT_MODE_SAME_TARGET", "CLAUSE_COMPARE_EXACT_COUNT_SAME_TARGET", cands, fids, rids)
        elif ckind == "case_organization_diff":
            _add("H_CASE_ORG_COMPARE", "CLAUSE_COMPARE_PARAMETRIZE_VS_SINGLE", cands, fids, rids)
        elif ckind == "check_ownership_diff":
            _add("H_CHECK_OWNERSHIP_BOUNDARY", "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK", cands, fids, rids)

    # 2. Single-candidate structural safeguards (when verified refs exist)
    for sf in single_facts:
        idx = int(sf["candidate"])
        fids = [str(sf["fact_id"])]
        rids = list(sf.get("ref_ids") or [])
        if (sf.get("parametrize_max_rows_known") or 0) >= 3 or (sf.get("explicit_list_max_len") or 0) >= 3:
            _add("H_CASE_ORG_COMPARE", "CLAUSE_CHECK_MULTI_CASE_COVERAGE", [idx], fids, rids)
        if sf.get("ownership_mode") in ("shared_helper_only", "callback_assisted"):
            # Require verified helper/callback callsite + definition refs
            hc_refs: list[str] = []
            for h in sf.get("shared_helpers") or []:
                hc_refs.extend([str(h["callsite_ref_id"]), str(h["definition_ref_id"])])
            for cb in sf.get("callback_paths") or []:
                hc_refs.extend([str(cb["callsite_ref_id"]), str(cb["definition_ref_id"])])
            _add("H_CHECK_OWNERSHIP_BOUNDARY", "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP", [idx], fids, hc_refs)

    fallback = (len(directives) == 0)
    return {
        "rule_version": HEURISTICS_RULE_VERSION,
        "model": comparison_bundle.get("model"),
        "task_id": comparison_bundle.get("task_id"),
        "base_sha": base_sha,
        "fallback_to_previous_layer": fallback,
        "directives": directives,
    }


def validate_comparison_and_heuristics(
    *,
    comparison_bundle: dict[str, Any],
    heuristics_bundle: dict[str, Any],
    displayed_count: int,
    expected_base_sha: str,
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> list[str]:
    """Fail-closed verifier for T9a.1: catches dangling fact_ids, dangling ref_ids, OOB candidates, and invalid templates."""
    errors: list[str] = []
    if expected_base_sha and str(comparison_bundle.get("base_sha") or "") != expected_base_sha:
        errors.append("comparison_base_sha_mismatch")
    if expected_base_sha and str(heuristics_bundle.get("base_sha") or "") != expected_base_sha:
        errors.append("heuristics_base_sha_mismatch")
    if comparison_bundle.get("audit_errors"):
        errors.append(f"comparison_has_{len(comparison_bundle['audit_errors'])}_audit_errors")

    known_fact_ids: set[str] = set()
    for sf in comparison_bundle.get("single_candidate_facts") or []:
        c = int(sf.get("candidate", 0))
        if not (1 <= c <= displayed_count):
            errors.append(f"single_fact_oob_candidate:{c}")
        fid = str(sf.get("fact_id") or "")
        if not fid:
            errors.append("single_fact_missing_fact_id")
        else:
            known_fact_ids.add(fid)
        for rid in sf.get("ref_ids") or []:
            ref = fact_refs_by_id.get(rid)
            if ref is None or (expected_base_sha and str(ref.get("base_sha") or "") != expected_base_sha):
                errors.append(f"single_fact_dangling_ref:{rid}")

    for cmp_obj in comparison_bundle.get("pairwise_comparisons") or []:
        ca, cb = int(cmp_obj.get("cand_a", 0)), int(cmp_obj.get("cand_b", 0))
        if not (1 <= ca <= displayed_count and 1 <= cb <= displayed_count and ca != cb):
            errors.append(f"pairwise_oob_candidates:{ca},{cb}")
        fid = str(cmp_obj.get("fact_id") or "")
        if not fid:
            errors.append("pairwise_missing_fact_id")
        else:
            known_fact_ids.add(fid)
        for rid in cmp_obj.get("ref_ids") or []:
            ref = fact_refs_by_id.get(rid)
            if ref is None or (expected_base_sha and str(ref.get("base_sha") or "") != expected_base_sha):
                errors.append(f"pairwise_dangling_ref:{rid}")

    directives = list(heuristics_bundle.get("directives") or [])
    if bool(heuristics_bundle.get("fallback_to_previous_layer")) != (len(directives) == 0):
        errors.append("fallback_flag_inconsistent_with_directives")

    for d in directives:
        tid = str(d.get("template_id") or "")
        cid = str(d.get("clause_id") or "")
        if tid not in FROZEN_HEURISTIC_TEMPLATES or cid not in FROZEN_HEURISTIC_TEMPLATES[tid]:
            errors.append(f"invalid_template_or_clause:{tid}/{cid}")
        for idx in d.get("candidate_indices") or []:
            if not (1 <= int(idx) <= displayed_count):
                errors.append(f"directive_oob_candidate:{idx}")
        fids = list(d.get("fact_ids") or [])
        if not fids or any(f not in known_fact_ids for f in fids):
            errors.append(f"directive_dangling_fact_id:{fids}")
        rids = list(d.get("ref_ids") or [])
        if not rids or any(
            (rid not in fact_refs_by_id)
            or (expected_base_sha and str(fact_refs_by_id[rid].get("base_sha") or "") != expected_base_sha)
            for rid in rids
        ):
            errors.append(f"directive_dangling_ref_id:{rids[:2]}")

    return errors
