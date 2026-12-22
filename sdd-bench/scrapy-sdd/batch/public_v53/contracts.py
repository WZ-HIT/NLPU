"""Atomic requirement decomposition and restricted local formal contract DSL (`v53-local-contract-v1`).

Supports:
1. Four-source provenance attribution (`NL_EXPLICIT`, `REPO_IMPLICIT`, `COMMON_SENSE`, `UNKNOWN_AMBIGUOUS`)
   aligned with AgentVerifier Slide 3.
2. Explicit P0 / P1 / P2 formalizability tiering (Section 3.1):
   - `P0`: strings (`eq/ne/contains/not_contains/startswith/endswith/in_set`), default vs explicit
     parameter bindings, finite enums & static parametrize tables, constant return / exact count /
     simple exception types (`raises` / `no_exception`).
   - `P1`: intra-test call-origin dataflow & 1-hop helpers, warning escalation (`warns` / `no_warning` /
     `filterwarnings=error`) and marker gates (`xfail_flip`).
   - `P2_UNMODELED` / `UNMODELED`: complex mock interception chains, dynamic callbacks, or arbitrary
     business logic -> cleanly tagged so downstream solvers emit `UNKNOWN` rather than fabricated proofs.
3. Quality & provenance diagnostics (Problem 6): tracks `formalizability_rate` and
   `unsupported_assumption_rate` without executing arbitrary code.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

CONTRACT_SCHEMA_VERSION = "v53-local-contract-v1"

ALLOWED_SOURCE_KINDS: frozenset[str] = frozenset({
    "NL_EXPLICIT",
    "REPO_IMPLICIT",
    "COMMON_SENSE",
    "UNKNOWN_AMBIGUOUS",
})

ALLOWED_FORMALIZABILITY_TIERS: frozenset[str] = frozenset({
    "P0",
    "P1",
    "P2_UNMODELED",
    "UNMODELED",
})

ALLOWED_DEFAULT_STATES: frozenset[str] = frozenset({
    "CHANGED",
    "PRESERVED",
    "NEW_OPTIONAL",
    "NOT_APPLICABLE",
    "UNKNOWN",
})

ALLOWED_PARAM_BIND_MODES: frozenset[str] = frozenset({
    "any",
    "omitted",
    "explicit_any",
    "explicit_eq",
    "explicit_ne",
    "explicit_in",
})

P0_PRED_KINDS: frozenset[str] = frozenset({
    "str_eq",
    "str_ne",
    "str_contains",
    "str_not_contains",
    "str_startswith",
    "str_not_startswith",
    "str_endswith",
    "str_not_endswith",
    "str_in_set",
    "int_cmp",
    "int_in_set",
    "bool_eq",
    "none_check",
    "enum_in",
    "len_cmp",
    "count_cmp",
    "raises",
    "no_exception",
})

P1_PRED_KINDS: frozenset[str] = frozenset({
    "warns",
    "no_warning",
    "xfail_flip",
})

COMPOSITE_PRED_KINDS: frozenset[str] = frozenset({
    "all_of",
    "any_of",
    "not_pred",
})

UNMODELED_PRED_KINDS: frozenset[str] = frozenset({
    "p2_mock_protocol",
    "p2_callback_async",
    "unmodeled",
})

ALLOWED_CMP_OPS: frozenset[str] = frozenset({"==", "!=", "<", "<=", ">", ">="})


def _validate_predicate_node(node: Any, path_label: str, errors: list[str]) -> str:
    """Validate a declarative behavior predicate AST and return its inferred tier (`P0`, `P1`, `P2_UNMODELED`, `UNMODELED`)."""
    if not isinstance(node, dict):
        errors.append(f"{path_label}: predicate must be a JSON object")
        return "UNMODELED"

    kind = str(node.get("kind") or "").strip()
    if not kind:
        errors.append(f"{path_label}: missing predicate 'kind'")
        return "UNMODELED"

    if kind in UNMODELED_PRED_KINDS:
        return "P2_UNMODELED" if kind.startswith("p2_") else "UNMODELED"

    if kind in COMPOSITE_PRED_KINDS:
        if kind == "not_pred":
            sub = node.get("sub")
            return _validate_predicate_node(sub, f"{path_label}.sub", errors)
        subs = node.get(" predicates") if " predicates" in node else node.get("predicates")
        if not isinstance(subs, list) or not subs:
            errors.append(f"{path_label}: '{kind}' requires non-empty 'predicates' list")
            return "UNMODELED"
        tiers = [_validate_predicate_node(s, f"{path_label}[{i}]", errors) for i, s in enumerate(subs)]
        if "UNMODELED" in tiers:
            return "UNMODELED"
        if "P2_UNMODELED" in tiers:
            return "P2_UNMODELED"
        if "P1" in tiers:
            return "P1"
        return "P0"

    if kind in {
        "str_eq", "str_ne", "str_contains", "str_not_contains",
        "str_startswith", "str_not_startswith", "str_endswith", "str_not_endswith",
    }:
        if not isinstance(node.get("value"), str):
            errors.append(f"{path_label}: '{kind}' requires string 'value'")
        return "P0"

    if kind == "str_in_set":
        vals = node.get("values")
        if not isinstance(vals, list) or not vals or not all(isinstance(x, str) for x in vals):
            errors.append(f"{path_label}: 'str_in_set' requires non-empty string list 'values'")
        return "P0"

    if kind in {"int_cmp", "len_cmp"}:
        op = str(node.get("op") or "==")
        val = node.get("value")
        if op not in ALLOWED_CMP_OPS:
            errors.append(f"{path_label}: '{kind}' invalid op {op!r}")
        if not (isinstance(val, int) and not isinstance(val, bool)):
            errors.append(f"{path_label}: '{kind}' requires integer 'value'")
        return "P0"

    if kind == "count_cmp":
        op = str(node.get("op") or "==")
        val = node.get("value")
        if op not in ALLOWED_CMP_OPS:
            errors.append(f"{path_label}: 'count_cmp' invalid op {op!r}")
        if not (isinstance(val, int) and not isinstance(val, bool)):
            errors.append(f"{path_label}: 'count_cmp' requires integer 'value'")
        if "substring" in node and node["substring"] is not None and not isinstance(node["substring"], str):
            errors.append(f"{path_label}: 'count_cmp' optional 'substring' must be string")
        return "P0"

    if kind == "int_in_set":
        vals = node.get("values")
        if not isinstance(vals, list) or not vals or not all(isinstance(x, int) and not isinstance(x, bool) for x in vals):
            errors.append(f"{path_label}: 'int_in_set' requires non-empty int list 'values'")
        return "P0"

    if kind == "bool_eq":
        if not isinstance(node.get("value"), bool):
            errors.append(f"{path_label}: 'bool_eq' requires boolean 'value'")
        return "P0"

    if kind == "none_check":
        if not isinstance(node.get("is_none"), bool):
            errors.append(f"{path_label}: 'none_check' requires boolean 'is_none'")
        return "P0"

    if kind == "enum_in":
        vals = node.get("values")
        if not isinstance(vals, list) or not vals or not all(isinstance(x, (str, int, bool)) or x is None for x in vals):
            errors.append(f"{path_label}: 'enum_in' requires non-empty scalar list 'values'")
        return "P0"

    if kind == "raises":
        exc_t = node.get("exc_type")
        if not isinstance(exc_t, str) or not exc_t.strip():
            errors.append(f"{path_label}: 'raises' requires non-empty 'exc_type'")
        if node.get("msg_pred") is not None:
            _validate_predicate_node(node["msg_pred"], f"{path_label}.msg_pred", errors)
        return "P0"

    if kind == "no_exception":
        return "P0"

    if kind == "warns":
        w_t = node.get("warn_type")
        if not isinstance(w_t, str) or not w_t.strip():
            errors.append(f"{path_label}: 'warns' requires non-empty 'warn_type'")
        if node.get("msg_pred") is not None:
            _validate_predicate_node(node["msg_pred"], f"{path_label}.msg_pred", errors)
        return "P1"

    if kind in {"no_warning", "xfail_flip"}:
        return "P1"

    errors.append(f"{path_label}: unsupported predicate kind {kind!r}")
    return "UNMODELED"


def _verify_workspace_span(repo_root: Path, file_path: str, start_line: int | None, end_line: int | None) -> tuple[bool, str | None]:
    if not file_path or file_path.startswith("/") or ".." in Path(file_path).parts:
        return False, f"invalid relative file_path {file_path!r}"
    fp = repo_root / file_path
    try:
        if not fp.is_file() or not fp.resolve().is_relative_to(repo_root.resolve()):
            return False, f"file does not exist in /workspace: {file_path!r}"
        total_lines = len(fp.read_text(encoding="utf-8", errors="replace").splitlines())
    except OSError as exc:
        return False, f"unreadable file {file_path!r}: {exc}"
    if start_line is not None:
        if start_line < 1 or start_line > max(1, total_lines):
            return False, f"start_line {start_line} out of bounds [1, {total_lines}] in {file_path}"
    if end_line is not None:
        sl = start_line or 1
        if end_line < sl or end_line > max(1, total_lines):
            return False, f"end_line {end_line} out of bounds [{sl}, {total_lines}] in {file_path}"
    return True, None


def validate_contract_document(
    doc: Any,
    *,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Deterministically validate a `v53-local-contract-v1` document and compute quality diagnostics."""
    errors: list[str] = []
    warnings: list[str] = []
    if not isinstance(doc, dict):
        return {
            "ok": False,
            "schema": CONTRACT_SCHEMA_VERSION,
            "errors": ["Contract document must be a JSON object"],
            "warnings": [],
            "normalized_clauses": [],
            "quality_metrics": {},
        }

    clauses = doc.get("clauses")
    if not isinstance(clauses, list) or not clauses:
        errors.append("Contract must contain a non-empty 'clauses' list")
        clauses = []

    seen_cids: set[str] = set()
    normalized_clauses: list[dict[str, Any]] = []
    formalized_p0_p1_count = 0
    unsupported_assumption_count = 0

    for idx, raw_c in enumerate(clauses):
        clabel = f"clauses[{idx}]"
        if not isinstance(raw_c, dict):
            errors.append(f"{clabel}: clause must be an object")
            continue

        cid = str(raw_c.get("clause_id") or f"C{idx + 1}").strip()
        if cid in seen_cids:
            errors.append(f"{clabel}: duplicate clause_id {cid!r}")
        seen_cids.add(cid)

        src_kind = str(raw_c.get("source_kind") or "").strip().upper()
        if src_kind not in ALLOWED_SOURCE_KINDS:
            errors.append(f"{clabel}({cid}): invalid source_kind {src_kind!r} (expected one of {sorted(ALLOWED_SOURCE_KINDS)})")

        summary = str(raw_c.get("summary") or "").strip()
        if not summary:
            errors.append(f"{clabel}({cid}): missing non-empty 'summary'")

        # Provenance & unsupported assumption check
        prov = raw_c.get("provenance")
        has_valid_prov = False
        if isinstance(prov, dict):
            task_quote = str(prov.get("task_quote") or "").strip()
            ws_file = str(prov.get("workspace_file") or "").strip()
            sl = prov.get("start_line")
            el = prov.get("end_line")
            if task_quote:
                has_valid_prov = True
            if ws_file:
                if repo_root is not None:
                    ok_sp, sp_err = _verify_workspace_span(
                        repo_root,
                        ws_file,
                        int(sl) if isinstance(sl, int) else None,
                        int(el) if isinstance(el, int) else None,
                    )
                    if not ok_sp:
                        errors.append(f"{clabel}({cid}).provenance: {sp_err}")
                    else:
                        has_valid_prov = True
                else:
                    has_valid_prov = True
        else:
            errors.append(f"{clabel}({cid}): 'provenance' must be an object with 'task_quote' and/or 'workspace_file'")

        assumptions = raw_c.get("assumptions") or []
        if not isinstance(assumptions, list) or not all(isinstance(a, str) for a in assumptions):
            errors.append(f"{clabel}({cid}): 'assumptions' must be a list of strings")
            assumptions = []

        unverified_guess = bool(raw_c.get("contains_unverified_assumption", False))
        is_unsupported_assumption = (src_kind != "UNKNOWN_AMBIGUOUS" and (not has_valid_prov or unverified_guess))
        if is_unsupported_assumption:
            unsupported_assumption_count += 1
            warnings.append(
                f"{clabel}({cid}): non-UNKNOWN_AMBIGUOUS clause relies on unverified assumption or lacks provenance; "
                "downgrade source_kind to 'UNKNOWN_AMBIGUOUS' if requirement allows multiple valid implementations."
            )

        # Target anchor
        anchor = raw_c.get("target_anchor") or {}
        if not isinstance(anchor, dict):
            errors.append(f"{clabel}({cid}): 'target_anchor' must be an object")
            anchor = {}
        target_sym = str(anchor.get("symbol") or "").strip()
        target_file = str(anchor.get("file_path") or "").strip()
        if not target_sym and src_kind != "UNKNOWN_AMBIGUOUS":
            warnings.append(f"{clabel}({cid}): target_anchor.symbol is empty")
        if target_file and repo_root is not None:
            ok_af, af_err = _verify_workspace_span(
                repo_root,
                target_file,
                int(anchor["start_line"]) if isinstance(anchor.get("start_line"), int) else None,
                int(anchor["end_line"]) if isinstance(anchor.get("end_line"), int) else None,
            )
            if not ok_af:
                errors.append(f"{clabel}({cid}).target_anchor: {af_err}")

        # Scope predicate
        scope = raw_c.get("scope_predicate") or {}
        if not isinstance(scope, dict):
            errors.append(f"{clabel}({cid}): 'scope_predicate' must be an object")
            scope = {}
        def_state = str(scope.get("default_change_state") or "UNKNOWN").strip().upper()
        if def_state not in ALLOWED_DEFAULT_STATES:
            errors.append(f"{clabel}({cid}).scope_predicate: invalid default_change_state {def_state!r}")
        p_binds = scope.get("param_bindings") or []
        if not isinstance(p_binds, list):
            errors.append(f"{clabel}({cid}).scope_predicate: 'param_bindings' must be a list")
            p_binds = []
        for bi, pb in enumerate(p_binds):
            if not isinstance(pb, dict) or not str(pb.get("param") or "").strip():
                errors.append(f"{clabel}({cid}).scope_predicate.param_bindings[{bi}]: missing 'param'")
                continue
            bmode = str(pb.get("mode") or "any").strip()
            if bmode not in ALLOWED_PARAM_BIND_MODES:
                errors.append(f"{clabel}({cid}).scope_predicate.param_bindings[{bi}]: invalid mode {bmode!r}")

        # Behavior predicates & tier inference
        old_b = raw_c.get("old_behavior") or {"kind": "unmodeled"}
        new_b = raw_c.get("new_behavior") or {"kind": "unmodeled"}
        bad_bs = raw_c.get("bad_behaviors") or []
        if not isinstance(bad_bs, list):
            errors.append(f"{clabel}({cid}): 'bad_behaviors' must be a list of predicates")
            bad_bs = []

        t_old = _validate_predicate_node(old_b, f"{clabel}({cid}).old_behavior", errors)
        t_new = _validate_predicate_node(new_b, f"{clabel}({cid}).new_behavior", errors)
        t_bads = [_validate_predicate_node(bb, f"{clabel}({cid}).bad_behaviors[{i}]", errors) for i, bb in enumerate(bad_bs)]

        all_tiers = [t_new, *t_bads]
        if src_kind == "UNKNOWN_AMBIGUOUS" or t_new == "UNMODELED":
            inferred_tier = "UNMODELED"
        elif "P2_UNMODELED" in all_tiers or t_old == "P2_UNMODELED":
            inferred_tier = "P2_UNMODELED"
        elif "P1" in all_tiers or t_old == "P1" or bool(scope.get("requires_filterwarnings_error")) or bool(scope.get("xfail_flip")):
            inferred_tier = "P1"
        else:
            inferred_tier = "P0"

        declared_tier = str(raw_c.get("formalizability_tier") or inferred_tier).strip().upper()
        if declared_tier not in ALLOWED_FORMALIZABILITY_TIERS:
            errors.append(f"{clabel}({cid}): invalid formalizability_tier {declared_tier!r}")
            declared_tier = inferred_tier
        # Never allow declaring P0/P1 when predicates are actually unmodeled
        effective_tier = inferred_tier if inferred_tier in {"UNMODELED", "P2_UNMODELED"} else declared_tier
        if effective_tier in {"P0", "P1"}:
            formalized_p0_p1_count += 1

        normalized_clauses.append({
            "clause_id": cid,
            "source_kind": src_kind,
            "summary": summary,
            "formalizability_tier": effective_tier,
            "target_anchor": {
                "symbol": target_sym,
                "file_path": target_file,
                "start_line": anchor.get("start_line"),
                "end_line": anchor.get("end_line"),
            },
            "provenance": prov,
            "assumptions": list(assumptions),
            "has_unsupported_assumption": is_unsupported_assumption,
            "valid_minimal_impl_preserves_unspecified": bool(
                raw_c.get("valid_minimal_impl_preserves_unspecified", True)
            ),
            "scope_predicate": {
                "default_change_state": def_state,
                "param_bindings": p_binds,
                "requires_filterwarnings_error": bool(scope.get("requires_filterwarnings_error", False)),
                "xfail_flip": bool(scope.get("xfail_flip", False)),
            },
            "old_behavior": old_b,
            "new_behavior": new_b,
            "bad_behaviors": bad_bs,
        })

    n_total = len(normalized_clauses)
    quality = {
        "clause_total_count": n_total,
        "clause_formalized_p0_p1_count": formalized_p0_p1_count,
        "formalizability_rate": round(formalized_p0_p1_count / n_total, 4) if n_total else 0.0,
        "unsupported_assumption_count": unsupported_assumption_count,
        "unsupported_assumption_rate": round(unsupported_assumption_count / n_total, 4) if n_total else 0.0,
        "source_kind_counts": {
            sk: sum(1 for c in normalized_clauses if c["source_kind"] == sk)
            for sk in sorted(ALLOWED_SOURCE_KINDS)
        },
        "tier_counts": {
            tr: sum(1 for c in normalized_clauses if c["formalizability_tier"] == tr)
            for tr in sorted(ALLOWED_FORMALIZABILITY_TIERS)
        },
    }

    return {
        "ok": len(errors) == 0,
        "schema": CONTRACT_SCHEMA_VERSION,
        "errors": errors,
        "warnings": warnings,
        "normalized_clauses": normalized_clauses,
        "quality_metrics": quality,
    }
