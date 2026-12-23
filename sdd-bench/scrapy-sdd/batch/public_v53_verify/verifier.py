"""Four-module machine formal verifier with Phase 2.1 soundness hardening & 9-stage verification funnel.

Implements:
1. `check_scope` (Phase 2.1 Fix A — Five-Row Scope Soundness):
   - No target callsite found -> `UNKNOWN` (NEVER `DISJOINT_SCOPE` or `SUPPORT_EXCLUSION`).
   - Dynamic call unresolvable -> `UNKNOWN`.
   - Target call binding ambiguous -> `UNKNOWN`.
   - Actual arguments satisfy change condition -> `IN_SCOPE`.
   - ALL relevant callsites unambiguously resolved AND proven disjoint -> `DISJOINT_SCOPE`.
2. `check_conflict` (Problem 3 + Phase 2.1 Fix D — Strict Evidence-Tier Separation):
   - Step 1: `SAT(B_t)` (input & path guard reachable)
   - Step 2: `SAT(B_t ^ Old(C_k) ^ O_t)` (when `Old(C_k)` is explicitly modeled)
   - Step 3: `SAT(B_t ^ New(C_k))` (non-vacuity guard against contradictory new specs)
   - Step 4: `UNSAT(B_t ^ New(C_k) ^ O_t)` (all valid new behaviors violate `O_t`)
   Separates three distinct evidence levels:
   - `PROVEN_CONFLICT`: Explicit 4-step proof under `finite_domain_exact` or `bounded_z3_smt`.
   - `FINITE_SAMPLE_CONFLICT_WITNESS`: Explicit 4-step witness under bounded sample universe.
   - `HYPOTHETICAL_CONFLICT_NO_OLD_MODEL`: Degraded tier when `Old(C_k)` is unmodeled (never elevated
     to `CONFLICT` or `HIGH_PRIORITY_LOCALIZE_AND_PROTECT`).
3. `check_weak_assertion` + Origin-vs-Semantics Separation (Phase 2.1 Fix B):
   - Requires verified call-origin linkage (`verified_origin != None`); preserves origin-binding credit
     when wrapper/derived assertion semantics are unmodeled while safely degrading verdict to `UNKNOWN`.
   - Searches for replay-verified faulty outcome `w` satisfying `Bad(C_k)(w) ^ ~New(C_k)(w) ^ O_t(w)`.
4. `check_caller_preserved` (Problem 4 Fix — 2D `Impact v Extension` Decoupling) & 9-Stage Funnel.
"""
from __future__ import annotations

from pathlib import Path
import sys
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
if "public_v53" not in sys.modules:
    if (_THIS_DIR.parent / "public_v53" / "__init__.py").is_file():
        if str(_THIS_DIR.parent) not in sys.path:
            sys.path.insert(0, str(_THIS_DIR.parent))
    elif Path("/run/v53-spec/__init__.py").is_file():
        import importlib.util

        _sp = importlib.util.spec_from_file_location(
            "public_v53",
            "/run/v53-spec/__init__.py",
            submodule_search_locations=["/run/v53-spec"],
        )
        if _sp and _sp.loader:
            _m = importlib.util.module_from_spec(_sp)
            sys.modules["public_v53"] = _m
            _sp.loader.exec_module(_m)

from public_v53.obligations import compute_joint_update_decision  # type: ignore

from .solver_backend import (
    Outcome,
    check_conjunction_satisfiability,
    eval_predicate_on_outcome,
    is_predicate_modeled,
)

VERIFICATION_REPORT_SCHEMA = "v53-machine-verification-report-v2.1"


def _clause_matches_symbol_meta(meta: dict[str, Any], clause: dict[str, Any]) -> bool:
    """Check whether a callsite or `verified_origin` dict belongs to `clause`."""
    cid = str(clause.get("clause_id") or "").strip()
    c_sym = str(((clause.get("target_anchor") or {}).get("symbol")) or "").strip()

    m_cids = meta.get("matched_clause_ids")
    if isinstance(m_cids, list) and cid:
        if cid in m_cids:
            return True
        # Also allow symbol match if multiple clauses share the same symbol
    m_syms = meta.get("matched_clause_symbols")
    if isinstance(m_syms, list):
        return bool(c_sym and c_sym in m_syms)

    # Fallback for synthetic unit-test dicts without `matched_clause_symbols`
    cs_sym = str(meta.get("target_symbol") or "").strip()
    if not c_sym or not cs_sym:
        return bool(cs_sym == c_sym)
    if cs_sym == c_sym:
        return True
    c_norm = c_sym.replace("::", ".")
    cs_norm = cs_sym.replace("::", ".")
    c_parts = [p for p in c_norm.split(".") if p]
    cs_parts = [p for p in cs_norm.split(".") if p]
    if len(c_parts) >= 2 and c_parts[-1] in {"__init__", "__new__"}:
        return cs_parts[-1] == c_parts[-2] or cs_norm.endswith(f"{c_parts[-2]}.{c_parts[-1]}")
    if len(c_parts) >= 2 and c_parts[-1] == "__call__":
        return cs_norm.endswith(f"{c_parts[-2]}.__call__")
    return c_parts[-1] == cs_parts[-1]


def _predicate_mentions_warning(pred: Any) -> bool:
    if not isinstance(pred, dict):
        return False
    k = str(pred.get("kind") or "")
    if k == "warns":
        return True
    if k == "not_pred":
        return _predicate_mentions_warning(pred.get("sub"))
    if k in {"all_of", "any_of"}:
        return any(_predicate_mentions_warning(s) for s in (pred.get("predicates") or []))
    return False


def _evaluate_callsite_scope(
    callsite: dict[str, Any],
    clause: dict[str, Any],
) -> tuple[str, str]:
    """Evaluate `SAT(B_t)` for one clause-matched target callsite against `clause['scope_predicate']`.

    Returns `("IN_SCOPE" | "DISJOINT_SCOPE" | "UNKNOWN", reason)`.
    """
    if str(callsite.get("binding_status") or "RESOLVED") != "RESOLVED":
        return "UNKNOWN", f"ambiguous_target_binding:{callsite.get('ambiguous_reason') or 'unverified'}"

    if callsite.get("has_star_unpack"):
        return "UNKNOWN", "dynamic_star_arg_unpack"

    scope = clause.get("scope_predicate") or {}
    def_state = str(scope.get("default_change_state") or "UNKNOWN").upper()
    p_binds = list(scope.get("param_bindings") or [])
    bound_args: dict[str, dict[str, Any]] = callsite.get("bound_args") or {}

    if not p_binds:
        if def_state == "PRESERVED" and bound_args and all(b.get("mode") == "omitted_default" for b in bound_args.values()):
            return "DISJOINT_SCOPE", "all_params_omitted_and_default_preserved"
        return "IN_SCOPE", "unconstrained_target_call"

    has_unknown_expr = False
    for pb in p_binds:
        p_name = str(pb.get("param") or "").strip()
        req_mode = str(pb.get("mode") or "any").strip()
        actual = bound_args.get(p_name)

        if req_mode == "any":
            continue

        if req_mode == "omitted":
            if actual is None:
                # If signature wasn't resolved (`bound_args` empty or positional unknown), stay conservative unless named args only
                if not bound_args and p_name:
                    has_unknown_expr = True
                continue
            if actual.get("mode") == "omitted_default":
                continue
            return "DISJOINT_SCOPE", f"param_{p_name}_passed_explicitly_but_scope_requires_omitted"

        if req_mode == "explicit_any":
            if actual is None:
                if not bound_args:
                    has_unknown_expr = True
                    continue
                if def_state == "PRESERVED":
                    return "DISJOINT_SCOPE", f"param_{p_name}_omitted_and_default_preserved"
                return "DISJOINT_SCOPE", f"param_{p_name}_not_explicitly_passed"
            if actual.get("mode") == "omitted_default":
                if def_state == "PRESERVED":
                    return "DISJOINT_SCOPE", f"param_{p_name}_omitted_and_default_preserved"
                return "DISJOINT_SCOPE", f"param_{p_name}_not_explicitly_passed"
            continue

        # Value-constrained modes: `explicit_eq`, `explicit_ne`, `explicit_in`
        if actual is None:
            if bound_args and def_state == "PRESERVED":
                return "DISJOINT_SCOPE", f"param_{p_name}_omitted_default_preserved"
            has_unknown_expr = True
            continue

        a_mode = actual.get("mode")
        if a_mode == "explicit_expr" or (a_mode == "omitted_default" and not actual.get("default_is_literal", True)):
            has_unknown_expr = True
            continue

        if a_mode == "omitted_default" and def_state == "PRESERVED" and req_mode in {"explicit_eq", "explicit_in"}:
            a_val = actual.get("value")
            if req_mode == "explicit_eq" and a_val != pb.get("value"):
                return "DISJOINT_SCOPE", f"param_{p_name}_omitted_default_{a_val!r}!=scope_{pb.get('value')!r}"
            if req_mode == "explicit_in" and a_val not in (pb.get("values") or []):
                return "DISJOINT_SCOPE", f"param_{p_name}_omitted_default_{a_val!r}_not_in_scope"

        a_val = actual.get("value")
        if req_mode == "explicit_eq":
            if a_val != pb.get("value"):
                return "DISJOINT_SCOPE", f"param_{p_name}={a_val!r}!=scope_{pb.get('value')!r}"
        elif req_mode == "explicit_ne":
            if a_val == pb.get("value"):
                return "DISJOINT_SCOPE", f"param_{p_name}={a_val!r}==excluded_{pb.get('value')!r}"
        elif req_mode == "explicit_in":
            if a_val not in (pb.get("values") or []):
                return "DISJOINT_SCOPE", f"param_{p_name}={a_val!r}_not_in_scope_set"

    if has_unknown_expr:
        return "UNKNOWN", "non_literal_call_argument_expression"
    return "IN_SCOPE", "scope_matched"


def _inspect_instance_assertions_for_clause(
    assertions: list[dict[str, Any]],
    *,
    clause: dict[str, Any],
    filterwarnings_error: bool,
) -> dict[str, Any]:
    """Inspect origin-bound assertions for `clause` (Fix B: strictly separates origin binding from predicate modeling)."""
    relevant_preds: list[dict[str, Any]] = []
    lines: list[int] = []
    captures_warning = False
    origin_bound = False
    unmodeled_reasons: list[str] = []

    for a in assertions:
        pred = a.get("predicate") or {}
        if pred.get("kind") == "warns":
            captures_warning = True
        orig = a.get("verified_origin")
        if orig is None or not isinstance(orig, dict):
            # Strict Stage 5 requirement: unlinked assertions are NEVER attributed to `clause`!
            continue
        if not _clause_matches_symbol_meta(orig, clause):
            continue

        origin_bound = True
        proj = str(orig.get("projection") or "direct")
        p_kind = str(pred.get("kind") or "unmodeled")

        if proj in {"tuple_element", "derived_expr"}:
            unmodeled_reasons.append(f"derived_origin_projection:{proj}")
            continue

        if is_predicate_modeled(pred):
            relevant_preds.append(pred)
            lines.append(int(a.get("lineno") or 0))
        else:
            w_name = pred.get("wrapper")
            unmodeled_reasons.append(f"{p_kind}:{w_name}" if w_name else p_kind)

    new_b = clause.get("new_behavior") or {}
    if not relevant_preds:
        # Implicit `filterwarnings=error` execution gate applies ONLY when `New(C_k)` or `Old(C_k)` involves warnings
        if filterwarnings_error and not captures_warning and (
            _predicate_mentions_warning(new_b) or _predicate_mentions_warning(clause.get("old_behavior"))
        ):
            return {
                "origin_bound": True,
                "obs_pred": {"kind": "all_of", "predicates": [{"kind": "no_exception"}, {"kind": "no_warning"}]},
                "obs_lines": [],
                "captures_warning": captures_warning,
                "unmodeled_reasons": unmodeled_reasons,
            }
        return {
            "origin_bound": origin_bound,
            "obs_pred": None,
            "obs_lines": [],
            "captures_warning": captures_warning,
            "unmodeled_reasons": unmodeled_reasons,
        }

    has_raises = any(p.get("kind") == "raises" for p in relevant_preds)
    aug = list(relevant_preds)
    if not has_raises:
        aug.append({"kind": "no_exception"})
    if filterwarnings_error and not captures_warning:
        aug.append({"kind": "no_warning"})

    combined = aug[0] if len(aug) == 1 else {"kind": "all_of", "predicates": aug}
    return {
        "origin_bound": True,
        "obs_pred": combined,
        "obs_lines": lines,
        "captures_warning": captures_warning,
        "unmodeled_reasons": unmodeled_reasons,
    }


def verify_clause_against_test(
    *,
    clause: dict[str, Any],
    test_model: dict[str, Any],
    runtime_dir: str | None = None,
) -> dict[str, Any]:
    """Run all 4 verification checks (`scope`, 4-step `conflict`, `weak_assertion`, `caller_preserved`) on `(C_k, M_t)`."""
    cid = str(clause["clause_id"])
    tid = str(test_model["test_id"])
    tier = str(clause.get("formalizability_tier") or "UNMODELED")
    src_kind = str(clause.get("source_kind") or "UNKNOWN_AMBIGUOUS")
    ext_hint = str(test_model.get("extension_role_hint") or "UNKNOWN")
    u_flags = set(test_model.get("uncertainty_flags") or [])
    repo_gates = test_model.get("repo_gates") or {}
    fw_err = bool(repo_gates.get("filterwarnings_error")) or bool((clause.get("scope_predicate") or {}).get("requires_filterwarnings_error"))

    # Stage 1 -> Stage 2 Gate: Unformalizable clause or P2 mock/callback test -> strict `UNKNOWN`
    if src_kind == "UNKNOWN_AMBIGUOUS" or tier in {"UNMODELED", "P2_UNMODELED"}:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "UNKNOWN",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "1_drop_unformalizable_clause",
            "funnel_reached_max": 1,
            "four_step_trace": {"aborted_at": "precheck_unmodeled_clause", "tier": tier, "source_kind": src_kind},
            "proof_scope": "unmodeled",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    if u_flags & {"p2_mock_interception", "p2_callback_indirection"}:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "UNKNOWN",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "2_drop_p2_test_uncertainty",
            "funnel_reached_max": 2,
            "four_step_trace": {"aborted_at": "p2_test_uncertainty", "flags": sorted(u_flags)},
            "proof_scope": "p2_unmodeled",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    old_b = clause.get("old_behavior") or {"kind": "unmodeled"}
    new_b = clause.get("new_behavior") or {"kind": "unmodeled"}
    bad_bs = [b for b in (clause.get("bad_behaviors") or []) if is_predicate_modeled(b)]

    # Stage 2 -> Stage 3: Collect clause-matched RESOLVED vs AMBIGUOUS callsites across execution instances
    exec_instances = list(test_model.get("execution_instances") or [])
    resolved_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    ambiguous_reasons: list[str] = []

    for inst in exec_instances:
        for cs in inst.get("target_callsites") or []:
            if not _clause_matches_symbol_meta(cs, clause):
                continue
            b_st = str(cs.get("binding_status") or "RESOLVED")
            if b_st == "RESOLVED":
                resolved_pairs.append((inst, cs))
            else:
                ambiguous_reasons.append(str(cs.get("ambiguous_reason") or "ambiguous_target_binding"))

    # Fix A: Zero resolved callsites MUST return `UNKNOWN` (NEVER `DISJOINT_SCOPE`, NEVER `SUPPORT_EXCLUSION`)!
    if not resolved_pairs:
        if ambiguous_reasons:
            return {
                "clause_id": cid,
                "test_id": tid,
                "scope_status": "UNKNOWN",
                "conflict_status": "UNKNOWN",
                "weak_assertion_status": "UNKNOWN",
                "caller_preserved_status": "UNKNOWN",
                "impact_state": "UNKNOWN",
                "extension_state": ext_hint,
                "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
                "funnel_stage": "2_drop_ambiguous_target_binding",
                "funnel_reached_max": 2,
                "four_step_trace": {
                    "step1_scope_sat": "UNKNOWN",
                    "aborted_at": "ambiguous_target_binding",
                    "reasons": ambiguous_reasons[:3],
                },
                "proof_scope": "ambiguous_binding",
                "witness": None,
                "requires_weak_assertion_or_owner_check": True,
            }
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "UNKNOWN",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "2_drop_no_target_callsite",
            "funnel_reached_max": 2,
            "four_step_trace": {
                "step1_scope_sat": "UNKNOWN",
                "aborted_at": "no_target_callsite_found",
            },
            "proof_scope": "unresolved_callsite",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Special P1 marker check: strict `@xfail` flip on resolved target test
    if bool((clause.get("scope_predicate") or {}).get("xfail_flip")) and test_model.get("has_xfail_marker"):
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "PROVEN_CONFLICT",
            "weak_assertion_status": "NOT_APPLICABLE_CONFLICT",
            "caller_preserved_status": "NOT_PRESERVED",
            "impact_state": "CONFLICT",
            "extension_state": ext_hint,
            "joint_decision": "HIGH_PRIORITY_LOCALIZE_AND_PROTECT",
            "funnel_stage": "7_branch_proven_conflict",
            "funnel_reached_max": 7,
            "four_step_trace": {
                "step1_scope_sat": True,
                "step2_old_assertion_sat": True,
                "step2_old_explicitly_modeled": True,
                "step3_new_spec_sat": True,
                "step4_new_and_old_unsat": True,
                "mechanism": "xfail_marker_flip",
            },
            "proof_scope": "finite_domain_exact",
            "witness": {"xfail_marker_line": test_model.get("start_line")},
            "requires_weak_assertion_or_owner_check": False,
        }

    # Stage 3 -> Stage 4: Evaluate scope across all resolved callsites (and account for any co-occurring ambiguous callsite)
    in_scope_instances: list[tuple[dict[str, Any], dict[str, Any]]] = []
    disjoint_reasons: list[str] = []
    unknown_scope_reasons: list[str] = [f"ambiguous_co_callsite:{r}" for r in ambiguous_reasons]

    for inst, cs in resolved_pairs:
        sc_st, sc_rsn = _evaluate_callsite_scope(cs, clause)
        if sc_st == "IN_SCOPE":
            in_scope_instances.append((inst, cs))
        elif sc_st == "DISJOINT_SCOPE":
            disjoint_reasons.append(sc_rsn)
        else:
            unknown_scope_reasons.append(sc_rsn)

    # Fix A Row 5: ONLY when ALL relevant callsites are resolved (`not ambiguous_reasons`) AND EVERY callsite is proven disjoint!
    if (
        len(resolved_pairs) > 0
        and not ambiguous_reasons
        and not in_scope_instances
        and not unknown_scope_reasons
        and len(disjoint_reasons) == len(resolved_pairs)
    ):
        why = disjoint_reasons[0]
        c_pres = (
            "EXISTING_ROWS_PRESERVED_BUT_EXTENSION_OWNER"
            if ext_hint == "CLEAR_OWNER"
            else ("PRESERVED_COUNTEREVIDENCE" if ext_hint == "CLEAR_NON_OWNER" else "PRESERVED_EXTENSION_UNKNOWN")
        )
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "DISJOINT_SCOPE",
            "conflict_status": "NOT_IN_SCOPE",
            "weak_assertion_status": "NOT_IN_SCOPE",
            "caller_preserved_status": c_pres,
            "impact_state": "EXISTING_INPUTS_PRESERVED",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(
                impact_state="EXISTING_INPUTS_PRESERVED",
                extension_state=ext_hint,
                other_clauses_excluded=(ext_hint == "CLEAR_NON_OWNER"),
            ),
            "funnel_stage": "3_branch_disjoint_scope",
            "funnel_reached_max": 3,
            "four_step_trace": {"step1_scope_sat": False, "disjoint_reason": why},
            "proof_scope": (
                "finite_table_row_exact"
                if (test_model.get("input_organization") or {}).get("has_static_parametrize")
                else "ast_call_binding_exact"
            ),
            "witness": {"disjoint_reason": why, "resolved_callsite_count": len(resolved_pairs)},
            "requires_weak_assertion_or_owner_check": (ext_hint != "CLEAR_NON_OWNER"),
        }

    if not in_scope_instances:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "UNKNOWN",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "3_drop_dynamic_or_unknown_scope",
            "funnel_reached_max": 3,
            "four_step_trace": {"step1_scope_sat": "UNKNOWN", "reasons": unknown_scope_reasons[:3]},
            "proof_scope": "unknown",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Stage 4 -> Stage 5 & 5b: Check origin-bound assertions & modeled assertion semantics across `in_scope_instances`
    modeled_in_scope: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[int]]] = []
    any_origin_bound = False
    all_unmodeled_reasons: list[str] = []

    for inst, cs in in_scope_instances:
        a_info = _inspect_instance_assertions_for_clause(
            inst.get("assertions") or [],
            clause=clause,
            filterwarnings_error=fw_err,
        )
        if a_info["origin_bound"]:
            any_origin_bound = True
        all_unmodeled_reasons.extend(a_info["unmodeled_reasons"])
        if a_info["obs_pred"] is not None:
            modeled_in_scope.append((inst, cs, a_info["obs_pred"], a_info["obs_lines"]))

    if not any_origin_bound:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "4_drop_no_origin_bound_assertion",
            "funnel_reached_max": 4,
            "four_step_trace": {"step1_scope_sat": True, "assertion_origin_bound": False, "aborted_at": "no_origin_bound_assertion"},
            "proof_scope": "unlinked_assertion",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    if not modeled_in_scope:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "5_drop_assertion_semantics_unmodeled",
            "funnel_reached_max": 5,
            "four_step_trace": {
                "step1_scope_sat": True,
                "assertion_origin_bound": True,
                "assertion_semantics_modeled": False,
                "aborted_at": "origin_bound_assertion_semantics_unmodeled",
                "reasons": all_unmodeled_reasons[:3],
            },
            "proof_scope": "unmodeled_assertion_semantics",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Stage 5b -> Stage 6: Step 2 `SAT(B_t ^ Old(C_k) ^ O_t)` (or `SAT(B_t ^ O_t)` when `Old` unmodeled)
    old_explicit = is_predicate_modeled(old_b)
    step2_consistent_instances: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[int]]] = []
    for inst, cs, obs_pred, obs_lines in modeled_in_scope:
        step2_preds = [old_b, obs_pred] if old_explicit else [obs_pred]
        step2_sat = check_conjunction_satisfiability(step2_preds, filterwarnings_error=fw_err, runtime_dir=runtime_dir)
        if step2_sat["status"] == "SAT":
            step2_consistent_instances.append((inst, cs, obs_pred, obs_lines))

    if not step2_consistent_instances:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "5b_drop_old_baseline_inconsistent",
            "funnel_reached_max": 5,
            "four_step_trace": {
                "step1_scope_sat": True,
                "assertion_origin_bound": True,
                "assertion_semantics_modeled": True,
                "step2_old_assertion_sat": False,
                "step2_old_explicitly_modeled": old_explicit,
                "aborted_at": "step2_baseline_model_inconsistent",
            },
            "proof_scope": "baseline_inconsistent",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Stage 6 -> Stage 7: Step 3 Non-Vacuity Check `SAT(B_t ^ New(C_k))`
    if not is_predicate_modeled(new_b):
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "NOT_PROVEN_PRESERVED",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "6_drop_unmodeled_new_behavior",
            "funnel_reached_max": 6,
            "four_step_trace": {
                "step1_scope_sat": True,
                "step2_old_assertion_sat": True,
                "step2_old_explicitly_modeled": old_explicit,
                "aborted_at": "unmodeled_new_behavior",
            },
            "proof_scope": "unmodeled",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    step3_sat = check_conjunction_satisfiability([new_b], filterwarnings_error=fw_err, runtime_dir=runtime_dir)
    if step3_sat["status"] != "SAT":
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "UNKNOWN",
            "weak_assertion_status": "UNKNOWN",
            "caller_preserved_status": "UNKNOWN",
            "impact_state": "UNKNOWN",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
            "funnel_stage": "6_drop_unsatisfiable_new_spec",
            "funnel_reached_max": 6,
            "four_step_trace": {
                "step1_scope_sat": True,
                "step2_old_assertion_sat": True,
                "step2_old_explicitly_modeled": old_explicit,
                "step3_new_spec_sat": False,
                "aborted_at": "step3_unsatisfiable_new_spec",
            },
            "proof_scope": step3_sat["proof_scope"],
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Stage 7 -> Stage 8 & Stage 9: Step 4 Conflict vs Compatible-New Weak-Assertion Search
    weak_witness_record: dict[str, Any] | None = None

    for inst, cs, obs_pred, obs_lines in step2_consistent_instances:
        step4_check = check_conjunction_satisfiability([new_b, obs_pred], filterwarnings_error=fw_err, runtime_dir=runtime_dir)
        if step4_check["status"] == "UNSAT":
            p_scope = step4_check["proof_scope"]
            # Fix D: If `Old(C_k)` was NOT explicitly modeled, downgrade evidence tier (NEVER `PROVEN_CONFLICT` or `CONFLICT` lock!)
            if not old_explicit:
                return {
                    "clause_id": cid,
                    "test_id": tid,
                    "scope_status": "IN_SCOPE",
                    "conflict_status": "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL",
                    "weak_assertion_status": "NOT_APPLICABLE_HYPOTHETICAL_CONFLICT",
                    "caller_preserved_status": "NOT_PROVEN_PRESERVED",
                    "impact_state": "UNKNOWN",
                    "extension_state": ext_hint,
                    "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
                    "funnel_stage": "7_branch_hypothetical_conflict_no_old_model",
                    "funnel_reached_max": 7,
                    "four_step_trace": {
                        "step1_scope_sat": True,
                        "step2_old_assertion_sat": True,
                        "step2_old_explicitly_modeled": False,
                        "step3_new_spec_sat": True,
                        "step4_new_and_old_unsat": True,
                        "degraded_reason": "old_behavior_unmodeled_step2_checked_assertion_self_sat_only",
                        "callsite_line": cs.get("callsite_line"),
                        "assertion_lines": obs_lines,
                        "row_index": inst.get("row_index"),
                    },
                    "proof_scope": f"degraded_no_old_model:{p_scope}",
                    "witness": {
                        "candidate_new_outcome_violating_old_assertion": step3_sat["witness"],
                        "assertion_lines": obs_lines,
                        "row_bindings": inst.get("env_bindings"),
                    },
                    "requires_weak_assertion_or_owner_check": True,
                }

            is_formal_proof = (p_scope == "finite_domain_exact" or p_scope.startswith("bounded_z3_smt"))
            c_status = "PROVEN_CONFLICT" if is_formal_proof else "FINITE_SAMPLE_CONFLICT_WITNESS"
            f_stage = "7_branch_proven_conflict" if is_formal_proof else "7_branch_finite_sample_conflict_witness"
            return {
                "clause_id": cid,
                "test_id": tid,
                "scope_status": "IN_SCOPE",
                "conflict_status": c_status,
                "weak_assertion_status": "NOT_APPLICABLE_CONFLICT",
                "caller_preserved_status": "NOT_PRESERVED",
                "impact_state": "CONFLICT",
                "extension_state": ext_hint,
                "joint_decision": "HIGH_PRIORITY_LOCALIZE_AND_PROTECT",
                "funnel_stage": f_stage,
                "funnel_reached_max": 7,
                "four_step_trace": {
                    "step1_scope_sat": True,
                    "step2_old_assertion_sat": True,
                    "step2_old_explicitly_modeled": True,
                    "step3_new_spec_sat": True,
                    "step4_new_and_old_unsat": True,
                    "callsite_line": cs.get("callsite_line"),
                    "assertion_lines": obs_lines,
                    "row_index": inst.get("row_index"),
                },
                "proof_scope": p_scope,
                "witness": {
                    "valid_new_outcome_violating_old_assertion": step3_sat["witness"],
                    "assertion_lines": obs_lines,
                    "row_bindings": inst.get("env_bindings"),
                },
                "requires_weak_assertion_or_owner_check": False,
            }

        # Step 4 was SAT (`8_compatible_new_behavior_exists`) -> run Stage 9 `check_weak_assertion`
        candidate_bad_preds = [*bad_bs, {"kind": "not_pred", "sub": new_b}]
        for bp in candidate_bad_preds:
            bad_conj = [bp, {"kind": "not_pred", "sub": new_b}, obs_pred]
            w_res = check_conjunction_satisfiability(bad_conj, filterwarnings_error=fw_err, runtime_dir=runtime_dir)
            if w_res["status"] == "SAT" and w_res["witness"] is not None:
                w_dict = w_res["witness"]
                w_out = Outcome(
                    kind=w_dict["kind"],
                    value=w_dict["value"],
                    exc_type=w_dict["exc_type"],
                    exc_msg=w_dict["exc_msg"],
                    warnings=tuple(tuple(x) for x in w_dict["warnings"]),
                )
                if (
                    eval_predicate_on_outcome(new_b, w_out) is False
                    and eval_predicate_on_outcome(obs_pred, w_out) is True
                ):
                    weak_witness_record = {
                        "faulty_outcome_accepted_by_old_assertion": w_dict,
                        "assertion_lines": obs_lines,
                        "callsite_line": cs.get("callsite_line"),
                        "row_bindings": inst.get("env_bindings"),
                        "proof_scope": w_res["proof_scope"],
                    }
                    break
        if weak_witness_record is not None:
            break

    if weak_witness_record is not None:
        return {
            "clause_id": cid,
            "test_id": tid,
            "scope_status": "IN_SCOPE",
            "conflict_status": "NO_DIRECT_CONFLICT",
            "weak_assertion_status": "WEAK_ASSERTION",
            "caller_preserved_status": "NOT_PRESERVED_WEAK_ASSERTION",
            "impact_state": "IN_SCOPE_WEAK_ASSERTION",
            "extension_state": ext_hint,
            "joint_decision": compute_joint_update_decision(
                impact_state="IN_SCOPE_WEAK_ASSERTION",
                extension_state=ext_hint,
            ),
            "funnel_stage": "9_valid_weak_assertion_witness",
            "funnel_reached_max": 9,
            "four_step_trace": {
                "step1_scope_sat": True,
                "assertion_origin_bound": True,
                "assertion_semantics_modeled": True,
                "step2_old_assertion_sat": True,
                "step2_old_explicitly_modeled": old_explicit,
                "step3_new_spec_sat": True,
                "step4_new_and_old_unsat": False,
                "weak_assertion_bad_witness_sat": True,
            },
            "proof_scope": weak_witness_record["proof_scope"],
            "witness": weak_witness_record,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Reached Stage 8 (compatible new behavior exists) and old assertion rejected all modeled faulty outcomes!
    return {
        "clause_id": cid,
        "test_id": tid,
        "scope_status": "IN_SCOPE",
        "conflict_status": "NO_DIRECT_CONFLICT",
        "weak_assertion_status": "REJECTS_BAD",
        "caller_preserved_status": (
            "EXISTING_ROWS_PRESERVED_BUT_EXTENSION_OWNER"
            if ext_hint == "CLEAR_OWNER"
            else "ASSERTION_ALREADY_HANDLES_NEW_BEHAVIOR"
        ),
        "impact_state": "EXISTING_INPUTS_PRESERVED",
        "extension_state": ext_hint,
        "joint_decision": compute_joint_update_decision(
            impact_state="EXISTING_INPUTS_PRESERVED",
            extension_state=ext_hint,
            other_clauses_excluded=(ext_hint == "CLEAR_NON_OWNER"),
        ),
        "funnel_stage": "8_assertion_rejects_modeled_bad",
        "funnel_reached_max": 8,
        "four_step_trace": {
            "step1_scope_sat": True,
            "assertion_origin_bound": True,
            "assertion_semantics_modeled": True,
            "step2_old_assertion_sat": True,
            "step2_old_explicitly_modeled": old_explicit,
            "step3_new_spec_sat": True,
            "step4_new_and_old_unsat": False,
            "weak_assertion_bad_witness_sat": False,
        },
        "proof_scope": step3_sat["proof_scope"],
        "witness": None,
        "requires_weak_assertion_or_owner_check": (ext_hint != "CLEAR_NON_OWNER"),
    }


def summarize_verification_funnel(
    clauses: list[dict[str, Any]],
    pair_results: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute exact 9-stage verification funnel & conservation audit across `pair_results`."""
    formalizable_clauses = [
        c for c in clauses
        if str(c.get("source_kind") or "UNKNOWN_AMBIGUOUS") != "UNKNOWN_AMBIGUOUS"
        and str(c.get("formalizability_tier") or "UNMODELED") in {"P0", "P1"}
    ]
    stage_buckets: dict[str, int] = {}
    for pr in pair_results:
        fs = str(pr.get("funnel_stage") or "unknown")
        stage_buckets[fs] = stage_buckets.get(fs, 0) + 1

    def _b(name: str) -> int:
        return stage_buckets.get(name, 0)

    total_pairs = len(pair_results)
    s2_pairs = total_pairs - _b("1_drop_unformalizable_clause")
    s2_clean_pairs = s2_pairs - _b("2_drop_p2_test_uncertainty")
    s3_callsite_found = s2_clean_pairs - _b("2_drop_no_target_callsite") - _b("2_drop_ambiguous_target_binding")
    s4_in_scope = s3_callsite_found - _b("3_branch_disjoint_scope") - _b("3_drop_dynamic_or_unknown_scope")
    s5_origin_bound = s4_in_scope - _b("4_drop_no_origin_bound_assertion")
    s5b_semantics_modeled = s5_origin_bound - _b("5_drop_assertion_semantics_unmodeled")
    s6_old_consistent = s5b_semantics_modeled - _b("5b_drop_old_baseline_inconsistent")
    s7_new_satisfiable = s6_old_consistent - _b("6_drop_unmodeled_new_behavior") - _b("6_drop_unsatisfiable_new_spec")
    conflicts_total = (
        _b("7_branch_proven_conflict")
        + _b("7_branch_finite_sample_conflict_witness")
        + _b("7_branch_hypothetical_conflict_no_old_model")
    )
    s8_compatible_new = s7_new_satisfiable - conflicts_total
    s9_weak_witness = _b("9_valid_weak_assertion_witness")
    s8_rejects_bad = _b("8_assertion_rejects_modeled_bad")

    return {
        "clauses_total": len(clauses),
        "clauses_formalizable_p0_p1": len(formalizable_clauses),
        "stage1_atomic_pairs": total_pairs,
        "stage2_formalizable_pairs": s2_clean_pairs,
        "stage3_target_callsite_found_pairs": s3_callsite_found,
        "stage4_in_change_scope_pairs": s4_in_scope,
        "stage5_assertion_origin_bound_pairs": s5_origin_bound,
        "stage5b_assertion_semantics_modeled_pairs": s5b_semantics_modeled,
        "stage6_old_behavior_consistent_pairs": s6_old_consistent,
        "stage7_new_spec_satisfiable_pairs": s7_new_satisfiable,
        "stage8_compatible_new_behavior_pairs": s8_compatible_new,
        "stage9_valid_weak_assertion_witness_pairs": s9_weak_witness,
        "branches_and_drops": {
            "drop_unformalizable_clause": _b("1_drop_unformalizable_clause"),
            "drop_p2_test_uncertainty": _b("2_drop_p2_test_uncertainty"),
            "drop_no_target_callsite": _b("2_drop_no_target_callsite"),
            "drop_ambiguous_target_binding": _b("2_drop_ambiguous_target_binding"),
            "branch_proven_disjoint_scope": _b("3_branch_disjoint_scope"),
            "drop_dynamic_or_unknown_scope": _b("3_drop_dynamic_or_unknown_scope"),
            "drop_no_origin_bound_assertion": _b("4_drop_no_origin_bound_assertion"),
            "drop_assertion_semantics_unmodeled": _b("5_drop_assertion_semantics_unmodeled"),
            "drop_old_baseline_inconsistent": _b("5b_drop_old_baseline_inconsistent"),
            "drop_unmodeled_new_behavior": _b("6_drop_unmodeled_new_behavior"),
            "drop_unsatisfiable_new_spec": _b("6_drop_unsatisfiable_new_spec"),
            "branch_proven_conflict": _b("7_branch_proven_conflict"),
            "branch_finite_sample_conflict_witness": _b("7_branch_finite_sample_conflict_witness"),
            "branch_hypothetical_conflict_no_old_model": _b("7_branch_hypothetical_conflict_no_old_model"),
            "terminal_assertion_rejects_modeled_bad": s8_rejects_bad,
            "terminal_valid_weak_assertion_witness": s9_weak_witness,
        },
        "conservation_ok": (s8_compatible_new == s9_weak_witness + s8_rejects_bad),
    }


def run_machine_verification(
    *,
    contract_doc: dict[str, Any],
    test_models_doc: dict[str, Any],
    runtime_dir: str | None = None,
) -> dict[str, Any]:
    """Run pairwise machine verification across all clauses and modeled candidate tests."""
    clauses = list(contract_doc.get("normalized_clauses") or contract_doc.get("clauses") or [])
    test_models = list(test_models_doc.get("test_models") or [])

    pair_results: list[dict[str, Any]] = []
    proven_conflict_formal_count = 0
    finite_sample_conflict_witness_count = 0
    hypothetical_conflict_no_old_model_count = 0
    valid_weak_witness_count = 0
    preserved_counterevidence_count = 0
    zero_callsite_disjoint_violation_count = 0
    unknown_count = 0
    satisfiable_pair_count = 0
    evaluated_modeled_pairs = 0

    for c in clauses:
        for tm in test_models:
            res = verify_clause_against_test(clause=c, test_model=tm, runtime_dir=runtime_dir)
            pair_results.append(res)

            trace = res.get("four_step_trace") or {}
            if c.get("formalizability_tier") in {"P0", "P1"} and res["scope_status"] == "IN_SCOPE":
                if trace.get("assertion_semantics_modeled") is True or trace.get("mechanism") == "xfail_marker_flip":
                    evaluated_modeled_pairs += 1
                    if (
                        trace.get("step1_scope_sat") is True
                        and trace.get("step2_old_assertion_sat") is True
                        and trace.get("step3_new_spec_sat") is True
                    ):
                        satisfiable_pair_count += 1

            if res["scope_status"] == "DISJOINT_SCOPE" and (res.get("witness") or {}).get("resolved_callsite_count", 0) == 0:
                zero_callsite_disjoint_violation_count += 1

            if res["conflict_status"] == "PROVEN_CONFLICT":
                proven_conflict_formal_count += 1
            elif res["conflict_status"] == "FINITE_SAMPLE_CONFLICT_WITNESS":
                finite_sample_conflict_witness_count += 1
            elif res["conflict_status"] == "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL":
                hypothetical_conflict_no_old_model_count += 1

            if res["weak_assertion_status"] == "WEAK_ASSERTION":
                valid_weak_witness_count += 1
            if res["caller_preserved_status"] == "PRESERVED_COUNTEREVIDENCE":
                preserved_counterevidence_count += 1
            if res["impact_state"] == "UNKNOWN":
                unknown_count += 1

    # Aggregate per-test 2D recommendation across ALL clauses
    by_test: dict[str, list[dict[str, Any]]] = {}
    for pr in pair_results:
        by_test.setdefault(pr["test_id"], []).append(pr)

    per_test_summary: dict[str, dict[str, Any]] = {}
    for tid, prs in sorted(by_test.items()):
        has_proven_conflict = any(p["conflict_status"] == "PROVEN_CONFLICT" for p in prs)
        has_finite_conflict = any(p["conflict_status"] == "FINITE_SAMPLE_CONFLICT_WITNESS" for p in prs)
        has_hyp_conflict = any(p["conflict_status"] == "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL" for p in prs)
        has_conflict = any(p["impact_state"] == "CONFLICT" for p in prs)
        has_weak = any(p["impact_state"] == "IN_SCOPE_WEAK_ASSERTION" for p in prs)
        any_owner = any(p["extension_state"] == "CLEAR_OWNER" for p in prs)
        all_non_owner_preserved = (
            len(prs) == len(clauses)
            and len(clauses) > 0
            and all(
                p["scope_status"] in {"DISJOINT_SCOPE", "IN_SCOPE"}
                and p["impact_state"] == "EXISTING_INPUTS_PRESERVED"
                and p["extension_state"] == "CLEAR_NON_OWNER"
                for p in prs
            )
        )
        if has_conflict:
            rec = "HIGH_PRIORITY_LOCALIZE_AND_PROTECT"
        elif has_weak:
            rec = "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE"
        elif any_owner:
            rec = "RETAIN_AND_CHECK_IN_PLACE_EXTENSION"
        elif all_non_owner_preserved:
            rec = "SUPPORT_EXCLUSION"
        else:
            rec = "DO_NOT_AUTO_REMOVE_KEEP_CONSERVATIVE"

        per_test_summary[tid] = {
            "overall_recommendation": rec,
            "has_conflict": has_conflict,
            "has_proven_conflict": has_proven_conflict,
            "has_finite_sample_conflict_witness": has_finite_conflict,
            "has_hypothetical_conflict_no_old_model": has_hyp_conflict,
            "has_weak_assertion_witness": has_weak,
            "is_extension_owner": any_owner,
            "all_clauses_non_owner_preserved": all_non_owner_preserved,
        }

    clause_coverage: dict[str, dict[str, Any]] = {}
    for c in clauses:
        cid = str(c["clause_id"])
        c_prs = [p for p in pair_results if p["clause_id"] == cid]
        in_scope_tids = [p["test_id"] for p in c_prs if p["scope_status"] == "IN_SCOPE"]
        conflict_tids = [p["test_id"] for p in c_prs if p["impact_state"] == "CONFLICT"]
        weak_tids = [p["test_id"] for p in c_prs if p["impact_state"] == "IN_SCOPE_WEAK_ASSERTION"]
        owner_tids = [p["test_id"] for p in c_prs if p["extension_state"] == "CLEAR_OWNER"]
        clause_coverage[cid] = {
            "in_scope_tests": in_scope_tids,
            "conflict_tests": conflict_tids,
            "weak_assertion_tests": weak_tids,
            "extension_owner_tests": owner_tids,
            "needs_search_expansion": (
                c.get("source_kind") != "UNKNOWN_AMBIGUOUS"
                and not conflict_tids
                and not weak_tids
                and not owner_tids
            ),
        }

    funnel = summarize_verification_funnel(clauses, pair_results)

    return {
        "schema": VERIFICATION_REPORT_SCHEMA,
        "modeler_version": test_models_doc.get("modeler_version"),
        "pair_results": pair_results,
        "per_test_summary": per_test_summary,
        "clause_coverage": clause_coverage,
        "verification_funnel": funnel,
        "verification_metrics": {
            "total_pairs": len(pair_results),
            "evaluated_in_scope_modeled_pairs": evaluated_modeled_pairs,
            "satisfiable_step123_pairs": satisfiable_pair_count,
            "satisfiability_rate": round(satisfiable_pair_count / evaluated_modeled_pairs, 4) if evaluated_modeled_pairs else 1.0,
            "proven_conflict_count": proven_conflict_formal_count,
            "proven_conflict_formal_count": proven_conflict_formal_count,
            "finite_sample_conflict_witness_count": finite_sample_conflict_witness_count,
            "hypothetical_conflict_no_old_model_count": hypothetical_conflict_no_old_model_count,
            "four_step_conflict_total_count": proven_conflict_formal_count + finite_sample_conflict_witness_count,
            "valid_weak_witness_count": valid_weak_witness_count,
            "preserved_counterevidence_count": preserved_counterevidence_count,
            "zero_callsite_disjoint_violation_count": zero_callsite_disjoint_violation_count,
            "unknown_count": unknown_count,
            "soundness_note": (
                "Zero/ambiguous/dynamic callsites ALWAYS yield UNKNOWN (never DISJOINT_SCOPE or SUPPORT_EXCLUSION); "
                "PROVEN_CONFLICT, FINITE_SAMPLE_CONFLICT_WITNESS, and HYPOTHETICAL_CONFLICT_NO_OLD_MODEL are strictly separated."
            ),
        },
    }
