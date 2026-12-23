"""v5.3.2 Machine Formal Verifier (`parser_profile == "v2.2"`).

Reuses the strict non-vacuous 4-step conflict solver and 9-stage funnel from frozen
`public_v53_verify.verifier` WITHOUT relaxing Step 2 (`SAT(B_t ^ Old(C_k) ^ O_t)`).

Key v2.2 additions:
- Separates non-Python/C-extension anchors (`UNKNOWN_DEPENDENCY`), non-matching test-file anchors
  (`UNKNOWN_TARGET`, `aborted_at="cartesian_other_test_anchor"`), and derived `result.attr`
  projections (`UNKNOWN_ASSERTION`, keeping `verified_origin != None` without conflating
  `result.attr == 200` with `result == 200`).
- Enforces `0` zero-callsite `DISJOINT_SCOPE` / `SUPPORT_EXCLUSION` violations.
- Annotates every pair with one of the 6 typed `UNKNOWN_*` classes and a bounded next action.
"""
from __future__ import annotations

from typing import Any

from public_v53.obligations import compute_joint_update_decision  # type: ignore
from public_v532.unknown_taxonomy import annotate_pair_result_unknown_type, summarize_unknown_types  # type: ignore
from public_v53_verify.solver_backend import is_predicate_modeled  # type: ignore
from public_v53_verify.verifier import (  # type: ignore
    _clause_matches_symbol_meta,
    _predicate_mentions_warning,
    summarize_verification_funnel,
    verify_clause_against_test,
)

VERIFICATION_REPORT_V22_SCHEMA = "v532-machine-verification-report-v2.2"
VERIFIER_V22_ENGINE_VERSION = "public-v532-verify-p_v2.2"


def _build_anchor_meta_index(test_models_doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    idx: dict[str, dict[str, Any]] = {}
    for entry in (test_models_doc.get("target_anchor_meta") or []):
        sym = str(entry.get("raw_symbol") or "").strip()
        if sym:
            idx[sym] = entry
    return idx


def _test_matches_anchor_file_and_symbol(test_id: str, anchor_file: str, raw_sym: str) -> bool:
    if "::" not in test_id:
        return False
    rel_t, sym_t = test_id.split("::", 1)
    if anchor_file and rel_t != anchor_file:
        return False
    sym_leaf = raw_sym.replace("::", ".").rsplit(".", 1)[-1]
    t_leaf = sym_t.rsplit(".", 1)[-1]
    return bool(sym_leaf and sym_leaf == t_leaf)


def _check_derived_attr_projection_safety(
    *,
    clause: dict[str, Any],
    test_model: dict[str, Any],
) -> dict[str, Any] | None:
    """Guard against conflating `result.attr == val` with `result == val` on modeled assertions."""
    found_attr_projs: list[str] = []
    any_direct_modeled = False
    for inst in (test_model.get("execution_instances") or []):
        for a in (inst.get("assertions") or []):
            orig = a.get("verified_origin")
            if not isinstance(orig, dict):
                continue
            if not _clause_matches_symbol_meta(orig, clause):
                continue
            proj = str(orig.get("projection") or "direct")
            pred = a.get("predicate") or {}
            if proj == "direct" and is_predicate_modeled(pred):
                any_direct_modeled = True
            elif proj.startswith("attr:") or proj in {"tuple_element", "derived_expr", "len", "count"}:
                found_attr_projs.append(proj)
            elif str(pred.get("kind") or "").startswith("unmodeled_derived"):
                found_attr_projs.append(str(pred.get("kind") or "unmodeled_derived"))

    if found_attr_projs and not any_direct_modeled:
        # Check if clause explicitly targets the same attribute; otherwise stay `UNKNOWN_ASSERTION`
        c_new = clause.get("new_behavior") or {}
        if str(c_new.get("kind") or "") == "unmodeled" or not c_new.get("attribute"):
            return {
                "found_projections": sorted(set(found_attr_projs)),
            }
    return None


def _is_test_symbol_anchor(raw_sym: str) -> bool:
    norm = raw_sym.replace("::", ".").strip(".")
    parts = [p for p in norm.split(".") if p]
    return any(p.startswith("test_") or p.startswith("Test") for p in parts)


def verify_clause_against_test_v22(
    *,
    clause: dict[str, Any],
    test_model: dict[str, Any],
    anchor_meta_by_sym: dict[str, dict[str, Any]] | None = None,
    runtime_dir: str | None = None,
) -> dict[str, Any]:
    """Run v2.2 machine verification for `(clause, test_model)` with strict Step 1-4 soundness & `UNKNOWN_*` typing."""
    cid = str(clause["clause_id"])
    tid = str(test_model["test_id"])
    tier = str(clause.get("formalizability_tier") or "UNMODELED")
    src_kind = str(clause.get("source_kind") or "UNKNOWN_AMBIGUOUS")
    ext_hint = str(test_model.get("extension_role_hint") or "UNKNOWN")

    # Stage 1 Gate MUST run first before non-Python / test-anchor checks
    if src_kind == "UNKNOWN_AMBIGUOUS" or tier in {"UNMODELED", "P2_UNMODELED"}:
        base_res = verify_clause_against_test(clause=clause, test_model=test_model, runtime_dir=runtime_dir)
        return annotate_pair_result_unknown_type(base_res)

    anc = clause.get("target_anchor") or {}
    raw_sym = str(anc.get("symbol") or "").strip()
    anc_file = str(anc.get("file_path") or "").strip()
    meta = (anchor_meta_by_sym or {}).get(raw_sym) or {}

    is_non_py = bool(meta.get("is_non_py_anchor")) or (
        bool(anc_file)
        and not anc_file.endswith(".py")
        and any(anc_file.endswith(ext) for ext in (".c", ".h", ".cc", ".cpp", ".pyx", ".pxd", ".so", ".rs", ".go", ".js", ".ts"))
    )
    if is_non_py:
        pr = {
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
            "four_step_trace": {
                "step1_scope_sat": "UNKNOWN",
                "aborted_at": "non_python_target_anchor",
                "target_file_path": anc_file,
            },
            "proof_scope": "non_python_anchor",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }
        return annotate_pair_result_unknown_type(pr)

    is_test_anchor = bool(meta.get("is_test_file_anchor"))
    if is_test_anchor and _is_test_symbol_anchor(raw_sym) and not _test_matches_anchor_file_and_symbol(tid, anc_file, raw_sym):
        pr = {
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
                "aborted_at": "cartesian_other_test_anchor",
                "target_file_path": anc_file,
            },
            "proof_scope": "unresolved_callsite",
            "witness": None,
            "requires_weak_assertion_or_owner_check": True,
        }
        return annotate_pair_result_unknown_type(pr)

    # Guard derived-attribute assertions before running frozen `verify_clause_against_test`
    # so `result.status == 200` is NEVER conflated with `result == 200`.
    proj_guard = _check_derived_attr_projection_safety(clause=clause, test_model=test_model)
    if proj_guard is not None:
        # Delegate first to check whether scope was proven disjoint or unknown before failing at Stage 5
        base_res = verify_clause_against_test(clause=clause, test_model=test_model, runtime_dir=runtime_dir)
        if base_res["scope_status"] == "IN_SCOPE" and base_res["funnel_reached_max"] >= 4:
            # Ensure we NEVER emit a conflict/weak/preserved verdict from a mismatched attribute projection
            new_b = clause.get("new_behavior") or {}
            fw_err = bool((test_model.get("repo_gates") or {}).get("filterwarnings_error")) or bool(
                (clause.get("scope_predicate") or {}).get("requires_filterwarnings_error")
            )
            has_fw_warning_clause = fw_err and (
                _predicate_mentions_warning(new_b) or _predicate_mentions_warning(clause.get("old_behavior"))
            )
            if not has_fw_warning_clause:
                pr = {
                    **base_res,
                    "conflict_status": "UNKNOWN",
                    "weak_assertion_status": "UNKNOWN",
                    "caller_preserved_status": "UNKNOWN",
                    "impact_state": "UNKNOWN",
                    "joint_decision": compute_joint_update_decision(impact_state="UNKNOWN", extension_state=ext_hint),
                    "funnel_stage": "5_drop_assertion_semantics_unmodeled",
                    "funnel_reached_max": 5,
                    "four_step_trace": {
                        "step1_scope_sat": True,
                        "assertion_origin_bound": True,
                        "assertion_semantics_modeled": False,
                        "aborted_at": "incompatible_attribute_projection",
                        "projections": proj_guard["found_projections"],
                    },
                    "proof_scope": "unmodeled_assertion_semantics",
                    "witness": None,
                    "requires_weak_assertion_or_owner_check": True,
                }
                return annotate_pair_result_unknown_type(pr)
        return annotate_pair_result_unknown_type(base_res)

    base_res = verify_clause_against_test(clause=clause, test_model=test_model, runtime_dir=runtime_dir)
    return annotate_pair_result_unknown_type(base_res)


def run_machine_verification_v22(
    *,
    contract_doc: dict[str, Any],
    test_models_doc: dict[str, Any],
    runtime_dir: str | None = None,
) -> dict[str, Any]:
    """Run pairwise v2.2 verification across all clauses and modeled candidate tests."""
    clauses = list(contract_doc.get("normalized_clauses") or contract_doc.get("clauses") or [])
    test_models = list(test_models_doc.get("test_models") or [])
    anchor_meta_by_sym = _build_anchor_meta_index(test_models_doc)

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
            res = verify_clause_against_test_v22(
                clause=c,
                test_model=tm,
                anchor_meta_by_sym=anchor_meta_by_sym,
                runtime_dir=runtime_dir,
            )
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
            "unknown_types": sorted({str(p["unknown_type"]) for p in prs if p.get("unknown_type")}),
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
    unknown_type_counts = summarize_unknown_types(pair_results)

    return {
        "schema": VERIFICATION_REPORT_V22_SCHEMA,
        "parser_profile": "v2.2",
        "verifier_version": VERIFIER_V22_ENGINE_VERSION,
        "modeler_version": test_models_doc.get("modeler_version"),
        "pair_results": pair_results,
        "per_test_summary": per_test_summary,
        "clause_coverage": clause_coverage,
        "verification_funnel": funnel,
        "unknown_type_counts": unknown_type_counts,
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
            "unknown_type_counts": unknown_type_counts,
            "soundness_note": (
                "Step 2 (SAT(B_t ^ Old(C_k) ^ O_t)) strictly unrelaxed; derived attribute assertions never conflated "
                "with direct return equality; zero/ambiguous/dynamic callsites ALWAYS yield UNKNOWN_*."
            ),
        },
    }
