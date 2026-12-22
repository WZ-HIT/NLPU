"""Verification Obligation Coverage Matrix & 2D `Impact v Extension` decision protocol (`public_v53/obligations.py`).

Enforces identical search-iteration bounds (`MAX_SEARCH_ITERATIONS = 3`), 2D candidate
decision rules, 5-way uncovered-clause search prompts, and 6 terminal clause states across
ALL FOUR experimental arms (`F0`, `F0+`, `F1`, `F1+`) so machine verification is the sole
experimental difference between `(F0, F0+)` and `(F1, F1+)`.
"""
from __future__ import annotations

from typing import Any

OBLIGATION_SCHEMA_VERSION = "v53-obligation-matrix-v1"
MAX_SEARCH_ITERATIONS = 3

ALLOWED_IMPACT_STATES: frozenset[str] = frozenset({
    "CONFLICT",
    "IN_SCOPE_WEAK_ASSERTION",
    "EXISTING_INPUTS_PRESERVED",
    "OUT_OF_SCOPE",
    "UNKNOWN",
})

ALLOWED_EXTENSION_STATES: frozenset[str] = frozenset({
    "CLEAR_OWNER",
    "CLEAR_NON_OWNER",
    "UNKNOWN",
})

ALLOWED_CLAUSE_TERMINAL_STATES: frozenset[str] = frozenset({
    "DIRECT_EDIT",
    "IN_PLACE_EXTENSION",
    "SHARED_EDIT_ONLY",
    "NEW_TEST_LIKELY",
    "OUT_OF_SCOPE",
    "UNRESOLVED",
})

UNCOVERED_SEARCH_CHECKLIST: tuple[str, ...] = (
    "1. Missing sibling/integration/CLI test suite file?",
    "2. Indirect target call encapsulated inside a shared test helper?",
    "3. Inherited `def test_*` defined on a cross-file `Base*` parent test class?",
    "4. Existing `@parametrize` table or canonical test method owning in-place extension (`Impact=PRESERVED` & `Extension=CLEAR_OWNER`)?",
    "5. Net-new capability with no existing host test (`NEW_TEST_LIKELY`)?",
)


def compute_joint_update_decision(
    *,
    impact_state: str,
    extension_state: str,
    other_clauses_excluded: bool = False,
) -> str:
    """Evaluate 2D `UpdateCandidate(t) = Impact(t, C) v Extension(t, C)` (Problem 4 Fix).

    Guarantees that `EXISTING_INPUTS_PRESERVED` NEVER triggers exclusion when `extension_state`
    is `CLEAR_OWNER` or `UNKNOWN`.
    """
    imp = str(impact_state or "UNKNOWN").strip().upper()
    ext = str(extension_state or "UNKNOWN").strip().upper()

    if imp == "CONFLICT":
        return "HIGH_PRIORITY_LOCALIZE_AND_PROTECT"
    if imp == "IN_SCOPE_WEAK_ASSERTION":
        if ext == "CLEAR_NON_OWNER" and other_clauses_excluded:
            return "CHECK_CANONICAL_SIBLING_BEFORE_SELECTING"
        return "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE"
    if imp in {"EXISTING_INPUTS_PRESERVED", "OUT_OF_SCOPE"}:
        if ext == "CLEAR_OWNER":
            return "RETAIN_AND_CHECK_IN_PLACE_EXTENSION"
        if ext == "CLEAR_NON_OWNER" and other_clauses_excluded:
            return "SUPPORT_EXCLUSION"
        return "DO_NOT_AUTO_REMOVE_KEEP_CONSERVATIVE"
    # imp == UNKNOWN
    if ext == "CLEAR_OWNER":
        return "RETAIN_AND_CHECK_IN_PLACE_EXTENSION"
    return "KEEP_INDEPENDENT_EVIDENCE_JUDGMENT"


def init_obligation_matrix(
    *,
    validated_contract: dict[str, Any],
    initial_p0: list[str] | None = None,
) -> dict[str, Any]:
    """Initialize `/scratch/obligation_matrix.json` from validated contract clauses."""
    clauses = list(validated_contract.get("normalized_clauses") or validated_contract.get("clauses") or [])
    clause_entries: dict[str, dict[str, Any]] = {}
    for c in clauses:
        cid = str(c["clause_id"])
        src = str(c.get("source_kind") or "UNKNOWN_AMBIGUOUS")
        init_status = "UNRESOLVED" if src == "UNKNOWN_AMBIGUOUS" else "UNCOVERED"
        clause_entries[cid] = {
            "clause_id": cid,
            "source_kind": src,
            "formalizability_tier": str(c.get("formalizability_tier") or "UNMODELED"),
            "summary": str(c.get("summary") or ""),
            "status": init_status,
            "supporting_tests": [],
            "notes": "",
        }

    p0_list = sorted(set(initial_p0 or []))
    return {
        "schema": OBLIGATION_SCHEMA_VERSION,
        "max_iterations": MAX_SEARCH_ITERATIONS,
        "iteration": 0,
        "initial_p0": p0_list,
        "discovered_candidates": list(p0_list),
        "clauses": clause_entries,
        "cells": {},
        "history": [],
    }


def update_obligation_matrix(
    matrix: dict[str, Any],
    *,
    new_candidates: list[str] | None = None,
    cell_updates: list[dict[str, Any]] | None = None,
    clause_status_updates: dict[str, dict[str, Any]] | None = None,
    advance_iteration: bool = False,
) -> dict[str, Any]:
    """Apply symmetric candidate, cell `(C_k, t_j)`, and clause-status updates enforcing max 3 iterations."""
    errors: list[str] = []
    cur_iter = int(matrix.get("iteration") or 0)
    if advance_iteration:
        if cur_iter >= MAX_SEARCH_ITERATIONS:
            errors.append(
                f"Maximum search-modeling iterations ({MAX_SEARCH_ITERATIONS}) already reached; finalize decision."
            )
        else:
            cur_iter += 1
            matrix["iteration"] = cur_iter

    prev_cands = set(matrix.get("discovered_candidates") or [])
    newly_added_cands: list[str] = []
    for cid in new_candidates or []:
        s = str(cid).strip()
        if s and s not in prev_cands:
            prev_cands.add(s)
            newly_added_cands.append(s)
    matrix["discovered_candidates"] = sorted(prev_cands)

    clauses_map: dict[str, dict[str, Any]] = matrix.setdefault("clauses", {})
    cells_map: dict[str, dict[str, Any]] = matrix.setdefault("cells", {})

    # First index all cell updates so we know whether ALL other clauses are disjoint for a candidate
    for cu in cell_updates or []:
        c_id = str(cu.get("clause_id") or "").strip()
        t_id = str(cu.get("test_id") or "").strip()
        if c_id not in clauses_map or not t_id:
            errors.append(f"Invalid cell update ({c_id!r}, {t_id!r})")
            continue
        imp = str(cu.get("impact_state") or "UNKNOWN").strip().upper()
        ext = str(cu.get("extension_state") or "UNKNOWN").strip().upper()
        if imp not in ALLOWED_IMPACT_STATES:
            errors.append(f"Cell ({c_id}, {t_id}): invalid impact_state {imp!r}")
            imp = "UNKNOWN"
        if ext not in ALLOWED_EXTENSION_STATES:
            errors.append(f"Cell ({c_id}, {t_id}): invalid extension_state {ext!r}")
            ext = "UNKNOWN"

        t_bucket = cells_map.setdefault(t_id, {})
        t_bucket[c_id] = {
            "clause_id": c_id,
            "test_id": t_id,
            "impact_state": imp,
            "extension_state": ext,
            "evidence_source": str(cu.get("evidence_source") or "agent_model_alignment"),
            "witness_or_ref": cu.get("witness_or_ref"),
        }

    # Recompute 2D `joint_decision` per candidate across all clauses
    candidate_joint_summary: dict[str, dict[str, Any]] = {}
    for t_id, c_dict in sorted(cells_map.items()):
        all_preserved_or_disjoint = (
            len(c_dict) == len(clauses_map)
            and all(
                v["impact_state"] in {"EXISTING_INPUTS_PRESERVED", "OUT_OF_SCOPE"}
                and v["extension_state"] == "CLEAR_NON_OWNER"
                for v in c_dict.values()
            )
        )
        per_clause_decisions: dict[str, str] = {}
        for c_id, cell in c_dict.items():
            jd = compute_joint_update_decision(
                impact_state=cell["impact_state"],
                extension_state=cell["extension_state"],
                other_clauses_excluded=all_preserved_or_disjoint,
            )
            cell["joint_decision"] = jd
            per_clause_decisions[c_id] = jd

        if "HIGH_PRIORITY_LOCALIZE_AND_PROTECT" in per_clause_decisions.values():
            overall = "HIGH_PRIORITY_LOCALIZE_AND_PROTECT"
        elif "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE" in per_clause_decisions.values():
            overall = "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE"
        elif "RETAIN_AND_CHECK_IN_PLACE_EXTENSION" in per_clause_decisions.values():
            overall = "RETAIN_AND_CHECK_IN_PLACE_EXTENSION"
        elif all_preserved_or_disjoint and len(clauses_map) > 0:
            overall = "SUPPORT_EXCLUSION"
        else:
            overall = "DO_NOT_AUTO_REMOVE_KEEP_CONSERVATIVE"
        candidate_joint_summary[t_id] = {
            "overall_recommendation": overall,
            "per_clause": per_clause_decisions,
        }
    matrix["candidate_joint_summary"] = candidate_joint_summary

    for c_id, st_info in (clause_status_updates or {}).items():
        if c_id not in clauses_map:
            errors.append(f"Unknown clause_id {c_id!r} in clause_status_updates")
            continue
        new_st = str((st_info or {}).get("status") or "").strip().upper()
        if new_st not in ALLOWED_CLAUSE_TERMINAL_STATES:
            errors.append(
                f"Clause {c_id}: invalid terminal status {new_st!r} "
                f"(expected one of {sorted(ALLOWED_CLAUSE_TERMINAL_STATES)})"
            )
            continue
        clauses_map[c_id]["status"] = new_st
        if "supporting_tests" in st_info and isinstance(st_info["supporting_tests"], list):
            clauses_map[c_id]["supporting_tests"] = [str(x) for x in st_info["supporting_tests"]]
        if "notes" in st_info:
            clauses_map[c_id]["notes"] = str(st_info["notes"] or "")[:300]

    matrix.setdefault("history", []).append({
        "iteration": matrix["iteration"],
        "newly_discovered_count": len(newly_added_cands),
        "newly_discovered_ids": newly_added_cands,
    })

    summary = summarize_obligation_matrix(matrix)
    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "summary": summary,
        "matrix": matrix,
    }


def summarize_obligation_matrix(matrix: dict[str, Any]) -> dict[str, Any]:
    clauses_map: dict[str, dict[str, Any]] = matrix.get("clauses") or {}
    uncovered = [
        c_id
        for c_id, info in sorted(clauses_map.items())
        if info.get("status") in {"UNCOVERED", "OUT_OF_SCOPE"}
    ]
    cur_iter = int(matrix.get("iteration") or 0)
    remaining_iters = max(0, MAX_SEARCH_ITERATIONS - cur_iter)
    ready_to_finalize = (len(uncovered) == 0) or (remaining_iters == 0)
    return {
        "iteration": cur_iter,
        "remaining_iterations": remaining_iters,
        "total_clauses": len(clauses_map),
        "discovered_candidate_count": len(matrix.get("discovered_candidates") or []),
        "clause_statuses": {cid: info.get("status") for cid, info in sorted(clauses_map.items())},
        "uncovered_or_out_of_scope_clauses": uncovered,
        "ready_to_finalize": ready_to_finalize,
        "next_search_checklist": list(UNCOVERED_SEARCH_CHECKLIST) if (uncovered and remaining_iters > 0) else [],
    }
