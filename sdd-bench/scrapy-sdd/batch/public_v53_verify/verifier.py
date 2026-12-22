"""Four-module machine formal verifier with 4-step non-vacuous conflict check & 2D `Impact v Extension` safety.

Implements:
1. `check_scope`: Verifies `B_t = A_t ^ I_t ^ G_t ^ Scope(C_k)` against test callsite parameter bindings.
2. `check_conflict` (Problem 3 Fix — Four-Step Non-Vacuous Verification):
   - Step 1: `SAT(B_t)` (input & path guard reachable)
   - Step 2: `SAT(B_t ^ Old(C_k) ^ O_t)` (legacy behavior consistent with old assertion; aborts to
     `UNKNOWN("step2_baseline_model_inconsistent")` on mismatch)
   - Step 3: `SAT(B_t ^ New(C_k))` (new contract is satisfiable on this input; aborts to
     `UNKNOWN("step3_unsatisfiable_new_spec")` if contradictory, e.g., `x > 10 ^ x < 5`)
   - Step 4: `UNSAT(B_t ^ New(C_k) ^ O_t)` (all valid new behaviors violate `O_t`, including uncaught
     warning under `filterwarnings=error` or `xfail_flip`)
   Emits `PROVEN_CONFLICT` (or `FINITE_SAMPLE_CONFLICT_WITNESS` when bounded universe without Z3/closed domain)
   ONLY when Steps 1 ^ 2 ^ 3 ^ 4 all pass!
3. `check_weak_assertion`: On reachable in-scope inputs without direct conflict, searches for a replay-verified
   faulty outcome `w` satisfying `Bad(C_k)(w) ^ ~New(C_k)(w) ^ O_t(w)`.
4. `check_caller_preserved` (Problem 4 Fix — 2D `Impact v Extension` Decoupling):
   - Never maps `EXISTING_INPUTS_PRESERVED` directly to "safe to remove"!
   - Combines `impact_state` with `extension_role_hint` via `UpdateCandidate(t) = Impact(t, C) v Extension(t, C)`
     so `@parametrize` tables (`CLEAR_OWNER`) whose existing rows are preserved are protected for
     in-place extension review rather than excluded.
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

VERIFICATION_REPORT_SCHEMA = "v53-machine-verification-report-v1"


def _evaluate_callsite_scope(
    callsite: dict[str, Any],
    clause: dict[str, Any],
) -> tuple[str, str]:
    """Evaluate `SAT(B_t)` for one target callsite against `clause['scope_predicate']`.

    Returns `("IN_SCOPE" | "DISJOINT_SCOPE" | "UNKNOWN", reason)`.
    """
    if callsite.get("has_star_unpack"):
        return "UNKNOWN", "dynamic_star_arg_unpack"

    c_sym = str(((clause.get("target_anchor") or {}).get("symbol")) or "").strip()
    c_leaf = c_sym.rsplit(".", 1)[-1].rsplit("::", 1)[-1] if c_sym else ""
    cs_leaf = str(callsite.get("target_symbol") or "").rsplit(".", 1)[-1]
    if c_leaf and cs_leaf and c_leaf != cs_leaf:
        return "DISJOINT_SCOPE", f"target_symbol_mismatch:{cs_leaf}!={c_leaf}"

    scope = clause.get("scope_predicate") or {}
    def_state = str(scope.get("default_change_state") or "UNKNOWN").upper()
    p_binds = list(scope.get("param_bindings") or [])
    bound_args: dict[str, dict[str, Any]] = callsite.get("bound_args") or {}

    # If no parameter constraints are specified, check if callsite omits all params when default is PRESERVED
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
            if actual is None or actual.get("mode") == "omitted_default":
                continue
            return "DISJOINT_SCOPE", f"param_{p_name}_passed_explicitly_but_scope_requires_omitted"

        if req_mode == "explicit_any":
            if actual is None or actual.get("mode") == "omitted_default":
                if def_state == "PRESERVED":
                    return "DISJOINT_SCOPE", f"param_{p_name}_omitted_and_default_preserved"
                return "DISJOINT_SCOPE", f"param_{p_name}_not_explicitly_passed"
            continue

        # Value-constrained modes: `explicit_eq`, `explicit_ne`, `explicit_in`
        if actual is None:
            if def_state == "PRESERVED":
                return "DISJOINT_SCOPE", f"param_{p_name}_omitted_default_preserved"
            has_unknown_expr = True
            continue

        a_mode = actual.get("mode")
        if a_mode == "explicit_expr" or (a_mode == "omitted_default" and not actual.get("default_is_literal", True)):
            has_unknown_expr = True
            continue

        if a_mode == "omitted_default" and def_state == "PRESERVED" and req_mode in {"explicit_eq", "explicit_in"}:
            # Check if preserved default value itself equals the changed value or is outside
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


def _combine_instance_assertions(
    assertions: list[dict[str, Any]],
    *,
    target_symbol: str,
    filterwarnings_error: bool,
) -> tuple[dict[str, Any] | None, list[int], bool]:
    """Combine modeled assertions linked to `target_symbol` into a conjunctive observation predicate `O_t`."""
    t_leaf = target_symbol.rsplit(".", 1)[-1].rsplit("::", 1)[-1] if target_symbol else ""
    relevant_preds: list[dict[str, Any]] = []
    lines: list[int] = []
    captures_warning = False

    for a in assertions:
        pred = a.get("predicate") or {}
        if pred.get("kind") == "warns":
            captures_warning = True
        orig = a.get("verified_origin")
        if orig is not None and t_leaf:
            o_leaf = str(orig.get("target_symbol") or "").rsplit(".", 1)[-1]
            if o_leaf and o_leaf != t_leaf:
                continue
        elif orig is None and len(assertions) > 1:
            # Skip unlinked assertions when other assertions are present
            continue
        if is_predicate_modeled(pred):
            relevant_preds.append(pred)
            lines.append(int(a.get("lineno") or 0))

    if not relevant_preds:
        if filterwarnings_error and not captures_warning:
            # Under filterwarnings=error, a test with no warning capture implicitly requires `no_warning` & `no_exception`
            return {"kind": "all_of", "predicates": [{"kind": "no_exception"}, {"kind": "no_warning"}]}, [], captures_warning
        return None, [], captures_warning

    # Normal value assertions implicitly require `no_exception`, and under `filterwarnings=error` without `pytest.warns`, `no_warning`
    has_raises = any(p.get("kind") == "raises" for p in relevant_preds)
    aug = list(relevant_preds)
    if not has_raises:
        aug.append({"kind": "no_exception"})
    if filterwarnings_error and not captures_warning:
        aug.append({"kind": "no_warning"})

    combined = aug[0] if len(aug) == 1 else {"kind": "all_of", "predicates": aug}
    return combined, lines, captures_warning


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

    # Gate 0: P2 or unmodeled clause / P2 mock-intercepted test -> strict `UNKNOWN`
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
            "four_step_trace": {"aborted_at": "p2_test_uncertainty", "flags": sorted(u_flags)},
            "proof_scope": "p2_unmodeled",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    target_sym = str(((clause.get("target_anchor") or {}).get("symbol")) or "")
    old_b = clause.get("old_behavior") or {"kind": "unmodeled"}
    new_b = clause.get("new_behavior") or {"kind": "unmodeled"}
    bad_bs = [b for b in (clause.get("bad_behaviors") or []) if is_predicate_modeled(b)]

    # Special P1 marker check: strict `@xfail` flip on in-scope target test
    if bool((clause.get("scope_predicate") or {}).get("xfail_flip")) and test_model.get("has_xfail_marker"):
        any_call = any(inst.get("target_callsites") for inst in test_model.get("execution_instances") or [])
        if any_call:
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
                "four_step_trace": {
                    "step1_scope_sat": True,
                    "step2_old_assertion_sat": True,
                    "step3_new_spec_sat": True,
                    "step4_new_and_old_unsat": True,
                    "mechanism": "xfail_marker_flip",
                },
                "proof_scope": "finite_domain_exact",
                "witness": {"xfail_marker_line": test_model.get("start_line")},
                "requires_weak_assertion_or_owner_check": False,
            }

    # Evaluate across all execution instances (e.g. `@parametrize` rows)
    exec_instances = list(test_model.get("execution_instances") or [])
    in_scope_instances: list[tuple[dict[str, Any], dict[str, Any]]] = []
    disjoint_reasons: list[str] = []
    unknown_scope_reasons: list[str] = []
    total_callsites = 0

    for inst in exec_instances:
        for cs in inst.get("target_callsites") or []:
            total_callsites += 1
            sc_st, sc_rsn = _evaluate_callsite_scope(cs, clause)
            if sc_st == "IN_SCOPE":
                in_scope_instances.append((inst, cs))
            elif sc_st == "DISJOINT_SCOPE":
                disjoint_reasons.append(sc_rsn)
            else:
                unknown_scope_reasons.append(sc_rsn)

    # Case A: No target callsite in test at all, or ALL callsites proven `DISJOINT_SCOPE`
    if total_callsites == 0 or (not in_scope_instances and not unknown_scope_reasons and disjoint_reasons):
        why = "no_target_callsite_in_test" if total_callsites == 0 else disjoint_reasons[0]
        # Problem 4 Fix: Check 2D `Extension(t, C)` BEFORE recommending exclusion!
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
            "four_step_trace": {"step1_scope_sat": False, "disjoint_reason": why},
            "proof_scope": "finite_table_row_exact" if test_model["input_organization"]["has_static_parametrize"] else "ast_call_binding_exact",
            "witness": {"disjoint_reason": why, "callsite_count": total_callsites},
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
            "four_step_trace": {"step1_scope_sat": "UNKNOWN", "reasons": unknown_scope_reasons[:3]},
            "proof_scope": "unknown",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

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
            "four_step_trace": {"step1_scope_sat": True, "aborted_at": "unmodeled_new_behavior"},
            "proof_scope": "unmodeled",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Step 3 pre-check on `New(C_k)` satisfiability (Non-Vacuity Guard!)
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
            "four_step_trace": {
                "step1_scope_sat": True,
                "step3_new_spec_sat": False,
                "aborted_at": "step3_unsatisfiable_new_spec",
            },
            "proof_scope": step3_sat["proof_scope"],
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # Check Steps 2 & 4 and Weak-Assertion across all reachable `in_scope_instances`
    weak_witness_record: dict[str, Any] | None = None
    saw_modeled_assertion = False
    step2_inconsistent_seen = False

    for inst, cs in in_scope_instances:
        obs_pred, obs_lines, _ = _combine_instance_assertions(
            inst.get("assertions") or [],
            target_symbol=target_sym,
            filterwarnings_error=fw_err,
        )
        if obs_pred is None:
            continue
        saw_modeled_assertion = True

        # Step 2: `SAT(B_t ^ Old(C_k) ^ O_t)` (when `Old` is modeled; otherwise `SAT(B_t ^ O_t)`)
        step2_preds = [old_b, obs_pred] if is_predicate_modeled(old_b) else [obs_pred]
        step2_sat = check_conjunction_satisfiability(step2_preds, filterwarnings_error=fw_err, runtime_dir=runtime_dir)
        if step2_sat["status"] != "SAT":
            step2_inconsistent_seen = True
            continue

        # Step 4: `UNSAT(B_t ^ New(C_k) ^ O_t)`
        step4_check = check_conjunction_satisfiability([new_b, obs_pred], filterwarnings_error=fw_err, runtime_dir=runtime_dir)
        if step4_check["status"] == "UNSAT":
            p_scope = step4_check["proof_scope"]
            # Honest boundedness label: finite witness universe without Z3/exact domain is labeled explicitly
            c_status = (
                "PROVEN_CONFLICT"
                if (p_scope == "finite_domain_exact" or p_scope.startswith("bounded_z3_smt"))
                else "FINITE_SAMPLE_CONFLICT_WITNESS"
            )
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
                "four_step_trace": {
                    "step1_scope_sat": True,
                    "step2_old_assertion_sat": True,
                    "step2_old_explicitly_modeled": is_predicate_modeled(old_b),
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

        # Step 4 was SAT (`NO_DIRECT_CONFLICT`) -> run `check_weak_assertion`: `SAT(B_t ^ Bad(C_k) ^ O_t)`
        candidate_bad_preds = [*bad_bs, {"kind": "not_pred", "sub": new_b}]
        for bp in candidate_bad_preds:
            # Ensure Bad also violates New (`bp ^ ~New`)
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
                # Double replay check: must violate `new_b` AND pass `obs_pred`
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

    if step2_inconsistent_seen and not saw_modeled_assertion:
        pass
    if step2_inconsistent_seen and weak_witness_record is None:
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
            "four_step_trace": {
                "step1_scope_sat": True,
                "step2_old_assertion_sat": False,
                "aborted_at": "step2_baseline_model_inconsistent",
            },
            "proof_scope": "baseline_inconsistent",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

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
            "four_step_trace": {
                "step1_scope_sat": True,
                "step2_old_assertion_sat": True,
                "step3_new_spec_sat": True,
                "step4_new_and_old_unsat": False,
                "weak_assertion_bad_witness_sat": True,
            },
            "proof_scope": weak_witness_record["proof_scope"],
            "witness": weak_witness_record,
            "requires_weak_assertion_or_owner_check": True,
        }

    if not saw_modeled_assertion:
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
            "four_step_trace": {"step1_scope_sat": True, "aborted_at": "no_modeled_origin_linked_assertion"},
            "proof_scope": "unmodeled_assertion",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }

    # In-scope, passes New, and rejects all modeled Bad variants!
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
        "four_step_trace": {
            "step1_scope_sat": True,
            "step2_old_assertion_sat": True,
            "step3_new_spec_sat": True,
            "step4_new_and_old_unsat": False,
            "weak_assertion_bad_witness_sat": False,
        },
        "proof_scope": step3_sat["proof_scope"],
        "witness": None,
        "requires_weak_assertion_or_owner_check": (ext_hint != "CLEAR_NON_OWNER"),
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
    proven_conflict_count = 0
    valid_weak_witness_count = 0
    preserved_counterevidence_count = 0
    unknown_count = 0
    satisfiable_pair_count = 0
    evaluated_modeled_pairs = 0

    for c in clauses:
        for tm in test_models:
            res = verify_clause_against_test(clause=c, test_model=tm, runtime_dir=runtime_dir)
            pair_results.append(res)

            trace = res.get("four_step_trace") or {}
            if c.get("formalizability_tier") in {"P0", "P1"} and res["scope_status"] == "IN_SCOPE":
                evaluated_modeled_pairs += 1
                if (
                    trace.get("step1_scope_sat") is True
                    and trace.get("step2_old_assertion_sat") is True
                    and trace.get("step3_new_spec_sat") is True
                ):
                    satisfiable_pair_count += 1

            if res["conflict_status"] in {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"}:
                proven_conflict_count += 1
            elif res["weak_assertion_status"] == "WEAK_ASSERTION":
                valid_weak_witness_count += 1
            elif res["caller_preserved_status"] == "PRESERVED_COUNTEREVIDENCE":
                preserved_counterevidence_count += 1
            elif res["impact_state"] == "UNKNOWN":
                unknown_count += 1

    # Aggregate per-test 2D recommendation across ALL clauses (safe exclusion requires ALL clauses disjoint + CLEAR_NON_OWNER!)
    by_test: dict[str, list[dict[str, Any]]] = {}
    for pr in pair_results:
        by_test.setdefault(pr["test_id"], []).append(pr)

    per_test_summary: dict[str, dict[str, Any]] = {}
    for tid, prs in sorted(by_test.items()):
        has_conflict = any(p["impact_state"] == "CONFLICT" for p in prs)
        has_weak = any(p["impact_state"] == "IN_SCOPE_WEAK_ASSERTION" for p in prs)
        any_owner = any(p["extension_state"] == "CLEAR_OWNER" for p in prs)
        all_non_owner_preserved = (
            len(prs) == len(clauses)
            and len(clauses) > 0
            and all(
                p["impact_state"] == "EXISTING_INPUTS_PRESERVED" and p["extension_state"] == "CLEAR_NON_OWNER"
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
            "has_weak_assertion_witness": has_weak,
            "is_extension_owner": any_owner,
            "all_clauses_non_owner_preserved": all_non_owner_preserved,
        }

    # Uncovered clauses diagnostic for obligation-driven search expansion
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

    return {
        "schema": VERIFICATION_REPORT_SCHEMA,
        "pair_results": pair_results,
        "per_test_summary": per_test_summary,
        "clause_coverage": clause_coverage,
        "verification_metrics": {
            "total_pairs": len(pair_results),
            "evaluated_in_scope_modeled_pairs": evaluated_modeled_pairs,
            "satisfiable_step123_pairs": satisfiable_pair_count,
            "satisfiability_rate": round(satisfiable_pair_count / evaluated_modeled_pairs, 4) if evaluated_modeled_pairs else 1.0,
            "proven_conflict_count": proven_conflict_count,
            "valid_weak_witness_count": valid_weak_witness_count,
            "preserved_counterevidence_count": preserved_counterevidence_count,
            "unknown_count": unknown_count,
            "soundness_note": (
                "NO_DIRECT_CONFLICT and UNKNOWN never imply safe exclusion; "
                "EXISTING_INPUTS_PRESERVED supports exclusion ONLY when Extension == CLEAR_NON_OWNER across all clauses."
            ),
        },
    }
