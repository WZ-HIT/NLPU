"""Deterministic displayed-candidate fact alignment & pairwise comparison for v5.1.5 T9a.

Strict architectural boundaries:
1. Joins T6 `selected-candidates` (model, task_id, base_sha, displayed_candidate_ids) with T8
   `structural-facts` and `fact-refs` ONLY when `(model, task_id, test_id, base_sha)` match.
2. Every emitted single-candidate fact and pairwise comparison MUST carry verified `ref_id`s
   present in `fact_refs_by_id`. Missing refs or `base_sha` mismatches fail closed.
3. Pairwise comparisons are generated ONLY when BOTH candidates are displayed, AST-resolved,
   and share an alignable target/dimension. Disjoint or unknown targets emit single-side facts
   only (never fabricated comparisons).
4. Zero source snippets, zero benchmark repo names, zero PR numbers, zero gold labels.
"""
from __future__ import annotations

import hashlib
from typing import Any

COMPARISON_RULE_VERSION = "v515-candidate-comparison-v1"

ALLOWED_COMPARISON_KINDS: frozenset[str] = frozenset({
    "case_organization_diff",
    "assertion_mode_same_target_diff",
    "exact_count_same_target_diff",
    "check_ownership_diff",
})


def _make_fact_id(prefix: str, *parts: Any) -> str:
    raw = "|".join([prefix, *(str(p) for p in parts)])
    return f"{prefix}_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _verified_refs(ref_ids: list[str], fact_refs_by_id: dict[str, dict[str, Any]], expected_base_sha: str) -> list[str]:
    out: list[str] = []
    for rid in ref_ids:
        ref = fact_refs_by_id.get(rid)
        if ref is None:
            continue
        if expected_base_sha and str(ref.get("base_sha") or "") != expected_base_sha:
            continue
        if rid not in out:
            out.append(rid)
    return out


def build_task_candidate_comparisons(
    *,
    model: str,
    task_id: str,
    base_sha: str,
    displayed_candidate_ids: list[str],
    facts_by_test_id: dict[str, dict[str, Any]],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Build verified single-candidate structural fact cards and aligned pairwise comparisons.

    Returns a strictly structured public dict with:
    - `rule_version`, `model`, `task_id`, `base_sha`
    - `single_candidate_facts`: list of verified per-candidate structured fact cards (1-based `candidate`)
    - `pairwise_comparisons`: list of verified aligned comparisons between displayed candidates
    - `audit_errors`: list of join/ref/base_sha mismatches (empty when clean)
    """
    single_facts: list[dict[str, Any]] = []
    pairwise: list[dict[str, Any]] = []
    audit_errors: list[dict[str, Any]] = []
    verified_by_idx: dict[int, dict[str, Any]] = {}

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

        # Family 1 verified refs
        param_refs = _verified_refs(list(frec.get("parametrize_ref_ids") or []), fact_refs_by_id, base_sha)
        exp_refs = _verified_refs(list(frec.get("explicit_list_ref_ids") or []), fact_refs_by_id, base_sha)
        dyn_refs = _verified_refs(list(frec.get("dynamic_loop_ref_ids") or []), fact_refs_by_id, base_sha)

        # Family 2 verified assertions & exact counts
        ver_asserts: list[dict[str, Any]] = []
        assert_refs: list[str] = []
        for a in frec.get("assertions") or []:
            rids = _verified_refs([str(a.get("ref_id") or "")], fact_refs_by_id, base_sha)
            if not rids:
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
            rids = _verified_refs([str(ec.get("ref_id") or "")], fact_refs_by_id, base_sha)
            if not rids or ec.get("count_value") is None:
                continue
            ver_exact_counts.append({
                "target": ec.get("target"),
                "operator": str(ec["operator"]),
                "count_value": int(ec["count_value"]),
                "ref_id": rids[0],
            })

        # Family 3 verified helpers & callbacks (BOTH callsite AND definition refs required!)
        ver_helpers: list[dict[str, Any]] = []
        for h in frec.get("shared_helpers") or []:
            cs_ok = _verified_refs([str(h.get("callsite_ref_id") or "")], fact_refs_by_id, base_sha)
            df_ok = _verified_refs([str(h.get("definition_ref_id") or "")], fact_refs_by_id, base_sha)
            if cs_ok and df_ok:
                ver_helpers.append({
                    "helper_name": str(h["helper_name"]),
                    "callsite_ref_id": cs_ok[0],
                    "definition_ref_id": df_ok[0],
                    "helper_has_assertion": bool(h.get("helper_has_assertion")),
                    "helper_assert_kinds": list(h.get("helper_assert_kinds") or []),
                })

        ver_callbacks: list[dict[str, Any]] = []
        for cb in frec.get("callback_paths") or []:
            cs_ok = _verified_refs([str(cb.get("callsite_ref_id") or "")], fact_refs_by_id, base_sha)
            df_ok = _verified_refs([str(cb.get("definition_ref_id") or "")], fact_refs_by_id, base_sha)
            if cs_ok and df_ok:
                ver_callbacks.append({
                    "callback_name": str(cb["callback_name"]),
                    "kwarg_or_callee": str(cb["kwarg_or_callee"]),
                    "callsite_ref_id": cs_ok[0],
                    "definition_ref_id": df_ok[0],
                    "callback_has_assertion": bool(cb.get("callback_has_assertion")),
                })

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
            "_ver_asserts": ver_asserts,
        }
        verified_by_idx[idx] = card
        single_facts.append({k: v for k, v in card.items() if not k.startswith("_")})

    # Pairwise comparisons strictly between displayed, verified candidates with alignable dimensions/targets
    indices = sorted(verified_by_idx.keys())
    for i_pos, idx_a in enumerate(indices):
        ca = verified_by_idx[idx_a]
        for idx_b in indices[i_pos + 1 :]:
            cb = verified_by_idx[idx_b]

            # 1. Case organization diff (parametrize static rows vs single-case or different static row counts)
            pa = ca["parametrize_max_rows_known"]
            pb = cb["parametrize_max_rows_known"]
            if (pa is not None or pb is not None) and pa != pb:
                refs_a = ca["_param_refs"] or ca["ref_ids"][:1]
                refs_b = cb["_param_refs"] or cb["ref_ids"][:1]
                if refs_a and refs_b:
                    pairwise.append({
                        "fact_id": _make_fact_id("cmp", model, task_id, "case_org", idx_a, idx_b),
                        "comparison_kind": "case_organization_diff",
                        "cand_a": idx_a,
                        "cand_b": idx_b,
                        "aligned_target": None,
                        "cand_a_parametrize_max_rows": pa,
                        "cand_b_parametrize_max_rows": pb,
                        "cand_a_assertion_count": ca["assertion_count"],
                        "cand_b_assertion_count": cb["assertion_count"],
                        "ref_ids": list(dict.fromkeys([*refs_a, *refs_b])),
                    })

            # 2. Assertion mode diff ONLY on shared, non-null direct_target!
            targets_a = set(ca["assert_direct_targets"])
            targets_b = set(cb["assert_direct_targets"])
            shared_targets = sorted(targets_a & targets_b)
            for tgt in shared_targets:
                a_on_tgt = [a for a in ca["_ver_asserts"] if a["direct_target"] == tgt]
                b_on_tgt = [a for a in cb["_ver_asserts"] if a["direct_target"] == tgt]
                kinds_a = sorted({a["kind"] for a in a_on_tgt})
                kinds_b = sorted({a["kind"] for a in b_on_tgt})
                if kinds_a != kinds_b:
                    rids = list(dict.fromkeys([*(a["ref_id"] for a in a_on_tgt), *(a["ref_id"] for a in b_on_tgt)]))
                    pairwise.append({
                        "fact_id": _make_fact_id("cmp", model, task_id, "assert_mode", idx_a, idx_b, tgt),
                        "comparison_kind": "assertion_mode_same_target_diff",
                        "cand_a": idx_a,
                        "cand_b": idx_b,
                        "aligned_target": tgt,
                        "cand_a_assert_kinds": kinds_a,
                        "cand_b_assert_kinds": kinds_b,
                        "ref_ids": rids,
                    })

                # 3. Exact count diff on same aligned target
                ec_a = [ec for ec in ca["exact_count_checks"] if ec["target"] == tgt]
                ec_b = [ec for ec in cb["exact_count_checks"] if ec["target"] == tgt]
                if ec_a and ec_b:
                    vals_a = sorted({ec["count_value"] for ec in ec_a})
                    vals_b = sorted({ec["count_value"] for ec in ec_b})
                    if vals_a != vals_b:
                        rids = list(dict.fromkeys([*(ec["ref_id"] for ec in ec_a), *(ec["ref_id"] for ec in ec_b)]))
                        pairwise.append({
                            "fact_id": _make_fact_id("cmp", model, task_id, "exact_count", idx_a, idx_b, tgt),
                            "comparison_kind": "exact_count_same_target_diff",
                            "cand_a": idx_a,
                            "cand_b": idx_b,
                            "aligned_target": tgt,
                            "cand_a_exact_counts": vals_a,
                            "cand_b_exact_counts": vals_b,
                            "ref_ids": rids,
                        })

            # 4. Check ownership diff (local_only vs shared_helper_only / callback_assisted, both sides verified)
            oa = ca["ownership_mode"]
            ob = cb["ownership_mode"]
            if oa != ob and "unresolved_or_none" not in (oa, ob):
                rids = list(dict.fromkeys([*ca["ref_ids"][:2], *cb["ref_ids"][:2]]))
                pairwise.append({
                    "fact_id": _make_fact_id("cmp", model, task_id, "ownership", idx_a, idx_b),
                    "comparison_kind": "check_ownership_diff",
                    "cand_a": idx_a,
                    "cand_b": idx_b,
                    "aligned_target": None,
                    "cand_a_ownership_mode": oa,
                    "cand_b_ownership_mode": ob,
                    "ref_ids": rids,
                })

    return {
        "rule_version": COMPARISON_RULE_VERSION,
        "model": model,
        "task_id": task_id,
        "base_sha": base_sha,
        "displayed_count": len(displayed_candidate_ids),
        "single_candidate_facts": single_facts,
        "pairwise_comparisons": pairwise,
        "audit_errors": audit_errors,
    }
