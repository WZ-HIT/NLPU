"""Typed 6-class `UNKNOWN_*` taxonomy and bounded next-action guidance (`public_v532/unknown_taxonomy.py`).

Every unresolved machine verification verdict maps deterministically to exactly one of:
- `UNKNOWN_TARGET`: unresolved/ambiguous target callsite -> continue call-chain / alias / fixture tracing
- `UNKNOWN_ARGUMENT`: incomplete or dynamic argument binding -> trace argument/constant source
- `UNKNOWN_ASSERTION`: unlinked/unmodeled assertion or Step-2 mismatch -> inspect assertion source directly
- `UNKNOWN_REQUIREMENT`: ambiguous/unformalizable clause or contradictory new spec -> re-read public task/constraints
- `UNKNOWN_DEPENDENCY`: mock/callback/async/non-Python/C-extension dependency -> rely on independent source evidence
- `UNKNOWN_TIMEOUT`: solver timeout -> fall back to source-level judgment

Core invariant: `UNKNOWN_*` NEVER acts as exclusion counterevidence or an automatic stop signal.
"""
from __future__ import annotations

from typing import Any

ALLOWED_UNKNOWN_TYPES: tuple[str, ...] = (
    "UNKNOWN_TARGET",
    "UNKNOWN_ARGUMENT",
    "UNKNOWN_ASSERTION",
    "UNKNOWN_REQUIREMENT",
    "UNKNOWN_DEPENDENCY",
    "UNKNOWN_TIMEOUT",
)

UNKNOWN_NEXT_ACTIONS: dict[str, str] = {
    "UNKNOWN_TARGET": "Trace imports/aliases, 1-hop helpers, fixtures, or inherited base classes once within remaining budget.",
    "UNKNOWN_ARGUMENT": "Trace parameter/constant/parametrize source definitions once before deciding scope.",
    "UNKNOWN_ASSERTION": "Read the test assertion lines and helper directly; do not treat unmodeled assertion as preserved.",
    "UNKNOWN_REQUIREMENT": "Re-check public task text and base repository constraints; keep conservative if genuinely ambiguous.",
    "UNKNOWN_DEPENDENCY": "Retain independent source/mock/env evidence; never exclude solely due to unmodeled dependency.",
    "UNKNOWN_TIMEOUT": "Fall back to bounded source inspection of the target call and assertion.",
}


def classify_pair_unknown_type(pair_result: dict[str, Any]) -> str | None:
    """Return one of the 6 `UNKNOWN_*` types when `impact_state == 'UNKNOWN'` or `scope_status == 'UNKNOWN'`, else `None`."""
    sc = str(pair_result.get("scope_status") or "")
    imp = str(pair_result.get("impact_state") or "")
    c_st = str(pair_result.get("conflict_status") or "")
    if sc != "UNKNOWN" and imp != "UNKNOWN" and c_st != "UNKNOWN":
        return None

    stage = str(pair_result.get("funnel_stage") or "")
    trace = pair_result.get("four_step_trace") or {}
    aborted = str(trace.get("aborted_at") or "")
    p_scope = str(pair_result.get("proof_scope") or "")

    if "timeout" in aborted or "timeout" in p_scope or "timeout" in stage:
        return "UNKNOWN_TIMEOUT"
    if stage in {"2_drop_p2_test_uncertainty"} or aborted in {
        "p2_test_uncertainty",
        "non_python_target_anchor",
    } or p_scope in {"p2_unmodeled", "non_python_anchor"}:
        return "UNKNOWN_DEPENDENCY"
    if stage in {
        "1_drop_unformalizable_clause",
        "6_drop_unmodeled_new_behavior",
        "6_drop_unsatisfiable_new_spec",
        "7_branch_hypothetical_conflict_no_old_model",
    } or aborted in {
        "precheck_unmodeled_clause",
        "unmodeled_new_behavior",
        "step3_unsatisfiable_new_spec",
    }:
        return "UNKNOWN_REQUIREMENT"
    if stage in {"2_drop_no_target_callsite", "2_drop_ambiguous_target_binding"} or aborted in {
        "no_target_callsite_found",
        "ambiguous_target_binding",
        "cartesian_other_test_anchor",
    }:
        return "UNKNOWN_TARGET"
    if stage == "3_drop_dynamic_or_unknown_scope" or p_scope == "unknown":
        return "UNKNOWN_ARGUMENT"
    if stage in {
        "4_drop_no_origin_bound_assertion",
        "5_drop_assertion_semantics_unmodeled",
        "5b_drop_old_baseline_inconsistent",
    } or aborted in {
        "no_origin_bound_assertion",
        "origin_bound_assertion_semantics_unmodeled",
        "step2_baseline_model_inconsistent",
        "incompatible_attribute_projection",
    }:
        return "UNKNOWN_ASSERTION"
    return "UNKNOWN_REQUIREMENT"


def annotate_pair_result_unknown_type(pair_result: dict[str, Any]) -> dict[str, Any]:
    ut = classify_pair_unknown_type(pair_result)
    out = dict(pair_result)
    out["unknown_type"] = ut
    out["recommended_next_action"] = UNKNOWN_NEXT_ACTIONS.get(ut) if ut is not None else None
    return out


def summarize_unknown_types(pair_results: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {k: 0 for k in ALLOWED_UNKNOWN_TYPES}
    for pr in pair_results:
        ut = pr.get("unknown_type") or classify_pair_unknown_type(pr)
        if ut in counts:
            counts[ut] += 1
    return counts
