"""Locations-and-relations paired evidence renderer (`locations-relations-v1`, P5a).

Architectural invariants:
1. Single shared `locations` table for both `L` and `S` (no source snippets, no expressions,
   no scores, no categories, no extra methods).
2. `S` adds ONLY a strictly whitelisted, typed `relations` array referencing displayed
   candidates by 1-based index (`candidate`) and verified base-repo `refs`.
3. Every `location` and every `ref` is validated against `repo_root` (relative path,
   no `..` or symlink escape, SHA-256 match, `1 <= start_line <= end_line <= file_lines`).
4. Both `L` and `S` use identical section heading and caution text; stripping `"relations"`
   from `S`'s JSON object produces byte-identical canonical JSON to `L`.
5. Budget cap (`DEFAULT_MAX_BYTES = 8192` UTF-8 bytes) covers heading, caution, framing,
   and JSON payload. `locations` is frozen before `relations` are packed round-robin by
   whole-fact inclusion/omission (`drop_reason = "byte_budget"`).
6. Trigger evaluation is computed both pre-display (`pre_display_trigger`) and restricted
   to the finally visible candidate IDs (`trigger_decision`), eliminating hidden triggers.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from .analyzers import (
    CandidateEvidenceGroup,
    StaticFact,
    TaskEvidenceBundle,
    _find_ast_test_node,
    ensure_bundle_covers_candidates,
)
from .renderer import evaluate_v51_trigger
from .source_index import RepoSourceIndex

EVIDENCE_MODE_LOCATIONS_RELATIONS = "locations-relations-v1"
DEFAULT_MAX_GROUPS = 4
DEFAULT_MAX_BYTES = 8_192

UNIFIED_SECTION_HEADING = "## Additional Static Evidence"
UNIFIED_CAUTION_TEXT = (
    "Treat the items below as unverified leads extracted purely from the pre-task base repository. "
    "Inspect the repository files directly before deciding whether to add or remove any test."
)

LOCATION_KEYS = frozenset({"path", "qualified_name", "start_line", "end_line"})
REF_KEYS = frozenset({"path", "start_line", "end_line"})
ALLOWED_RESOLUTIONS = frozenset({"resolved", "ambiguous", "external", "unresolved"})
ALLOWED_VALUE_TYPES = frozenset({
    "str", "bytes", "int", "float", "bool", "none", "list", "tuple", "set", "dict",
    "expr", "unpacked", "branch_dependent",
})
ALLOWED_BINDING_MODES = frozenset({"positional", "keyword", "star_kwargs"})
ALLOWED_PREDICATES = frozenset({
    "SINGLE_LINE_NO_TRAILING_NEWLINE",
    "DUPLICATE_OR_MANGLED_KEYS",
    "NUMERIC_TYPE_OR_SCALAR_VALIDATION",
    "EMPTY_OR_ZERO_LENGTH",
    "REGEX_WHITESPACE_OR_URL_ESCAPE",
    "QUOTED_OR_MULTILINE_NEWLINE",
    "single_line",
    "trailing_newline",
})
ALLOWED_OBSERVED_DIMENSIONS = frozenset({
    "ORDER_OR_INDEX_SENSITIVE",
    "TYPE_DTYPE_OR_PRECISION",
    "TIMING_OR_PERFORMANCE_ONLY",
    "VISUAL_BASELINE_COMPARISON",
    "VALUE_OR_CONTENT_ASSERTION",
    "EXCEPTION_OR_WARNING_SCOPE",
    "CALLBACK_OUTPUT_ASSERTION",
    "CALLBACK_NO_ASSERTION_STUB",
})
ALLOWED_ASSERT_KINDS = frozenset({"assert", "raises_or_warns", "helper_assert", "assert_call", "callback"})
ALLOWED_GUARD_KINDS = frozenset({
    "skip", "xfail", "backend", "visual_comparison",
    "fixture_skip", "fixture_xfail", "fixture_guard",
    "mark_alias_guard", "importorskip", "inline_skip",
})
ALLOWED_GUARD_DIRECTIONS = frozenset({"unconditional_skip", "skip_if", "skip_unless", "xfail", "env_constraint"})
ALLOWED_GUARD_DIMENSIONS = frozenset({
    "db_feature", "visual_comparison", "backend", "decorator_guard",
    "fixture_env_guard", "mark_alias", "optional_dependency", "inline_guard",
})
ALLOWED_CONTRAST_KINDS = frozenset({
    "mock_vs_unmocked", "boundary_vs_non_boundary", "assertion_dimension_diff",
})
ALLOWED_PREP_KINDS = frozenset({"fixture_definition", "class_setup", "mock_target"})
ALLOWED_PREP_SCOPES = frozenset({
    "function", "class", "module", "package", "session", "method_call",
})
_PREP_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.:/-]{0,127}$")

ALLOWED_RELATION_KEYS_BY_CATEGORY: dict[str, frozenset[str]] = {
    "01_CALL_ARGS": frozenset({
        "candidate", "category", "callee", "forwarding", "bindings",
        "omitted_defaults", "has_star_kwargs", "has_float_for_integral",
        "mock_intercepted", "resolution", "refs",
    }),
    "02_RESULT_ASSERTION": frozenset({
        "candidate", "category", "observed_dimensions", "assert_kinds",
        "exception_types", "traces_to_call", "resolution", "refs",
    }),
    "03_BOUNDARY_INPUT": frozenset({
        "candidate", "category", "predicate", "match", "flows_to_call",
        "resolution", "refs",
    }),
    "04_BYPASS_ENV_GUARD": frozenset({
        "candidate", "category", "guard_kind", "guard_dimension",
        "guard_direction", "resolution", "refs",
    }),
    "05_PREP_FIXTURE_SCOPE": frozenset({
        "candidate", "category", "prep_kind", "symbol", "scope", "resolution", "refs",
    }),
    "MOCK_INTERCEPTION": frozenset({
        "candidate", "category", "intercepted", "resolution", "refs",
    }),
    "CONTRASTIVE_PAIR": frozenset({
        "candidate", "category", "other_candidate", "contrast_kind",
        "resolution", "refs",
    }),
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_DOTTED_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}(\.[A-Za-z_][A-Za-z0-9_]{0,127}){0,7}$")
_PARAM_SUFFIX_RE = re.compile(r"\[.*\]$")


def is_valid_qualified_name(qual: Any) -> bool:
    """Validate a Python dotted qualified name (segment-by-segment `isidentifier()`, no 64-char cap)."""
    if not isinstance(qual, str) or not qual or len(qual) > 512:
        return False
    parts = qual.split(".")
    if not (1 <= len(parts) <= 8):
        return False
    return all(bool(p) and p.isidentifier() and p.isascii() for p in parts)


def _is_strict_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def canonical_json_bytes(obj: Any) -> bytes:
    """Deterministic UTF-8 compact JSON encoding (sorted keys, preserved list order, no NaN/Inf)."""
    return json.dumps(
        obj,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def canonical_json_str(obj: Any) -> str:
    return canonical_json_bytes(obj).decode("utf-8")


def sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def _validate_rel_path_and_bounds(
    repo_root: Path,
    rel_path: str,
    start_line: int,
    end_line: int,
    *,
    expected_sha256: str | None = None,
    file_cache: dict[str, tuple[str, int]] | None = None,
) -> tuple[bool, str | None, str | None]:
    """Verify `rel_path` stays inside `repo_root` (no symlink/.. escape), hash matches, and line bounds hold.

    Returns `(ok, file_sha256, error_reason)`.
    """
    if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path:
        return False, None, "invalid_rel_path"
    p_rel = Path(rel_path)
    if p_rel.is_absolute() or ".." in p_rel.parts or rel_path.startswith("/"):
        return False, None, "path_escape_attempt"
    if not _is_strict_int(start_line) or not _is_strict_int(end_line) or start_line < 1 or end_line < start_line:
        return False, None, "invalid_line_bounds"

    root_resolved = repo_root.resolve()
    full_path = repo_root / p_rel
    try:
        # Check symlink / traversal containment
        resolved = full_path.resolve(strict=True)
        if not resolved.is_relative_to(root_resolved):
            return False, None, "symlink_escape"
        if not resolved.is_file():
            return False, None, "not_a_file"
    except OSError:
        return False, None, "missing_file"

    if file_cache is not None and rel_path in file_cache:
        actual_sha, n_lines = file_cache[rel_path]
    else:
        raw = resolved.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        n_lines = len(raw.decode("utf-8", errors="replace").splitlines())
        if file_cache is not None:
            file_cache[rel_path] = (actual_sha, n_lines)

    if expected_sha256 is not None and actual_sha != expected_sha256:
        return False, actual_sha, "file_sha256_mismatch"
    if n_lines == 0 or end_line > n_lines:
        return False, actual_sha, "line_out_of_bounds"
    return True, actual_sha, None


def _verify_ast_definition_lines(
    repo_root: Path,
    rel_path: str,
    qual_name: str,
    start_line: int,
    end_line: int,
    ast_cache: dict[str, ast.Module | None],
) -> tuple[bool, str | None]:
    """Confirm `(path, qualified_name, start_line, end_line)` matches the AST definition in `repo_root`."""
    if rel_path not in ast_cache:
        try:
            src = (repo_root / rel_path).read_bytes().decode("utf-8", errors="replace")
            ast_cache[rel_path] = ast.parse(src)
        except Exception:
            ast_cache[rel_path] = None
    tree = ast_cache[rel_path]
    if tree is None:
        return False, "ast_parse_failed"
    fn_node, _cls_node = _find_ast_test_node(tree, qual_name)
    if fn_node is None:
        return False, "ast_definition_not_found"
    exp_start = min((getattr(d, "lineno", fn_node.lineno) for d in fn_node.decorator_list), default=fn_node.lineno)
    exp_end = getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno
    if start_line != exp_start or end_line != exp_end:
        return False, f"ast_line_mismatch:expected_{exp_start}_{exp_end}_got_{start_line}_{end_line}"
    return True, None


def _normalize_physical_identity(grp: CandidateEvidenceGroup, index: RepoSourceIndex) -> tuple[str, str, int, int, str | None]:
    """Map parametrized or aliased test IDs to their physical `(path, qualified_name, start_line, end_line)`."""
    raw_q = _PARAM_SUFFIX_RE.sub("", grp.qual_name or "")
    rel = grp.rel_path
    alias_note: str | None = None
    if raw_q != grp.qual_name:
        alias_note = f"stripped_parametrize_suffix:{grp.qual_name}->{raw_q}"

    cand_id = f"{rel}::{raw_q}"
    t_meta = index.tests_by_id.get(cand_id)
    if t_meta is not None:
        return (
            t_meta["rel_path"],
            t_meta["qual_name"],
            int(t_meta["decorator_start_line"]),
            int(t_meta["end_lineno"]),
            alias_note,
        )
    return rel, raw_q, int(grp.decorator_start_line), int(grp.end_lineno), alias_note


def build_locations(
    groups: list[CandidateEvidenceGroup],
    index: RepoSourceIndex,
    *,
    max_groups: int = DEFAULT_MAX_GROUPS,
) -> dict[str, Any]:
    """Build the single shared ordered candidate `locations` table (up to `max_groups`).

    - Deduplicates by physical `(path, qualified_name)` and records `dedup_trace`.
    - Validates path containment, SHA-256, line bounds, and AST definition lines.
    - Invalid items enter `audit_errors` and are never silently swapped for another method.
    """
    locations: list[dict[str, Any]] = []
    selected_groups: list[CandidateEvidenceGroup] = []
    seen_physical: dict[tuple[str, str], int] = {}
    dedup_trace: list[dict[str, Any]] = []
    audit_errors: list[dict[str, Any]] = []
    file_cache: dict[str, tuple[str, int]] = {}
    ast_cache: dict[str, ast.Module | None] = {}
    omitted_after_cap = 0

    for deep_rank, grp in enumerate(groups, start=1):
        rel, qual, start_ln, end_ln, alias_note = _normalize_physical_identity(grp, index)
        key = (rel, qual)
        if key in seen_physical:
            dedup_trace.append({
                "raw_test_id": grp.test_id,
                "canonical_test_id": f"{rel}::{qual}",
                "duplicate_of_display_rank": seen_physical[key],
                "alias_note": alias_note,
            })
            continue

        if len(locations) >= max_groups:
            omitted_after_cap += 1
            continue

        # Validate path, hash, line bounds, and AST definition
        ok, _sha, err = _validate_rel_path_and_bounds(
            index.repo_root,
            rel,
            start_ln,
            end_ln,
            expected_sha256=index.file_hashes.get(rel),
            file_cache=file_cache,
        )
        if not ok:
            audit_errors.append({
                "test_id": grp.test_id,
                "path": rel,
                "qualified_name": qual,
                "start_line": start_ln,
                "end_line": end_ln,
                "deep_rank": deep_rank,
                "error": err,
            })
            continue

        if not is_valid_qualified_name(qual):
            audit_errors.append({
                "test_id": grp.test_id,
                "path": rel,
                "qualified_name": qual,
                "deep_rank": deep_rank,
                "error": "invalid_qualified_name",
            })
            continue

        ast_ok, ast_err = _verify_ast_definition_lines(index.repo_root, rel, qual, start_ln, end_ln, ast_cache)
        if not ast_ok:
            audit_errors.append({
                "test_id": grp.test_id,
                "path": rel,
                "qualified_name": qual,
                "start_line": start_ln,
                "end_line": end_ln,
                "deep_rank": deep_rank,
                "error": ast_err,
            })
            continue

        loc = {
            "path": rel,
            "qualified_name": qual,
            "start_line": start_ln,
            "end_line": end_ln,
        }
        seen_physical[key] = len(locations) + 1
        locations.append(loc)
        selected_groups.append(grp)
        if alias_note:
            dedup_trace.append({
                "raw_test_id": grp.test_id,
                "canonical_test_id": f"{rel}::{qual}",
                "display_rank": len(locations),
                "alias_note": alias_note,
            })

    return {
        "locations": locations,
        "selected_groups": selected_groups,
        "dedup_trace": dedup_trace,
        "audit_errors": audit_errors,
        "omitted_after_cap": omitted_after_cap,
        "file_cache": file_cache,
    }


def _collect_verified_refs(
    fact: StaticFact,
    index: RepoSourceIndex,
    file_cache: dict[str, tuple[str, int]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Verify every source span on `fact` against `repo_root` and check `required_ref_roles`."""
    rel = fact.relation or {}
    req_roles = list(rel.get("required_ref_roles") or [])
    present_roles: set[str] = set()
    refs: list[dict[str, Any]] = []
    ref_trace: list[dict[str, Any]] = []
    seen_ref_keys: set[tuple[str, int, int]] = set()

    for sp in fact.source_spans:
        r_path = sp.get("path")
        s_ln = sp.get("start_line")
        e_ln = sp.get("end_line")
        role = str(sp.get("role") or "primary")
        exp_sha = sp.get("file_sha256") or index.file_hashes.get(str(r_path or ""))
        ok, actual_sha, err = _validate_rel_path_and_bounds(
            index.repo_root,
            str(r_path or ""),
            int(s_ln) if _is_strict_int(s_ln) else -1,
            int(e_ln) if _is_strict_int(e_ln) else -1,
            expected_sha256=exp_sha,
            file_cache=file_cache,
        )
        ref_trace.append({
            "path": r_path,
            "start_line": s_ln,
            "end_line": e_ln,
            "role": role,
            "file_sha256": actual_sha,
            "ok": ok,
            "error": err,
        })
        if ok:
            present_roles.add(role)
            rk = (str(r_path), int(s_ln), int(e_ln))
            if rk not in seen_ref_keys:
                seen_ref_keys.add(rk)
                refs.append({"path": rk[0], "start_line": rk[1], "end_line": rk[2]})

    missing_roles = [r for r in req_roles if r not in present_roles]
    return refs, ref_trace, missing_roles


def project_fact(
    fact: StaticFact,
    candidate_idx: int,
    index: RepoSourceIndex,
    *,
    file_cache: dict[str, tuple[str, int]] | None = None,
) -> tuple[dict[str, Any] | None, str | None, dict[str, Any]]:
    """Project one `StaticFact` into a strictly whitelisted typed relation dict (or return a drop reason).

    Never copies raw expressions, `guard_condition`, `assert` text, literal values, or free text.
    """
    cache = file_cache if file_cache is not None else {}
    res = fact.resolution
    cat = fact.category
    rel = fact.relation or {}

    refs, ref_trace, missing_roles = _collect_verified_refs(fact, index, cache)
    diag: dict[str, Any] = {
        "test_id": fact.test_id,
        "fact_id": fact.fact_id,
        "category": cat,
        "resolution": res,
        "required_ref_roles": list(rel.get("required_ref_roles") or []),
        "ref_trace": ref_trace,
        "missing_required_roles": missing_roles,
    }

    if res not in ALLOWED_RESOLUTIONS:
        return None, "invalid_resolution", diag
    if not refs or missing_roles:
        return None, "missing_required_ref", diag

    projected: dict[str, Any] | None = None

    if cat == "01_CALL_ARGS":
        callee_raw = str(rel.get("callee") or "").strip()
        if not _DOTTED_IDENT_RE.fullmatch(callee_raw):
            return None, "unsupported_projection", diag

        if "helper_forwarding" in rel:
            h_qual = str(rel.get("helper_qual_name") or "").strip()
            h_params = [
                str(p) for p in (rel.get("helper_param_names") or [])
                if isinstance(p, str) and _IDENT_RE.fullmatch(p)
            ][:6]
            projected = {
                "candidate": candidate_idx,
                "category": "01_CALL_ARGS",
                "callee": callee_raw,
                "forwarding": True,
                "bindings": [{"param": p, "mode": "keyword", "value_type": "expr"} for p in h_params],
                "omitted_defaults": [],
                "has_star_kwargs": False,
                "has_float_for_integral": False,
                "mock_intercepted": False,
                "resolution": res,
                "refs": refs,
            }
            if h_qual and not _DOTTED_IDENT_RE.fullmatch(h_qual):
                return None, "unsupported_projection", diag
        else:
            typed_bindings_raw = rel.get("typed_bindings")
            if not isinstance(typed_bindings_raw, list):
                return None, "unsupported_projection", diag
            clean_bindings: list[dict[str, str]] = []
            for tb in typed_bindings_raw[:6]:
                if not isinstance(tb, dict):
                    continue
                p_nm = str(tb.get("param") or "")
                mode = str(tb.get("mode") or "")
                vtype = str(tb.get("value_type") or "expr")
                if _IDENT_RE.fullmatch(p_nm) and mode in ALLOWED_BINDING_MODES and vtype in ALLOWED_VALUE_TYPES:
                    clean_bindings.append({"param": p_nm, "mode": mode, "value_type": vtype})
            omitted_names = [
                str(n) for n in (rel.get("omitted_default_names") or [])
                if isinstance(n, str) and _IDENT_RE.fullmatch(n)
            ][:6]
            projected = {
                "candidate": candidate_idx,
                "category": "01_CALL_ARGS",
                "callee": callee_raw,
                "forwarding": False,
                "bindings": clean_bindings,
                "omitted_defaults": omitted_names,
                "has_star_kwargs": bool(rel.get("has_star_kwargs", False)),
                "has_float_for_integral": bool(rel.get("has_float_for_integral_literal", False)),
                "mock_intercepted": bool(rel.get("mock_intercepted", False)),
                "resolution": res,
                "refs": refs,
            }

    elif cat == "02_RESULT_ASSERTION":
        dims = sorted({
            str(d) for d in (rel.get("observed_dimensions") or [])
            if str(d) in ALLOWED_OBSERVED_DIMENSIONS
        })
        kinds = sorted({
            str(k) for k in (rel.get("assert_kinds") or [])
            if str(k) in ALLOWED_ASSERT_KINDS
        })
        excs = sorted({
            str(e) for e in (rel.get("exception_types") or [])
            if isinstance(e, str) and _IDENT_RE.fullmatch(e)
        })[:6]
        if not dims or not kinds:
            return None, "unsupported_projection", diag
        projected = {
            "candidate": candidate_idx,
            "category": "02_RESULT_ASSERTION",
            "observed_dimensions": dims,
            "assert_kinds": kinds,
            "exception_types": excs,
            "traces_to_call": bool(rel.get("traces_to_call", False)),
            "resolution": res,
            "refs": refs,
        }

    elif cat == "03_BOUNDARY_INPUT":
        pred = str(rel.get("predicate") or "")
        match_val = rel.get("match")
        if pred not in ALLOWED_PREDICATES:
            return None, "unsupported_projection", diag
        if not (isinstance(match_val, bool) or match_val == "unknown"):
            return None, "unsupported_projection", diag
        projected = {
            "candidate": candidate_idx,
            "category": "03_BOUNDARY_INPUT",
            "predicate": pred,
            "match": match_val,
            "flows_to_call": bool(rel.get("actually_flows_to_call", False)),
            "resolution": res,
            "refs": refs,
        }

    elif cat == "04_BYPASS_ENV_GUARD":
        g_kind = str(rel.get("guard_kind") or "")
        g_dim = str(rel.get("guard_dimension") or "")
        g_dir = str(rel.get("guard_direction") or "")
        if (
            g_kind not in ALLOWED_GUARD_KINDS
            or g_dim not in ALLOWED_GUARD_DIMENSIONS
            or g_dir not in ALLOWED_GUARD_DIRECTIONS
        ):
            return None, "unsupported_projection", diag
        projected = {
            "candidate": candidate_idx,
            "category": "04_BYPASS_ENV_GUARD",
            "guard_kind": g_kind,
            "guard_dimension": g_dim,
            "guard_direction": g_dir,
            "resolution": res,
            "refs": refs,
        }

    else:
        return None, "unsupported_projection", diag

    # Final self-check against key whitelist
    allowed_keys = ALLOWED_RELATION_KEYS_BY_CATEGORY[cat]
    if set(projected.keys()) != allowed_keys:
        return None, "unsupported_projection", diag
    return projected, None, diag


def _format_evidence_block(json_str: str) -> tuple[str, int, int]:
    """Wrap canonical JSON payload in the unified heading + caution block and return exact UTF-8 byte offsets."""
    prefix = f"{UNIFIED_SECTION_HEADING}\n\n{UNIFIED_CAUTION_TEXT}\n\n"
    full = f"{prefix}{json_str}\n"
    start_byte = len(prefix.encode("utf-8"))
    end_byte = start_byte + len(json_str.encode("utf-8"))
    return full, start_byte, end_byte


def pack_relations(
    locations: list[dict[str, Any]],
    candidate_relations: dict[int, list[tuple[str, dict[str, Any]]]],
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Freeze `locations` under `max_bytes`, then pack `S` relations round-robin by whole-fact inclusion.

    `candidate_relations[cand_idx]` is a list of `(fact_id, projected_relation_dict)` for 1-based `cand_idx`.
    """
    frozen_locations = list(locations)
    truncation_reason: str | None = None

    # Reserve S's empty `"relations":[]` overhead when fitting `locations` alone
    while frozen_locations:
        s_probe = canonical_json_str({"locations": frozen_locations, "relations": []})
        block_probe, _, _ = _format_evidence_block(s_probe)
        if len(block_probe.encode("utf-8")) <= max_bytes:
            break
        frozen_locations.pop()
        truncation_reason = "locations_byte_budget"

    n_locs = len(frozen_locations)
    if n_locs == 0:
        return {
            "locations": [],
            "relations": [],
            "rendered_fact_ids": [],
            "dropped_by_budget": [],
            "truncation_reason": truncation_reason,
            "no_relation": True,
        }

    # Sort each candidate's relations deterministically by (category, primary_ref_path, primary_ref_start_line, fact_id)
    queues: dict[int, list[tuple[str, dict[str, Any]]]] = {}
    for idx in range(1, n_locs + 1):
        items = list(candidate_relations.get(idx) or [])
        items.sort(
            key=lambda pair: (
                pair[1]["category"],
                pair[1]["refs"][0]["path"],
                pair[1]["refs"][0]["start_line"],
                pair[0],
            )
        )
        queues[idx] = items

    selected_relations: list[dict[str, Any]] = []
    rendered_fact_ids: list[str] = []
    dropped_by_budget: list[str] = []

    # Round-robin across candidates 1..n_locs in two priority tiers:
    # Tier 0: standard S categories (01..04) so S+E4 never crowds out any S relation;
    # Tier 1: supplementary 05_PREP_FIXTURE_SCOPE relations into remaining byte headroom.
    for is_prep_tier in (False, True):
        tier_queues: dict[int, list[tuple[str, dict[str, Any]]]] = {
            idx: [
                pair
                for pair in queues[idx]
                if (pair[1]["category"] == "05_PREP_FIXTURE_SCOPE") == is_prep_tier
            ]
            for idx in range(1, n_locs + 1)
        }
        round_idx = 0
        while True:
            progressed = False
            for idx in range(1, n_locs + 1):
                q = tier_queues[idx]
                if round_idx >= len(q):
                    continue
                progressed = True
                fid, rel_obj = q[round_idx]
                trial = [*selected_relations, rel_obj]
                s_json = canonical_json_str({"locations": frozen_locations, "relations": trial})
                block_txt, _, _ = _format_evidence_block(s_json)
                if len(block_txt.encode("utf-8")) <= max_bytes:
                    selected_relations.append(rel_obj)
                    rendered_fact_ids.append(fid)
                else:
                    dropped_by_budget.append(fid)
                    if truncation_reason is None:
                        truncation_reason = "relations_byte_budget"
            if not progressed:
                break
            round_idx += 1

    return {
        "locations": frozen_locations,
        "relations": selected_relations,
        "rendered_fact_ids": rendered_fact_ids,
        "dropped_by_budget": dropped_by_budget,
        "truncation_reason": truncation_reason,
        "no_relation": len(selected_relations) == 0,
    }


def validate_location_relation_payload(
    l_payload: Any,
    s_payload: Any,
    repo_root: Path,
    *,
    max_groups: int = DEFAULT_MAX_GROUPS,
) -> list[str]:
    """Strictly validate `(l_payload, s_payload)` against `locations-relations-v1` schema and `repo_root`.

    Returns a list of error strings (empty list means PASS).
    """
    errors: list[str] = []
    if not isinstance(l_payload, dict) or set(l_payload.keys()) != {"locations"}:
        errors.append("L payload must be a JSON object with exact key {'locations'}")
        return errors
    if not isinstance(s_payload, dict) or set(s_payload.keys()) not in ({"locations"}, {"locations", "relations"}):
        errors.append("S payload must be a JSON object with keys {'locations'} or {'locations', 'relations'}")
        return errors

    # Strip "relations" from S and assert byte-exact equality with L
    s_without_rel = {k: v for k, v in s_payload.items() if k != "relations"}
    if canonical_json_bytes(l_payload) != canonical_json_bytes(s_without_rel):
        errors.append("L/S locations mismatch after stripping S.relations")

    locs = l_payload.get("locations")
    if not isinstance(locs, list):
        errors.append("locations must be a list")
        return errors
    if len(locs) > max_groups:
        errors.append(f"locations length {len(locs)} exceeds max_groups={max_groups}")

    file_cache: dict[str, tuple[str, int]] = {}
    seen_locs: set[tuple[str, str]] = set()
    for i, loc in enumerate(locs, start=1):
        if not isinstance(loc, dict) or set(loc.keys()) != LOCATION_KEYS:
            errors.append(f"location[{i}] keys invalid: {set(loc.keys()) if isinstance(loc, dict) else type(loc)}")
            continue
        p = loc["path"]
        q = loc["qualified_name"]
        s_ln = loc["start_line"]
        e_ln = loc["end_line"]
        if not is_valid_qualified_name(q):
            errors.append(f"location[{i}] invalid qualified_name: {q!r}")
        key = (str(p), str(q))
        if key in seen_locs:
            errors.append(f"location[{i}] duplicate physical identity: {key}")
        seen_locs.add(key)
        ok, _sha, err = _validate_rel_path_and_bounds(repo_root, str(p), s_ln, e_ln, file_cache=file_cache)
        if not ok:
            errors.append(f"location[{i}] base validation failed: {err} ({p}:{s_ln}-{e_ln})")

    rels = s_payload.get("relations")
    if rels is not None:
        if not isinstance(rels, list):
            errors.append("S.relations must be a list")
            return errors
        for r_idx, rel in enumerate(rels, start=1):
            if not isinstance(rel, dict):
                errors.append(f"relation[{r_idx}] must be an object")
                continue
            cat = rel.get("category")
            if cat not in ALLOWED_RELATION_KEYS_BY_CATEGORY:
                errors.append(f"relation[{r_idx}] unsupported category: {cat!r}")
                continue
            expected_keys = ALLOWED_RELATION_KEYS_BY_CATEGORY[cat]
            if set(rel.keys()) != expected_keys:
                errors.append(
                    f"relation[{r_idx}] key mismatch for {cat}: got {sorted(rel.keys())}, expected {sorted(expected_keys)}"
                )
                continue
            cand = rel["candidate"]
            if not _is_strict_int(cand) or not (1 <= cand <= len(locs)):
                errors.append(f"relation[{r_idx}] candidate index out of range: {cand!r} (n_locs={len(locs)})")
            if rel["resolution"] not in ALLOWED_RESOLUTIONS:
                errors.append(f"relation[{r_idx}] invalid resolution: {rel['resolution']!r}")
            refs = rel["refs"]
            if not isinstance(refs, list) or not refs:
                errors.append(f"relation[{r_idx}] refs must be a non-empty list")
            else:
                for ref_i, rf in enumerate(refs, start=1):
                    if not isinstance(rf, dict) or set(rf.keys()) != REF_KEYS:
                        errors.append(f"relation[{r_idx}].refs[{ref_i}] invalid keys")
                        continue
                    ok, _sha, err = _validate_rel_path_and_bounds(
                        repo_root, str(rf["path"]), rf["start_line"], rf["end_line"], file_cache=file_cache
                    )
                    if not ok:
                        errors.append(f"relation[{r_idx}].refs[{ref_i}] base validation failed: {err}")

            # Category-specific strict field type & enum checks
            if cat == "01_CALL_ARGS":
                if not isinstance(rel["callee"], str) or not _DOTTED_IDENT_RE.fullmatch(rel["callee"]):
                    errors.append(f"relation[{r_idx}] invalid callee: {rel['callee']!r}")
                if not isinstance(rel["forwarding"], bool) or not isinstance(rel["has_star_kwargs"], bool) or not isinstance(rel["has_float_for_integral"], bool) or not isinstance(rel["mock_intercepted"], bool):
                    errors.append(f"relation[{r_idx}] boolean field type error")
                if not isinstance(rel["bindings"], list):
                    errors.append(f"relation[{r_idx}] bindings must be list")
                else:
                    for b in rel["bindings"]:
                        if (
                            not isinstance(b, dict)
                            or set(b.keys()) != {"param", "mode", "value_type"}
                            or not isinstance(b["param"], str)
                            or not _IDENT_RE.fullmatch(b["param"])
                            or b["mode"] not in ALLOWED_BINDING_MODES
                            or b["value_type"] not in ALLOWED_VALUE_TYPES
                        ):
                            errors.append(f"relation[{r_idx}] invalid binding entry: {b!r}")
                if not isinstance(rel["omitted_defaults"], list) or any(
                    not isinstance(x, str) or not _IDENT_RE.fullmatch(x) for x in rel["omitted_defaults"]
                ):
                    errors.append(f"relation[{r_idx}] invalid omitted_defaults")
            elif cat == "02_RESULT_ASSERTION":
                if not isinstance(rel["observed_dimensions"], list) or not rel["observed_dimensions"] or any(
                    d not in ALLOWED_OBSERVED_DIMENSIONS for d in rel["observed_dimensions"]
                ):
                    errors.append(f"relation[{r_idx}] invalid observed_dimensions")
                if not isinstance(rel["assert_kinds"], list) or not rel["assert_kinds"] or any(
                    k not in ALLOWED_ASSERT_KINDS for k in rel["assert_kinds"]
                ):
                    errors.append(f"relation[{r_idx}] invalid assert_kinds")
                if not isinstance(rel["exception_types"], list) or any(
                    not isinstance(e, str) or not _IDENT_RE.fullmatch(e) for e in rel["exception_types"]
                ):
                    errors.append(f"relation[{r_idx}] invalid exception_types")
                if not isinstance(rel["traces_to_call"], bool):
                    errors.append(f"relation[{r_idx}] traces_to_call must be bool")
            elif cat == "03_BOUNDARY_INPUT":
                if rel["predicate"] not in ALLOWED_PREDICATES:
                    errors.append(f"relation[{r_idx}] invalid predicate: {rel['predicate']!r}")
                if not (isinstance(rel["match"], bool) or rel["match"] == "unknown"):
                    errors.append(f"relation[{r_idx}] invalid match: {rel['match']!r}")
                if not isinstance(rel["flows_to_call"], bool):
                    errors.append(f"relation[{r_idx}] flows_to_call must be bool")
            elif cat == "04_BYPASS_ENV_GUARD":
                if (
                    rel["guard_kind"] not in ALLOWED_GUARD_KINDS
                    or rel["guard_dimension"] not in ALLOWED_GUARD_DIMENSIONS
                    or rel["guard_direction"] not in ALLOWED_GUARD_DIRECTIONS
                ):
                    errors.append(f"relation[{r_idx}] invalid guard enum")
            elif cat == "05_PREP_FIXTURE_SCOPE":
                if (
                    rel["prep_kind"] not in ALLOWED_PREP_KINDS
                    or rel["scope"] not in ALLOWED_PREP_SCOPES
                    or not isinstance(rel["symbol"], str)
                    or not _PREP_SYMBOL_RE.fullmatch(rel["symbol"])
                    or rel["resolution"] != "resolved"
                ):
                    errors.append(f"relation[{r_idx}] invalid 05_PREP_FIXTURE_SCOPE fields: {rel!r}")
            elif cat == "MOCK_INTERCEPTION":
                if rel["intercepted"] is not True:
                    errors.append(f"relation[{r_idx}] intercepted must be True")
            elif cat == "CONTRASTIVE_PAIR":
                oc = rel["other_candidate"]
                if not _is_strict_int(oc) or not (1 <= oc <= len(locs)) or oc == cand:
                    errors.append(f"relation[{r_idx}] invalid other_candidate: {oc!r}")
                if rel["contrast_kind"] not in ALLOWED_CONTRAST_KINDS:
                    errors.append(f"relation[{r_idx}] invalid contrast_kind: {rel['contrast_kind']!r}")

    return errors


@dataclass
class RenderedLocationPair:
    task_id: str
    evidence_mode: str
    locations: list[dict[str, Any]]
    relations: list[dict[str, Any]]
    displayed_candidate_ids: list[str]
    omitted_candidate_count: int
    truncation_reason: str | None
    no_relation: bool
    locations_sha256: str
    l_locations_sha256: str
    s_locations_sha256: str
    relations_sha256: str
    rendered_fact_ids: list[str]
    l_json: str
    s_json: str
    l_text: str
    s_text: str
    l_json_offset: tuple[int, int]
    s_json_offset: tuple[int, int]
    l_bytes: int
    s_bytes: int
    byte_diff: int
    extra_ref_paths: list[str]
    extra_ref_lines: list[dict[str, Any]]
    pre_display_trigger: dict[str, Any]
    trigger_decision: dict[str, Any]
    trigger_evidence_rendered: bool
    trigger_locations_only: bool
    candidate_trace: list[dict[str, Any]] = field(default_factory=list)
    fact_trace: list[dict[str, Any]] = field(default_factory=list)
    dedup_trace: list[dict[str, Any]] = field(default_factory=list)
    audit_errors: list[dict[str, Any]] = field(default_factory=list)
    locations_overflowed_budget: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_prep_fixture_scope_relations(
    *,
    grp: CandidateEvidenceGroup,
    cand_idx: int,
    index: RepoSourceIndex,
    file_cache: dict[str, tuple[str, int]],
    ast_cache: dict[str, ast.Module | None],
) -> list[tuple[str, dict[str, Any]]]:
    """Extract verified `05_PREP_FIXTURE_SCOPE` pointers (`fixture_definition`, `class_setup`, `mock_target`)."""
    out: list[tuple[str, dict[str, Any]]] = []
    t_meta = index.tests_by_id.get(grp.test_id)
    if not t_meta:
        return out

    rel_path = str(t_meta["rel_path"])

    # 1. Uniquely resolved fixture definitions (prioritizing cross-file `conftest.py` first, max 2)
    fx_candidates: list[tuple[int, str, dict[str, Any]]] = []
    seen_fx: set[str] = set()
    for fx_name in [*(t_meta.get("direct_usefixtures") or []), *(t_meta.get("arg_names") or [])]:
        fx_s = str(fx_name or "").strip()
        if not fx_s or fx_s in seen_fx or not _PREP_SYMBOL_RE.fullmatch(fx_s):
            continue
        seen_fx.add(fx_s)
        res_stat, fx_defs = index.resolve_fixture_for_test_file(rel_path, fx_s)
        if res_stat == "resolved" and len(fx_defs) == 1:
            fd = fx_defs[0]
            is_ext = 0 if str(fd.get("rel_path") or "") != rel_path else 1
            fx_candidates.append((is_ext, fx_s, fd))
    def _get_tree(target_rel: str) -> ast.Module | None:
        if target_rel not in ast_cache:
            fpath = index.repo_root / target_rel
            tree_parsed: ast.Module | None = None
            if fpath.is_file():
                raw = fpath.read_bytes()
                if hashlib.sha256(raw).hexdigest() == index.file_hashes.get(target_rel):
                    try:
                        tree_parsed = ast.parse(raw.decode("utf-8", errors="replace"))
                    except SyntaxError:
                        tree_parsed = None
            ast_cache[target_rel] = tree_parsed
        return ast_cache.get(target_rel)

    def _infer_fixture_scope(f_rel: str, fx_name: str, fd: dict[str, Any]) -> str:
        raw_sc = str(fd.get("scope") or "").strip().lower()
        if raw_sc in ALLOWED_PREP_SCOPES:
            return raw_sc
        ftree = _get_tree(f_rel)
        if ftree is not None:
            for nd in ast.walk(ftree):
                if isinstance(nd, (ast.FunctionDef, ast.AsyncFunctionDef)) and nd.name == fx_name:
                    for dec in nd.decorator_list:
                        if isinstance(dec, ast.Call):
                            for kw in dec.keywords:
                                if kw.arg == "scope" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                                    sc_val = kw.value.value.strip().lower()
                                    if sc_val in ALLOWED_PREP_SCOPES:
                                        return sc_val
                    break
        return "function"

    fx_candidates.sort(key=lambda item: (item[0], item[1]))
    for _, fx_s, fd in fx_candidates[:2]:
        f_rel = str(fd["rel_path"])
        s_ln = int(fd["lineno"])
        e_ln = min(int(fd["end_lineno"]), s_ln + 25)
        sc = _infer_fixture_scope(f_rel, fx_s, fd)
        ok, _, _ = _validate_rel_path_and_bounds(
            index.repo_root,
            f_rel,
            s_ln,
            e_ln,
            expected_sha256=index.file_hashes.get(f_rel),
            file_cache=file_cache,
        )
        if ok:
            fid = hashlib.sha256(f"PREP_FX::{grp.test_id}::{fx_s}::{f_rel}:{s_ln}".encode("utf-8")).hexdigest()[:20]
            out.append((
                fid,
                {
                    "candidate": cand_idx,
                    "category": "05_PREP_FIXTURE_SCOPE",
                    "prep_kind": "fixture_definition",
                    "symbol": fx_s,
                    "scope": sc,
                    "resolution": "resolved",
                    "refs": [{"path": f_rel, "start_line": s_ln, "end_line": e_ln}],
                },
            ))

    tree = _get_tree(rel_path)
    if tree is None:
        return out

    fn_node, cls_node = _find_ast_test_node(tree, str(t_meta["qual_name"]))

    # 2. Enclosing class `setUp` / `setUpClass` / `setup_method` / `asyncSetUp` (max 1)
    if cls_node is not None:
        setup_names = ("setUp", "asyncSetUp", "setup_method", "setUpClass", "setup_class")
        found_setup = None
        for item in cls_node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in setup_names:
                found_setup = item
                break
        if found_setup is not None:
            s_ln = min([found_setup.lineno] + [d.lineno for d in found_setup.decorator_list])
            e_ln = min(int(getattr(found_setup, "end_lineno", found_setup.lineno) or found_setup.lineno), s_ln + 25)
            sc = "class" if found_setup.name in ("setUpClass", "setup_class") else "function"
            ok, _, _ = _validate_rel_path_and_bounds(
                index.repo_root,
                rel_path,
                s_ln,
                e_ln,
                expected_sha256=index.file_hashes.get(rel_path),
                file_cache=file_cache,
            )
            if ok and _PREP_SYMBOL_RE.fullmatch(found_setup.name):
                fid = hashlib.sha256(f"PREP_SETUP::{grp.test_id}::{found_setup.name}:{s_ln}".encode("utf-8")).hexdigest()[:20]
                out.append((
                    fid,
                    {
                        "candidate": cand_idx,
                        "category": "05_PREP_FIXTURE_SCOPE",
                        "prep_kind": "class_setup",
                        "symbol": found_setup.name,
                        "scope": sc,
                        "resolution": "resolved",
                        "refs": [{"path": rel_path, "start_line": s_ln, "end_line": e_ln}],
                    },
                ))

    # 3. Specific `mock.patch` / `monkeypatch.setattr` target symbol (max 2)
    if fn_node is not None:
        seen_mocks: set[tuple[str, int]] = set()

        def _dotted_name(expr: ast.AST) -> str:
            if isinstance(expr, ast.Name):
                return expr.id
            if isinstance(expr, ast.Attribute):
                base = _dotted_name(expr.value)
                return f"{base}.{expr.attr}" if base else expr.attr
            return ""

        for sub in ast.walk(fn_node):
            if not isinstance(sub, ast.Call):
                continue
            cname = _dotted_name(sub.func)
            if not cname:
                continue
            tgt_sym = ""
            if cname == "patch" or cname.endswith((".patch", "patch.object", "monkeypatch.setattr")):
                if sub.args:
                    a0 = sub.args[0]
                    if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                        tgt_sym = a0.value.strip()
                    else:
                        tgt_sym = _dotted_name(a0)
                    if (cname.endswith("patch.object") or cname.endswith("monkeypatch.setattr")) and len(sub.args) >= 2:
                        a1 = sub.args[1]
                        if isinstance(a1, ast.Constant) and isinstance(a1.value, str) and tgt_sym:
                            tgt_sym = f"{tgt_sym}.{a1.value.strip()}"
                        elif isinstance(a1, ast.Constant) and isinstance(a1.value, str):
                            tgt_sym = a1.value.strip()
            if not tgt_sym or not _PREP_SYMBOL_RE.fullmatch(tgt_sym):
                continue
            c_s = int(sub.lineno)
            c_e = max(c_s, min(int(getattr(sub, "end_lineno", c_s) or c_s), c_s + 5))
            if (tgt_sym, c_s) in seen_mocks:
                continue
            seen_mocks.add((tgt_sym, c_s))
            ok, _, _ = _validate_rel_path_and_bounds(
                index.repo_root,
                rel_path,
                c_s,
                c_e,
                expected_sha256=index.file_hashes.get(rel_path),
                file_cache=file_cache,
            )
            if ok:
                fid = hashlib.sha256(f"PREP_MOCK::{grp.test_id}::{tgt_sym}:{c_s}".encode("utf-8")).hexdigest()[:20]
                out.append((
                    fid,
                    {
                        "candidate": cand_idx,
                        "category": "05_PREP_FIXTURE_SCOPE",
                        "prep_kind": "mock_target",
                        "symbol": tgt_sym,
                        "scope": "method_call",
                        "resolution": "resolved",
                        "refs": [{"path": rel_path, "start_line": c_s, "end_line": c_e}],
                    },
                ))
            if len(seen_mocks) >= 2:
                break

    return out


def render_location_pair(
    *,
    index: RepoSourceIndex,
    bundle: TaskEvidenceBundle,
    canonical_p0: list[str] | None = None,
    max_groups: int = DEFAULT_MAX_GROUPS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    ordered_candidate_ids: list[str] | None = None,
    project_out_of_d_task_markdown: str | None = None,
    include_prep_fixture_scope: bool = False,
) -> RenderedLocationPair:
    """Single entry point generating `locations-relations-v1` evidence for arms `L` and `S`.

    When `ordered_candidate_ids` is supplied (T6a), candidates are projected STRICTLY in that
    order from frozen `bundle.groups` without ever reverting to the original `D` rank.
    When `project_out_of_d_task_markdown` is provided (W6 out-of-`D` bridge), any candidate in
    `ordered_candidate_ids` outside `bundle.groups` is deep-inspected on demand against `index`.
    """
    p0_list = list(canonical_p0 or [])
    if ordered_candidate_ids is not None and project_out_of_d_task_markdown is not None:
        bundle = ensure_bundle_covers_candidates(
            bundle=bundle,
            task_markdown=project_out_of_d_task_markdown,
            index=index,
            candidate_ids=list(ordered_candidate_ids),
            canonical_p0=p0_list,
        )
    p0_set = set(p0_list)
    pre_display_trigger = evaluate_v51_trigger(bundle, p0_list, allowed_candidate_ids=None)

    orig_d_rank_by_id: dict[str, int] = {g.test_id: i for i, g in enumerate(bundle.groups, start=1)}
    orig_score_by_id: dict[str, float] = {g.test_id: float(g.score) for g in bundle.groups}
    pre_audit_errors: list[dict[str, Any]] = []

    if ordered_candidate_ids is not None:
        grp_by_id: dict[str, CandidateEvidenceGroup] = {g.test_id: g for g in bundle.groups}
        grp_by_phys: dict[str, CandidateEvidenceGroup] = {}
        for g in bundle.groups:
            rel, qual, _, _, _ = _normalize_physical_identity(g, index)
            phys_id = f"{rel}::{qual}"
            if phys_id not in grp_by_phys:
                grp_by_phys[phys_id] = g
        groups_to_render: list[CandidateEvidenceGroup] = []
        for cid in ordered_candidate_ids:
            g = grp_by_id.get(cid) or grp_by_phys.get(cid)
            if g is None:
                pre_audit_errors.append({
                    "test_id": cid,
                    "error": "ordered_candidate_not_in_frozen_D",
                })
                continue
            groups_to_render.append(g)
    else:
        groups_to_render = list(bundle.groups)

    loc_res = build_locations(groups_to_render, index, max_groups=max_groups)
    raw_locations: list[dict[str, Any]] = loc_res["locations"]
    selected_groups: list[CandidateEvidenceGroup] = loc_res["selected_groups"]
    file_cache: dict[str, tuple[str, int]] = loc_res["file_cache"]
    audit_errors: list[dict[str, Any]] = pre_audit_errors + list(loc_res["audit_errors"])

    # Map canonical physical IDs to 1-based candidate indices in `raw_locations`
    id_to_idx: dict[str, int] = {
        f"{loc['path']}::{loc['qualified_name']}": idx
        for idx, loc in enumerate(raw_locations, start=1)
    }

    candidate_relations: dict[int, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    fact_trace: list[dict[str, Any]] = []
    prep_ast_cache: dict[str, ast.Module | None] = {}

    for idx, grp in enumerate(selected_groups, start=1):
        for f in grp.facts:
            proj, drop_reason, diag = project_fact(f, idx, index, file_cache=file_cache)
            if proj is not None:
                candidate_relations[idx].append((f.fact_id, proj))
                fact_trace.append({**diag, "projected": True, "rendered": False, "drop_reason": None})
            else:
                fact_trace.append({**diag, "projected": False, "rendered": False, "drop_reason": drop_reason})

        # Typed mock interception relation (if line verified)
        if grp.mock_interception_warning and _is_strict_int(grp.mock_interception_line):
            m_ln = int(grp.mock_interception_line)
            ok, m_sha, m_err = _validate_rel_path_and_bounds(
                index.repo_root,
                grp.rel_path,
                m_ln,
                m_ln,
                expected_sha256=index.file_hashes.get(grp.rel_path),
                file_cache=file_cache,
            )
            mfid = hashlib.sha256(f"MOCK::{grp.test_id}::{m_ln}".encode("utf-8")).hexdigest()[:20]
            if ok:
                m_rel = {
                    "candidate": idx,
                    "category": "MOCK_INTERCEPTION",
                    "intercepted": True,
                    "resolution": "resolved",
                    "refs": [{"path": grp.rel_path, "start_line": m_ln, "end_line": m_ln}],
                }
                candidate_relations[idx].append((mfid, m_rel))
                fact_trace.append({
                    "test_id": grp.test_id,
                    "fact_id": mfid,
                    "category": "MOCK_INTERCEPTION",
                    "resolution": "resolved",
                    "required_ref_roles": ["mock_interception"],
                    "ref_trace": [{"path": grp.rel_path, "start_line": m_ln, "end_line": m_ln, "role": "mock_interception", "file_sha256": m_sha, "ok": True, "error": None}],
                    "missing_required_roles": [],
                    "projected": True,
                    "rendered": False,
                    "drop_reason": None,
                })
            else:
                fact_trace.append({
                    "test_id": grp.test_id,
                    "fact_id": mfid,
                    "category": "MOCK_INTERCEPTION",
                    "resolution": "resolved",
                    "required_ref_roles": ["mock_interception"],
                    "ref_trace": [{"path": grp.rel_path, "start_line": m_ln, "end_line": m_ln, "role": "mock_interception", "file_sha256": m_sha, "ok": False, "error": m_err}],
                    "missing_required_roles": ["mock_interception"],
                    "projected": False,
                    "rendered": False,
                    "drop_reason": "missing_required_ref",
                })

        # Contrastive sibling ONLY when the sibling is ALSO in the frozen `locations` table (never leak 5th candidate!)
        if grp.contrastive_sibling:
            sib_id = str(grp.contrastive_sibling.get("sibling_test_id") or "")
            c_kind = str(grp.contrastive_sibling.get("contrast_kind") or "")
            other_idx = id_to_idx.get(sib_id)
            if other_idx is not None and other_idx != idx and c_kind in ALLOWED_CONTRAST_KINDS:
                loc = raw_locations[idx - 1]
                cfid = hashlib.sha256(f"CONTRAST::{grp.test_id}::{sib_id}::{c_kind}".encode("utf-8")).hexdigest()[:20]
                c_rel = {
                    "candidate": idx,
                    "category": "CONTRASTIVE_PAIR",
                    "other_candidate": other_idx,
                    "contrast_kind": c_kind,
                    "resolution": "resolved",
                    "refs": [{"path": loc["path"], "start_line": loc["start_line"], "end_line": loc["end_line"]}],
                }
                candidate_relations[idx].append((cfid, c_rel))
                fact_trace.append({
                    "test_id": grp.test_id,
                    "fact_id": cfid,
                    "category": "CONTRASTIVE_PAIR",
                    "resolution": "resolved",
                    "required_ref_roles": ["test_definition"],
                    "ref_trace": [{"path": loc["path"], "start_line": loc["start_line"], "end_line": loc["end_line"], "role": "test_definition", "file_sha256": index.file_hashes.get(loc["path"]), "ok": True, "error": None}],
                    "missing_required_roles": [],
                    "projected": True,
                    "rendered": False,
                    "drop_reason": None,
                })

        if include_prep_fixture_scope:
            for pfid, prel in _extract_prep_fixture_scope_relations(
                grp=grp,
                cand_idx=idx,
                index=index,
                file_cache=file_cache,
                ast_cache=prep_ast_cache,
            ):
                rf0 = prel["refs"][0]
                candidate_relations[idx].append((pfid, prel))
                fact_trace.append({
                    "test_id": grp.test_id,
                    "fact_id": pfid,
                    "category": "05_PREP_FIXTURE_SCOPE",
                    "resolution": "resolved",
                    "required_ref_roles": [prel["prep_kind"]],
                    "ref_trace": [{
                        "path": rf0["path"],
                        "start_line": rf0["start_line"],
                        "end_line": rf0["end_line"],
                        "role": prel["prep_kind"],
                        "file_sha256": index.file_hashes.get(rf0["path"]),
                        "ok": True,
                        "error": None,
                    }],
                    "missing_required_roles": [],
                    "projected": True,
                    "rendered": False,
                    "drop_reason": None,
                })

    packed = pack_relations(raw_locations, candidate_relations, max_bytes=max_bytes)
    final_locations: list[dict[str, Any]] = packed["locations"]
    final_relations: list[dict[str, Any]] = packed["relations"]
    rendered_fact_ids: list[str] = packed["rendered_fact_ids"]
    rendered_fact_set = set(rendered_fact_ids)
    budget_dropped_set = set(packed["dropped_by_budget"])
    no_relation: bool = packed["no_relation"]

    # Update fact_trace with final render / drop_reason status
    final_displayed_ids = [f"{loc['path']}::{loc['qualified_name']}" for loc in final_locations]
    final_displayed_set = set(final_displayed_ids)
    for ft in fact_trace:
        fid = ft["fact_id"]
        if fid in rendered_fact_set:
            ft["rendered"] = True
            ft["drop_reason"] = None
        elif fid in budget_dropped_set:
            ft["rendered"] = False
            ft["drop_reason"] = "byte_budget"
        elif ft["projected"] and ft["test_id"] not in final_displayed_set:
            ft["rendered"] = False
            ft["drop_reason"] = "candidate_trimmed_by_budget"

    # Build L and S payloads & text blocks
    l_payload: dict[str, Any] = {"locations": final_locations}
    if no_relation:
        # Blueprint Section 4.1 Rule 5: when relations empty, S reuses L's exact object
        s_payload: dict[str, Any] = {"locations": final_locations}
    else:
        s_payload = {"locations": final_locations, "relations": final_relations}

    if not final_locations:
        # Empty locations -> R/L/S share empty additional block; locations_sha256 = sha256(b"[]")
        l_json = canonical_json_str(l_payload)
        s_json = canonical_json_str(s_payload)
        l_text = ""
        s_text = ""
        l_off = (0, 0)
        s_off = (0, 0)
    else:
        l_json = canonical_json_str(l_payload)
        s_json = canonical_json_str(s_payload)
        l_text, l_s, l_e = _format_evidence_block(l_json)
        s_text, s_s, s_e = _format_evidence_block(s_json)
        l_off = (l_s, l_e)
        s_off = (s_s, s_e)

    # Compute hashes
    loc_sha = sha256_canonical(final_locations)
    l_loc_sha = sha256_canonical(l_payload["locations"])
    s_loc_sha = sha256_canonical(s_payload["locations"])
    rel_sha = sha256_canonical(final_relations)

    # Compute extra_ref_paths & extra_ref_lines (refs outside displayed candidate files/ranges)
    loc_paths = {loc["path"] for loc in final_locations}
    loc_ranges_by_path: dict[str, list[tuple[int, int]]] = defaultdict(list)
    for loc in final_locations:
        loc_ranges_by_path[loc["path"]].append((loc["start_line"], loc["end_line"]))

    extra_ref_paths_set: set[str] = set()
    extra_ref_lines: list[dict[str, Any]] = []
    seen_extra_lines: set[tuple[str, int, int]] = set()
    for rel_obj in final_relations:
        for rf in rel_obj["refs"]:
            rp, rs, re_ln = rf["path"], rf["start_line"], rf["end_line"]
            if rp not in loc_paths:
                extra_ref_paths_set.add(rp)
            inside_any = any(ls <= rs and re_ln <= le for ls, le in loc_ranges_by_path.get(rp, []))
            if not inside_any:
                ek = (rp, rs, re_ln)
                if ek not in seen_extra_lines:
                    seen_extra_lines.add(ek)
                    extra_ref_lines.append({"path": rp, "start_line": rs, "end_line": re_ln})

    # Visible-restricted trigger decision (Blueprint Section 4.1 Rule 6)
    if not final_locations:
        trigger_decision = {"should_trigger": False, "reasons": []}
    else:
        trigger_decision = evaluate_v51_trigger(bundle, p0_list, allowed_candidate_ids=final_displayed_set)

    # Check whether trigger-supporting candidates actually have rendered relations in S
    cands_with_rels = {final_displayed_ids[r["candidate"] - 1] for r in final_relations}
    trig_cands = {c for r in trigger_decision["reasons"] for c in (r.get("candidates") or [])}
    trigger_evidence_rendered = bool(trig_cands and (trig_cands & cands_with_rels))
    trigger_locations_only = bool(trigger_decision["should_trigger"] and not trigger_evidence_rendered)

    # Candidate trace across full pool & deep groups
    pool_rank_by_id = {tid: idx for idx, tid in enumerate(bundle.candidate_pool_ids, start=1)}
    deep_rank_by_id = {g.test_id: idx for idx, g in enumerate(bundle.groups, start=1)}
    deep_by_id = {g.test_id: g for g in bundle.groups}
    disp_rank_by_id = {tid: idx for idx, tid in enumerate(final_displayed_ids, start=1)}
    err_ids = {e["test_id"]: e["error"] for e in audit_errors}
    dedup_ids = {d["raw_test_id"]: "duplicate_physical_definition" for d in loc_res["dedup_trace"] if "duplicate_of_display_rank" in d}

    all_traced_ids = list(dict.fromkeys([*bundle.candidate_pool_ids, *[g.test_id for g in bundle.groups]]))
    ordered_set = set(ordered_candidate_ids) if ordered_candidate_ids is not None else None
    candidate_trace: list[dict[str, Any]] = []
    for tid in all_traced_ids:
        g_obj = deep_by_id.get(tid)
        d_rank = disp_rank_by_id.get(tid)
        drop_r: str | None = None
        if d_rank is None:
            if tid in err_ids:
                drop_r = f"audit_error:{err_ids[tid]}"
            elif tid in dedup_ids:
                drop_r = dedup_ids[tid]
            elif ordered_set is not None and tid not in ordered_set:
                drop_r = "not_in_ordered_ids"
            elif tid in deep_rank_by_id:
                drop_r = "byte_budget" if packed["truncation_reason"] == "locations_byte_budget" else "max_groups_cap"
            else:
                drop_r = "outside_deep_window"
        candidate_trace.append({
            "test_id": tid,
            "pool_rank": pool_rank_by_id.get(tid),
            "deep_rank": orig_d_rank_by_id.get(tid),
            "raw_score": orig_score_by_id.get(tid),
            "display_rank": d_rank,
            "entry_paths": list(g_obj.entry_paths) if g_obj else [],
            "in_p0": tid in p0_set,
            "has_rendered_relations": tid in cands_with_rels,
            "drop_reason": drop_r,
        })

    l_bytes = len(l_text.encode("utf-8"))
    s_bytes = len(s_text.encode("utf-8"))
    locations_overflowed = len(final_locations) < len(raw_locations)

    # Self-audit before returning
    payload_errors = validate_location_relation_payload(l_payload, s_payload, index.repo_root, max_groups=max_groups)
    for pe in payload_errors:
        audit_errors.append({"test_id": bundle.task_id, "error": pe})

    return RenderedLocationPair(
        task_id=bundle.task_id,
        evidence_mode=EVIDENCE_MODE_LOCATIONS_RELATIONS,
        locations=final_locations,
        relations=final_relations,
        displayed_candidate_ids=final_displayed_ids,
        omitted_candidate_count=max(0, len(bundle.groups) - len(final_locations)),
        truncation_reason=packed["truncation_reason"],
        no_relation=no_relation,
        locations_sha256=loc_sha,
        l_locations_sha256=l_loc_sha,
        s_locations_sha256=s_loc_sha,
        relations_sha256=rel_sha,
        rendered_fact_ids=rendered_fact_ids,
        l_json=l_json,
        s_json=s_json,
        l_text=l_text,
        s_text=s_text,
        l_json_offset=l_off,
        s_json_offset=s_off,
        l_bytes=l_bytes,
        s_bytes=s_bytes,
        byte_diff=s_bytes - l_bytes,
        extra_ref_paths=sorted(extra_ref_paths_set),
        extra_ref_lines=extra_ref_lines,
        pre_display_trigger=pre_display_trigger,
        trigger_decision=trigger_decision,
        trigger_evidence_rendered=trigger_evidence_rendered,
        trigger_locations_only=trigger_locations_only,
        candidate_trace=candidate_trace,
        fact_trace=fact_trace,
        dedup_trace=loc_res["dedup_trace"],
        audit_errors=audit_errors,
        locations_overflowed_budget=locations_overflowed,
    )
