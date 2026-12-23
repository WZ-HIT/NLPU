"""Zero-call Train-197 reverse analysis: In-Place Verification Responsibility Allocation vs. Standalone New Tests.

Strictly locked to `Train-197` (`157` `train_pos157` + `40` `train_neg40`; ZERO `Dev-63` or `Test-173`
records accessed; ZERO live model calls).

Performs four deterministic analyses:
1. Deep-Leaf AST Before/After Edit-Mechanism Taxonomy across all `1,036` gold modified test methods in `Train-156`:
   - `M1_EXISTING_ASSERTION_CONFLICT`: >=1 existing assertion, `raises`/`warns` expectation, custom check, or
     assertion-referenced expected-value variable (`expected*`, `msg`, `err`, `warn`, `target`, `want`) modified/deleted.
   - `M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION`: all existing assertions preserved, zero net new assertions added,
     existing call signature / mock / setup / decorator / `async` harness / PEP-484 annotation migrated.
   - `M3_PARAM_OR_CASE_TABLE_APPEND`: all existing assertions & old cases preserved intact; new row(s) appended to
     `@parametrize` (`M3a`) or literal case container/loop (`M3b`).
   - `M4_INPLACE_ASSERTION_OR_STANZA_APPEND`: all existing assertions preserved intact, untyped `def`/`async def`
     signature preserved, and >=1 brand-new regression assertion appended in-place (`M4a` same-call postcondition,
     `M4b` new sub-call + assertion stanza, `M4c` instrumented existing call + new postcondition assertion).
2. PR-Level Verification Allocation Taxonomy across all `197` training PRs (`P1..P4`, `Z0`, `N1..N3`).
3. Full-Denominator (`1,036 / 1,036`) Stage-1 (`P0`) -> `D` Pool -> `Top-8` -> Stage-2 (`T10b` 5-arm + `T13c`)
   Conversion Funnel stratified by `M1 / M2 / M3 / M4` — quantifying the "Old-Assertion-Passes Rejection Blind Spot".
4. Three-Level Pre-PR Base-AST Responsibility-Allocation Discriminator Evaluation (`H1` Caller Exclusivity,
   `H2` API-Umbrella vs Scenario-Sibling Naming, `H3` Extensible Table/Loop Container, `H4` Target Binding & Harness
   Investment, `H5` Task Novelty Clues, `H6` File-Level `pytest-parametrize` vs `unittest.TestCase` Convention,
   `H7` Co-Located `P0` Companion Ownership):
   - Level A (Within-Existing-File Method Allocation): All `63` `M3/M4` gold in-place methods vs bypassed existing
     methods inside the `N1` (`train_neg40`) existing test files where developers wrote a standalone `def test_*`;
   - Level B (Stage-2 Unselected `Top-8` Candidates): `Top-8` `M3/M4` gold FNs vs `Top-8` `Neg-40` & all distractors;
   - Level C (Existing-File Convention): Existing files edited via pure `M3/M4` vs existing files receiving only new `def test_*`.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import json
import math
from pathlib import Path
import re
import sys
import textwrap
from typing import Any
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, write_json
from .v52_loro_eval import DEFAULT_PHASE0_DIR, DEFAULT_TRAIN_LABELS, _write_csv
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
    load_cached_source_index_payload,
)
from .v52_structured_contract import V52_SINGLE_ARM

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence.source_index import PORTABLE_TEST_RE, dotted_expr  # type: ignore
from public_static_evidence.task_clues import extract_task_clues  # type: ignore

DEFAULT_B1_SCREEN = Path("/data2/wangzuohit/NLPU-experiments/multi-repo-screening-20261119-v1")
DEFAULT_B2_SCREEN = Path("/data2/wangzuohit/NLPU-experiments/new-repos-screening-allow-ci-unknown-20261127-v1")
DEFAULT_SCRAPY_SOURCES = Path("/data2/wangzuohit/NLPU-experiments/test-intention/scrapy-98pr-sdd-drift-audit-20261126-v1/sources.json")
DEFAULT_T13C_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-t13c-optionA-20261222-v1")
DEFAULT_OUT_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-train197-responsibility-analysis")

_ASSERT_CALL_PREFIXES: tuple[str, ...] = (
    "assert",
    "_assert",
    "check_",
    "_check_",
)
_CUSTOM_ASSERT_LEAVES: frozenset[str] = frozenset({
    "check",
    "fail",
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_not_called",
    "assert_any_call",
})
_EXPECT_CTX_LEAVES: frozenset[str] = frozenset({
    "raises",
    "warns",
    "deprecated_call",
    "assertRaises",
    "assertRaisesRegex",
    "assertRaisesMessage",
    "assertWarns",
    "assertWarnsRegex",
    "assertWarnsMessage",
    "assertNoLogs",
    "assertLogs",
    "assertNumQueries",
})
_EXPECTED_VAR_SUBSTRINGS: tuple[str, ...] = (
    "expect",
    "msg",
    "err",
    "warn",
    "target",
    "gold",
    "want",
)
_ISSUE_OR_TICKET_TEST_RE = re.compile(
    r"(?:^|_)(?:gh|issue|bug|ticket|pr|regr|regression)_?\d+|test_\d{3,}",
    re.IGNORECASE,
)
_SCENARIO_QUALIFIER_TOKENS: frozenset[str] = frozenset({
    "when", "with", "without", "if", "empty", "invalid", "missing", "none",
    "null", "error", "raises", "fail", "fails", "bad", "duplicate", "custom",
    "multiple", "nested", "override", "fallback", "warning", "deprecated",
})
_DEF_TEST_ADDED_RE = re.compile(r"^\+\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]*)\s*\(", re.M)


def _is_assertion_or_expectation_stmt(stmt: ast.stmt) -> bool:
    """Return True if `stmt` is an assertion, custom check, or exception/warning expectation check."""
    if isinstance(stmt, ast.Assert):
        return True
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
            if isinstance(item.context_expr, ast.Call):
                lf = dotted_expr(item.context_expr.func).rsplit(".", 1)[-1]
                if lf in _EXPECT_CTX_LEAVES or lf.startswith(_ASSERT_CALL_PREFIXES):
                    return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        lf = dotted_expr(stmt.value.func).rsplit(".", 1)[-1]
        if lf.startswith(_ASSERT_CALL_PREFIXES) or lf in _EXPECT_CTX_LEAVES or lf in _CUSTOM_ASSERT_LEAVES:
            return True
    return False


def _extract_fn_node(src: str) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    if not src or not src.strip():
        return None
    ded = textwrap.dedent(src).strip()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            mod = ast.parse(ded)
    except SyntaxError:
        return None
    for node in mod.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node
    return None


def _strip_type_annotations_from_args(args: ast.arguments) -> str:
    """Canonicalize function parameters ignoring PEP-484 type annotations."""
    parts: list[str] = []
    for a in [*args.posonlyargs, *args.args]:
        parts.append(a.arg)
    if args.vararg:
        parts.append(f"*{args.vararg.arg}")
    for a in args.kwonlyargs:
        parts.append(a.arg)
    if args.kwarg:
        parts.append(f"**{args.kwarg.arg}")
    defs = [ast.unparse(d) for d in args.defaults] + [ast.unparse(d) if d is not None else "None" for d in args.kw_defaults]
    return f"({','.join(parts)})|defs={','.join(defs)}"


def _parametrize_row_count(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, list[str]]:
    """Return `(total_static_param_rows, unparsed_non_param_decorators)`."""
    rows = 0
    other_decs: list[str] = []
    has_param = False
    for dec in fn.decorator_list:
        u = ast.unparse(dec)
        if "parametrize" in u.lower() or "data_provider" in u.lower():
            has_param = True
            if isinstance(dec, ast.Call) and len(dec.args) >= 2:
                seq = dec.args[1]
                if isinstance(seq, (ast.List, ast.Tuple, ast.Set)):
                    rows += len(seq.elts)
                else:
                    rows += 1
            else:
                rows += 1
        else:
            other_decs.append(u)
    return (rows if has_param else -1), other_decs


def _extract_case_container_sizes(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[int]:
    """Find literal list/tuple lengths used as `for ... in [...]` or `cases = [...]` containers."""
    sizes: list[int] = []
    for st in ast.walk(fn):
        if isinstance(st, ast.For) and isinstance(st.iter, (ast.List, ast.Tuple)) and len(st.iter.elts) >= 2:
            sizes.append(len(st.iter.elts))
        elif isinstance(st, ast.Assign) and isinstance(st.value, (ast.List, ast.Tuple)) and len(st.value.elts) >= 2:
            for tgt in st.targets:
                if isinstance(tgt, ast.Name) and any(
                    k in tgt.id.lower() for k in ("case", "input", "data", "item", "example", "param", "url", "val", "test", "file")
                ):
                    sizes.append(len(st.value.elts))
    return sizes


def _is_subsequence(small: list[str], big: list[str]) -> bool:
    """Return True if every element of `small` appears in `big` in the same relative order."""
    it = iter(big)
    return all(elem in it for elem in small)


def _extract_deep_leaf_profile(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[list[str], list[str], list[str], set[str], dict[str, list[str]]]:
    """Flatten compound blocks (`with`, `for`, `if`, `while`, `try`) into atomic leaf statements
    and record variable names referenced inside assertion/expectation checks.
    """
    all_u: list[str] = []
    ass_u: list[str] = []
    set_u: list[str] = []
    assert_ref_names: set[str] = set()
    assign_by_name: dict[str, list[str]] = {}

    def _collect_refs(node: ast.AST) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                assert_ref_names.add(sub.id)

    def _visit(stmts: list[ast.stmt], *, is_root: bool = False) -> None:
        for idx, s in enumerate(stmts):
            if is_root and idx == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                continue
            if _is_assertion_or_expectation_stmt(s):
                if isinstance(s, (ast.With, ast.AsyncWith)):
                    hdr = "with_expect " + ", ".join(ast.unparse(it) for it in s.items)
                    all_u.append(hdr)
                    ass_u.append(hdr)
                    for it in s.items:
                        _collect_refs(it)
                    _visit(list(s.body), is_root=False)
                else:
                    u = ast.unparse(s)
                    all_u.append(u)
                    ass_u.append(u)
                    _collect_refs(s)
            elif isinstance(s, (ast.With, ast.AsyncWith)):
                hdr = "with " + ", ".join(ast.unparse(it) for it in s.items)
                all_u.append(hdr)
                set_u.append(hdr)
                _visit(list(s.body), is_root=False)
            elif isinstance(s, (ast.For, ast.AsyncFor)):
                hdr = f"for {ast.unparse(s.target)} in {ast.unparse(s.iter)}"
                all_u.append(hdr)
                set_u.append(hdr)
                _visit(list(s.body), is_root=False)
                _visit(list(s.orelse), is_root=False)
            elif isinstance(s, ast.If):
                hdr = f"if {ast.unparse(s.test)}"
                all_u.append(hdr)
                set_u.append(hdr)
                _visit(list(s.body), is_root=False)
                _visit(list(s.orelse), is_root=False)
            elif isinstance(s, ast.While):
                hdr = f"while {ast.unparse(s.test)}"
                all_u.append(hdr)
                set_u.append(hdr)
                _visit(list(s.body), is_root=False)
                _visit(list(s.orelse), is_root=False)
            elif isinstance(s, ast.Try):
                all_u.append("try:")
                set_u.append("try:")
                _visit(list(s.body), is_root=False)
                for h in s.handlers:
                    _visit(list(h.body), is_root=False)
                _visit(list(s.orelse), is_root=False)
                _visit(list(s.finalbody), is_root=False)
            else:
                u = ast.unparse(s)
                all_u.append(u)
                set_u.append(u)
                if isinstance(s, ast.Assign):
                    vu = ast.unparse(s.value)
                    for tgt in s.targets:
                        if isinstance(tgt, ast.Name):
                            assign_by_name.setdefault(tgt.id, []).append(vu)

    _visit(list(fn.body), is_root=True)
    return all_u, ass_u, set_u, assert_ref_names, assign_by_name


def classify_modified_test_ast(old_src: str, new_src: str) -> dict[str, Any]:
    """Deterministically classify a modified existing test method `(old_src -> new_src)` into `M1 / M2 / M3 / M4`."""
    fn_old = _extract_fn_node(old_src)
    fn_new = _extract_fn_node(new_src)

    if fn_old is None or fn_new is None:
        old_lines = [ln.strip() for ln in (old_src or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        new_lines = [ln.strip() for ln in (new_src or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
        removed = [ln for ln in old_lines if ln not in set(new_lines)]
        if not removed:
            return {
                "mechanism": "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
                "sub_mechanism": "M4_line_pure_append",
                "old_assertions_preserved": True,
                "old_setup_preserved": True,
                "parse_mode": "line_fallback",
                "old_assert_count": sum(1 for x in old_lines if "assert" in x),
                "new_assert_count": sum(1 for x in new_lines if "assert" in x),
            }
        if any("assert" in ln or "raises(" in ln or "warns(" in ln for ln in removed):
            return {
                "mechanism": "M1_EXISTING_ASSERTION_CONFLICT",
                "sub_mechanism": "M1_line_assertion_changed",
                "old_assertions_preserved": False,
                "old_setup_preserved": False,
                "parse_mode": "line_fallback",
                "old_assert_count": sum(1 for x in old_lines if "assert" in x),
                "new_assert_count": sum(1 for x in new_lines if "assert" in x),
            }
        return {
            "mechanism": "M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION",
            "sub_mechanism": "M2a_call_signature_or_setup_migration",
            "old_assertions_preserved": True,
            "old_setup_preserved": False,
            "parse_mode": "line_fallback",
            "old_assert_count": sum(1 for x in old_lines if "assert" in x),
            "new_assert_count": sum(1 for x in new_lines if "assert" in x),
        }

    all_old, ass_old, set_old, ref_old, map_old = _extract_deep_leaf_profile(fn_old)
    all_new, ass_new, set_new, _ref_new, map_new = _extract_deep_leaf_profile(fn_new)

    p_rows_old, other_decs_old = _parametrize_row_count(fn_old)
    p_rows_new, other_decs_new = _parametrize_row_count(fn_new)
    decs_old_all = [ast.unparse(d) for d in fn_old.decorator_list]
    decs_new_all = [ast.unparse(d) for d in fn_new.decorator_list]

    same_async_kind = type(fn_old) is type(fn_new)
    sig_old_untyped = _strip_type_annotations_from_args(fn_old.args)
    sig_new_untyped = _strip_type_annotations_from_args(fn_new.args)
    sig_old_full = ast.unparse(fn_old.args) + ("->" + ast.unparse(fn_old.returns) if fn_old.returns else "")
    sig_new_full = ast.unparse(fn_new.args) + ("->" + ast.unparse(fn_new.returns) if fn_new.returns else "")

    old_assertions_preserved = _is_subsequence(ass_old, ass_new)
    old_setup_preserved = _is_subsequence(set_old, set_new)
    old_all_stmts_preserved = _is_subsequence(all_old, all_new)

    indirect_expect_conflict = False
    if old_assertions_preserved:
        for vname in ref_old:
            if any(k in vname.lower() for k in _EXPECTED_VAR_SUBSTRINGS):
                if vname in map_old and vname in map_new and map_old[vname] != map_new[vname]:
                    if not _is_subsequence(map_old[vname], map_new[vname]):
                        indirect_expect_conflict = True
                        break

    # 1. M1: Direct assertion/expectation modification OR indirect expected-value variable conflict
    if (not old_assertions_preserved) or indirect_expect_conflict:
        return {
            "mechanism": "M1_EXISTING_ASSERTION_CONFLICT",
            "sub_mechanism": (
                "M1b_indirect_expected_var_conflict"
                if (old_assertions_preserved and indirect_expect_conflict)
                else "M1a_direct_assertion_or_raises_conflict"
            ),
            "old_assertions_preserved": False,
            "old_setup_preserved": old_setup_preserved,
            "parse_mode": "ast_deep",
            "old_assert_count": len(ass_old),
            "new_assert_count": len(ass_new),
        }

    # 2. M3: Parametrize table or explicit literal case container extension while all old assertions hold
    c_sizes_old = _extract_case_container_sizes(fn_old)
    c_sizes_new = _extract_case_container_sizes(fn_new)
    param_grew = (p_rows_old >= 1 and p_rows_new > p_rows_old) or (p_rows_old == -1 and p_rows_new >= 2)
    case_container_grew = bool(c_sizes_new) and sum(c_sizes_new) > sum(c_sizes_old) and len(ass_new) >= len(ass_old)
    if same_async_kind and (param_grew or case_container_grew):
        return {
            "mechanism": "M3_PARAM_OR_CASE_TABLE_APPEND",
            "sub_mechanism": "M3a_parametrize_decorator_append" if param_grew else "M3b_literal_case_container_append",
            "old_assertions_preserved": True,
            "old_setup_preserved": old_setup_preserved,
            "parse_mode": "ast_deep",
            "old_assert_count": len(ass_old),
            "new_assert_count": len(ass_new),
        }

    # 3. M4a / M4b: 100% of old leaf statements preserved intact + new assertion or subcall+assertion stanza appended
    if (
        old_all_stmts_preserved
        and len(all_new) > len(all_old)
        and same_async_kind
        and sig_old_untyped == sig_new_untyped
        and other_decs_old == other_decs_new
    ):
        added_setup_cnt = len(set_new) - len(set_old)
        added_assert_cnt = len(ass_new) - len(ass_old)
        sub = (
            "M4a_same_call_postcondition_assert_append"
            if added_setup_cnt == 0 and added_assert_cnt > 0
            else "M4b_new_subcall_and_assert_stanza_append"
        )
        return {
            "mechanism": "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
            "sub_mechanism": sub,
            "old_assertions_preserved": True,
            "old_setup_preserved": True,
            "parse_mode": "ast_deep",
            "old_assert_count": len(ass_old),
            "new_assert_count": len(ass_new),
        }

    # 4. M4c: 100% of old assertions preserved + net new assertion(s) appended by instrumenting existing call
    if same_async_kind and sig_old_untyped == sig_new_untyped and len(ass_new) > len(ass_old):
        return {
            "mechanism": "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
            "sub_mechanism": "M4c_instrumented_call_postcondition_append",
            "old_assertions_preserved": True,
            "old_setup_preserved": old_setup_preserved,
            "parse_mode": "ast_deep",
            "old_assert_count": len(ass_old),
            "new_assert_count": len(ass_new),
        }

    # 5. M2: Existing assertions preserved, zero net new assertions, call / mock / setup / decorator / type migration
    if same_async_kind and all_old == all_new and decs_old_all == decs_new_all and sig_old_full != sig_new_full and sig_old_untyped == sig_new_untyped:
        sub_m2 = "M2d_type_annotation_only"
    elif same_async_kind and all_old == all_new and decs_old_all != decs_new_all:
        sub_m2 = "M2c_decorator_or_guard_update"
    else:
        diff_blob = "\n".join(set(set_old) ^ set(set_new)).lower()
        if any(k in diff_blob for k in ("mock", "monkeypatch", "patch")):
            sub_m2 = "M2b_mock_or_stub_migration"
        else:
            sub_m2 = "M2a_call_signature_or_setup_migration"

    return {
        "mechanism": "M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION",
        "sub_mechanism": sub_m2,
        "old_assertions_preserved": True,
        "old_setup_preserved": old_setup_preserved,
        "parse_mode": "ast_deep",
        "old_assert_count": len(ass_old),
        "new_assert_count": len(ass_new),
    }


def _auroc_mann_whitney(pos_vals: list[float], neg_vals: list[float]) -> float:
    """Exact deterministic AUROC (`P(X_pos > X_neg) + 0.5 * P(X_pos == X_neg)`) without external libraries."""
    if not pos_vals or not neg_vals:
        return 0.5
    all_pairs = [(v, 1) for v in pos_vals] + [(v, 0) for v in neg_vals]
    all_pairs.sort(key=lambda x: x[0])
    n = len(all_pairs)
    rank_sum_pos = 0.0
    i = 0
    while i < n:
        j = i + 1
        while j < n and all_pairs[j][0] == all_pairs[i][0]:
            j += 1
        avg_rank = 0.5 * ((i + 1) + j)
        pos_in_tie = sum(1 for k in range(i, j) if all_pairs[k][1] == 1)
        rank_sum_pos += pos_in_tie * avg_rank
        i = j
    n1 = len(pos_vals)
    n0 = len(neg_vals)
    u1 = rank_sum_pos - n1 * (n1 + 1) / 2.0
    return round(u1 / (n1 * n0), 4)


def _odds_ratio_binary(pos_flags: list[int], neg_flags: list[int]) -> float:
    """Haldane-Anscombe (+0.5) smoothed odds ratio for binary indicator."""
    a = sum(1 for x in pos_flags if x) + 0.5
    b = sum(1 for x in pos_flags if not x) + 0.5
    c = sum(1 for x in neg_flags if x) + 0.5
    d = sum(1 for x in neg_flags if not x) + 0.5
    return round((a * d) / (b * c), 3)


def _analyze_method_name_granularity(method_leaf: str, called_leaves: list[str]) -> dict[str, Any]:
    """Pre-PR H2 feature: distinguish coarse API-umbrella test names (`test_earliest`, `test_is_netmask`)
    from fine-grained scenario/ticket-locked test names (`test_serve_raises_404_when_missing`, `test_gh12345`).
    """
    stem = method_leaf[5:] if method_leaf.lower().startswith("test_") else method_leaf
    toks = [t.lower() for t in stem.split("_") if t]
    is_issue_named = bool(_ISSUE_OR_TICKET_TEST_RE.search(method_leaf))
    has_scenario_qual = any(t in _SCENARIO_QUALIFIER_TOKENS for t in toks)
    called_low = {c.lower().lstrip("_") for c in called_leaves if c}
    stem_low = stem.lower().lstrip("_")
    exact_callee_name_match = (stem_low in called_low) or any(
        stem_low == c or (len(toks) <= 2 and c == "_".join(toks))
        for c in called_low
    )
    is_api_umbrella = bool(
        (not is_issue_named)
        and (not has_scenario_qual)
        and (len(toks) <= 3 or exact_callee_name_match)
    )
    return {
        "name_token_count": len(toks),
        "is_issue_or_ticket_named": int(is_issue_named),
        "has_scenario_qualifier": int(has_scenario_qual),
        "exact_callee_umbrella_match": int(exact_callee_name_match),
        "is_api_umbrella_name": int(is_api_umbrella),
    }


def _compute_file_convention_profile(file_tests: list[dict[str, Any]]) -> dict[str, float]:
    """Pre-PR H6 feature: local maintenance convention of a test file computed strictly from `base` `all_tests`."""
    if not file_tests:
        return {
            "file_test_count": 0.0,
            "file_issue_named_ratio": 0.0,
            "file_umbrella_named_ratio": 0.0,
            "file_exact_callee_named_ratio": 0.0,
            "file_class_method_ratio": 0.0,
            "file_parametrize_ratio": 0.0,
            "file_mean_lines_per_test": 0.0,
        }
    n = len(file_tests)
    issue_cnt = 0
    umb_cnt = 0
    exact_cnt = 0
    cls_cnt = 0
    param_cnt = 0
    lines_sum = 0
    for t in file_tests:
        tname = str(t.get("leaf") or t.get("name") or str(t.get("test_id") or "").rsplit("::", 1)[-1].rsplit(".", 1)[-1])
        ng = _analyze_method_name_granularity(tname, list(t.get("called_leaves") or []))
        issue_cnt += ng["is_issue_or_ticket_named"]
        umb_cnt += ng["is_api_umbrella_name"]
        exact_cnt += ng["exact_callee_umbrella_match"]
        if t.get("class_name"):
            cls_cnt += 1
        if any("parametrize" in str(d).lower() or "data_provider" in str(d).lower() for d in (t.get("decorators") or [])):
            param_cnt += 1
        span = max(1, int(t.get("end_lineno") or 1) - int(t.get("lineno") or 1) + 1)
        lines_sum += span
    return {
        "file_test_count": float(n),
        "file_issue_named_ratio": round(issue_cnt / n, 4),
        "file_umbrella_named_ratio": round(umb_cnt / n, 4),
        "file_exact_callee_named_ratio": round(exact_cnt / n, 4),
        "file_class_method_ratio": round(cls_cnt / n, 4),
        "file_parametrize_ratio": round(param_cnt / n, 4),
        "file_mean_lines_per_test": round(lines_sum / n, 2),
    }


def run_train197_responsibility_reverse_analysis(
    *,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    train_labels_json: Path = DEFAULT_TRAIN_LABELS,
    b1_screen_dir: Path = DEFAULT_B1_SCREEN,
    b2_screen_dir: Path = DEFAULT_B2_SCREEN,
    scrapy_sources_json: Path = DEFAULT_SCRAPY_SOURCES,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    phase0_dir: Path = DEFAULT_PHASE0_DIR,
    sealed_t10b_dir: Path = DEFAULT_SEALED_DIR,
    t13c_root: Path = DEFAULT_T13C_ROOT,
    output_dir: Path = DEFAULT_OUT_DIR,
) -> dict[str, Any]:
    """Execute complete zero-call Train-197 verification responsibility allocation reverse analysis."""
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Strictly enumerate ONLY Train-197 tasks (157 train_pos + 40 train_neg)
    ds_s1 = stage1_root / "deepseek-flash"
    train_pos_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train157__A_stage1/plan.json")["targets"]}
    train_neg_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train_neg40__A_stage1/plan.json")["targets"]}
    if len(train_pos_targets) != 157 or len(train_neg_targets) != 40:
        raise RuntimeError(f"Expected 157 + 40 Train-197 tasks, got {len(train_pos_targets)} + {len(train_neg_targets)}")
    strict_train197_ids = frozenset(train_pos_targets.keys()) | frozenset(train_neg_targets.keys())

    raw_lbl = read_json(train_labels_json)
    labels_all = raw_lbl.get("labels", raw_lbl)
    gold_by_tid: dict[str, set[str]] = {
        tid: set(labels_all[tid]["gold_testcases"] if isinstance(labels_all[tid], dict) else labels_all[tid])
        for tid in train_pos_targets
    }
    for tid in train_neg_targets:
        gold_by_tid[tid] = set()

    scrapy_cases = {
        f"scrapy__scrapy__pr{c['pr']}": c
        for c in (read_json(scrapy_sources_json).get("cases") or [])
        if f"scrapy__scrapy__pr{c['pr']}" in strict_train197_ids
    }

    def _load_pr_record(tid: str) -> dict[str, Any]:
        assert tid in strict_train197_ids, f"Refusing non-Train-197 task {tid}"
        if tid in scrapy_cases:
            return {"source_kind": "scrapy_sources", "doc": scrapy_cases[tid]}
        repo_slug, pr_num = tid.rsplit("__pr", 1)
        for root in (b1_screen_dir, b2_screen_dir):
            f = root / repo_slug / f"method-records/pr-{pr_num}.json"
            if f.is_file():
                return {"source_kind": "method_records", "doc": read_json(f)}
        raise FileNotFoundError(f"Missing PR method-record for Train-197 task {tid}")

    # 2. Classify all 1,036 gold modified methods (M1/M2/M3/M4) & PR-level standalone new-test additions
    gold_method_mech: dict[tuple[str, str], dict[str, Any]] = {}
    pr_allocation_rows: list[dict[str, Any]] = []
    mech_counts_global: Counter[str] = Counter()
    submech_counts_global: Counter[str] = Counter()
    pr_mech_prevalence: Counter[str] = Counter()
    pr_mode_counts: Counter[str] = Counter()

    existing_file_choices: list[dict[str, Any]] = []
    n1_neg40_existing_files_by_tid: dict[str, set[str]] = defaultdict(set)

    for tid in sorted(strict_train197_ids):
        is_neg = tid in train_neg_targets
        tmeta = train_neg_targets[tid] if is_neg else train_pos_targets[tid]
        ws = Path(tmeta["task_dir"]) / "workspace"
        doc = _load_pr_record(tid)["doc"]
        g_set = gold_by_tid[tid]

        tc_list = doc.get("test_changes") or []
        tc_by_id: dict[str, dict[str, Any]] = {}
        added_py_tests: list[tuple[str, str]] = []
        for tc in tc_list:
            cid = str(tc.get("node_id") or tc.get("id") or "")
            ctype = str(tc.get("change_type") or "")
            if ctype == "modified" and cid:
                tc_by_id[cid] = tc
            elif ctype == "added":
                fp = str(tc.get("file") or (cid.split("::", 1)[0] if "::" in cid else ""))
                added_py_tests.append((fp, cid))

        changed_files = doc.get("changed_files") or []
        added_test_files_new: list[str] = []
        added_funcs_in_existing_py_test: list[tuple[str, str]] = []
        added_nonpy_test_files: list[str] = []

        for cf in changed_files:
            fn = str(cf.get("filename") or "")
            st = str(cf.get("status") or "")
            patch = str(cf.get("patch") or "")
            is_py_test = fn.endswith(".py") and bool(PORTABLE_TEST_RE.search(fn))
            is_nonpy_test = (not fn.endswith(".py")) and ("test" in fn.lower())
            base_exists = (ws / fn).is_file()

            if is_py_test:
                if st == "added" or not base_exists:
                    added_test_files_new.append(fn)
                else:
                    for m_def in _DEF_TEST_ADDED_RE.finditer(patch):
                        added_funcs_in_existing_py_test.append((fn, m_def.group(1)))
            elif is_nonpy_test and (st == "added" or not base_exists or "+" in patch):
                added_nonpy_test_files.append(fn)

        for fp, cid in added_py_tests:
            if fp and (ws / fp).is_file():
                if not any(x[0] == fp for x in added_funcs_in_existing_py_test):
                    added_funcs_in_existing_py_test.append((fp, cid))
            elif fp and fp not in added_test_files_new:
                added_test_files_new.append(fp)

        pr_mechs: Counter[str] = Counter()
        files_with_m34: set[str] = set()
        files_with_m12: set[str] = set()
        for gid in sorted(g_set):
            tc = tc_by_id.get(gid)
            if tc is None:
                g_leaf = gid.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
                g_file = gid.split("::", 1)[0]
                for cand_id, cand_tc in tc_by_id.items():
                    if cand_id.split("::", 1)[0] == g_file and cand_id.endswith(g_leaf):
                        tc = cand_tc
                        break
            if tc is not None:
                old_s = str(tc.get("old_test") or "")
                new_s = str(tc.get("gold_test") or tc.get("new_test") or "")
                cls_res = classify_modified_test_ast(old_s, new_s)
            else:
                cls_res = {
                    "mechanism": "M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION",
                    "sub_mechanism": "M2_mro_or_unindexed_fallback",
                    "old_assertions_preserved": True,
                    "old_setup_preserved": False,
                    "parse_mode": "unindexed",
                    "old_assert_count": 0,
                    "new_assert_count": 0,
                }
            mcode = cls_res["mechanism"]
            gold_method_mech[(tid, gid)] = cls_res
            pr_mechs[mcode] += 1
            mech_counts_global[mcode] += 1
            submech_counts_global[cls_res["sub_mechanism"]] += 1
            fp_g = gid.split("::", 1)[0]
            if mcode in ("M3_PARAM_OR_CASE_TABLE_APPEND", "M4_INPLACE_ASSERTION_OR_STANZA_APPEND"):
                files_with_m34.add(fp_g)
            else:
                files_with_m12.add(fp_g)

        for mk in pr_mechs:
            if pr_mechs[mk] > 0:
                pr_mech_prevalence[mk] += 1
        if (
            pr_mechs["M3_PARAM_OR_CASE_TABLE_APPEND"]
            + pr_mechs["M4_INPLACE_ASSERTION_OR_STANZA_APPEND"]
        ) > 0:
            pr_mech_prevalence["ANY_NONBREAKING_M3_OR_M4"] += 1

        has_any_added = bool(added_test_files_new or added_funcs_in_existing_py_test or added_nonpy_test_files)
        n_m12 = pr_mechs["M1_EXISTING_ASSERTION_CONFLICT"] + pr_mechs["M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION"]
        n_m34 = pr_mechs["M3_PARAM_OR_CASE_TABLE_APPEND"] + pr_mechs["M4_INPLACE_ASSERTION_OR_STANZA_APPEND"]

        if is_neg:
            if added_funcs_in_existing_py_test:
                pr_mode = "N1_STANDALONE_NEW_FUNC_IN_EXISTING_FILE"
                for fp_n1, _ in added_funcs_in_existing_py_test:
                    if (ws / fp_n1).is_file():
                        n1_neg40_existing_files_by_tid[tid].add(fp_n1)
            elif added_test_files_new or added_nonpy_test_files:
                pr_mode = "N2_STANDALONE_NEW_TEST_FILE_OR_NONPY"
            else:
                pr_mode = "N3_NO_NEW_TEST_OR_HELPER_ONLY"
        elif len(g_set) == 0:
            pr_mode = "Z0_ZERO_TARGET_POS"
        else:
            if not has_any_added:
                pr_mode = "P1_INPLACE_ONLY_NONBREAKING_M34" if (n_m12 == 0 and n_m34 > 0) else (
                    "P2_INPLACE_ONLY_BREAKING_OR_MIXED"
                )
            else:
                pr_mode = "P3_HYBRID_NONBREAKING_M34_PLUS_NEW" if (n_m12 == 0 and n_m34 > 0) else (
                    "P4_HYBRID_BREAKING_PLUS_NEW"
                )
        pr_mode_counts[pr_mode] += 1

        added_existing_files = {fp for fp, _ in added_funcs_in_existing_py_test if (ws / fp).is_file()}
        for fp_34 in sorted(files_with_m34 - files_with_m12 - added_existing_files):
            existing_file_choices.append({"task_id": tid, "dataset": "train_pos157", "rel_path": fp_34, "chose_inplace_m34": 1})
        for fp_new in sorted(added_existing_files - files_with_m34 - files_with_m12):
            existing_file_choices.append({"task_id": tid, "dataset": ("train_neg40" if is_neg else "train_pos157"), "rel_path": fp_new, "chose_inplace_m34": 0})

        pr_allocation_rows.append({
            "task_id": tid,
            "repo": tid.split("__pr")[0].replace("__", "/"),
            "dataset": ("train_neg40" if is_neg else "train_pos157"),
            "pr_allocation_mode": pr_mode,
            "gold_modified_count": len(g_set),
            "m1_assertion_conflict": pr_mechs["M1_EXISTING_ASSERTION_CONFLICT"],
            "m2_call_mock_migration": pr_mechs["M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION"],
            "m3_param_case_append": pr_mechs["M3_PARAM_OR_CASE_TABLE_APPEND"],
            "m4_inplace_assert_append": pr_mechs["M4_INPLACE_ASSERTION_OR_STANZA_APPEND"],
            "all_gold_nonbreaking_m34": int(len(g_set) > 0 and n_m12 == 0 and n_m34 > 0),
            "has_any_nonbreaking_m34": int(n_m34 > 0),
            "added_funcs_in_existing_file": len(added_funcs_in_existing_py_test),
            "added_new_py_test_files": len(set(added_test_files_new)),
            "added_nonpy_test_files": len(set(added_nonpy_test_files)),
        })

    # 3. Full-denominator (1,036 / 1,036) Stage-1 -> D-Pool -> Top-8 -> Stage-2 Funnel
    models = ("deepseek-flash", "glm-5-3-flash")
    man_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in strict_train197_ids and o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                    man_by_mt[(str(o["model"]), str(o["task_id"]))] = o

    d_feats_by_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in strict_train197_ids:
                    d_feats_by_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                    if o.get("tree_sha256"):
                        tree_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

    t10b_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    t13c_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in models:
        with (sealed_t10b_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if o["task_id"] in strict_train197_ids:
                        t10b_by_mt[(m, o["task_id"])] = o
        t13c_f = t13c_root / f"runs/{m}/v52-runs.jsonl"
        if t13c_f.is_file():
            with t13c_f.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        o = json.loads(ln)
                        if o["task_id"] in strict_train197_ids:
                            t13c_by_mt[(m, o["task_id"])] = o

    funnel_rows: list[dict[str, Any]] = []
    rejected_top8_m34_cases: list[dict[str, Any]] = []
    mech_order = (
        "M1_EXISTING_ASSERTION_CONFLICT",
        "M2_CALL_SIGNATURE_MOCK_OR_SETUP_MIGRATION",
        "M3_PARAM_OR_CASE_TABLE_APPEND",
        "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
        "GROUP_BREAKING_M1_M2",
        "GROUP_NONBREAKING_INPLACE_M3_M4",
    )

    for m in models:
        agg: dict[str, Counter[str]] = defaultdict(Counter)
        for tid in sorted(train_pos_targets.keys()):
            g_set = gold_by_tid[tid]
            if not g_set:
                continue
            t10 = t10b_by_mt.get((m, tid))
            p0_s = set(t10.get("canonical_p0") or []) if t10 else set()
            d_pool = set(d_feats_by_mt[(m, tid)].keys())
            top8 = set((man_by_mt.get((m, tid)) or {}).get("displayed_candidate_ids") or [])

            p_r = set(t10["arms"]["R"]["p1"]) if t10 else set()
            p_s = set(t10["arms"]["S"]["p1"]) if t10 else set()
            p_repo = set(t10["arms"]["S+Repo"]["p1"]) if t10 else set()
            p_cs = set(t10["arms"]["S+Repo+CS"]["p1"]) if t10 else set()
            has_t13c = (m, tid) in t13c_by_mt
            p_t13c = set(t13c_by_mt[(m, tid)]["arms"][V52_SINGLE_ARM]["p1"]) if has_t13c else None

            for gid in sorted(g_set):
                mc = gold_method_mech[(tid, gid)]["mechanism"]
                grp = "GROUP_NONBREAKING_INPLACE_M3_M4" if mc in (
                    "M3_PARAM_OR_CASE_TABLE_APPEND",
                    "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
                ) else "GROUP_BREAKING_M1_M2"

                in_p0 = gid in p0_s
                in_d = gid in d_pool
                in_top8 = gid in top8

                for bucket in (mc, grp):
                    c = agg[bucket]
                    c["gold_total"] += 1
                    if in_p0:
                        c["p0_hit"] += 1
                    else:
                        c["stage1_fn"] += 1
                        if in_d:
                            c["fn_in_d_pool"] += 1
                        if in_top8:
                            c["fn_in_top8"] += 1
                            c["top8_rec_R"] += int(gid in p_r)
                            c["top8_rec_S"] += int(gid in p_s)
                            c["top8_rec_S_Repo"] += int(gid in p_repo)
                            c["top8_rec_S_Repo_CS"] += int(gid in p_cs)
                            c["top8_rec_any_static"] += int(gid in (p_s | p_repo | p_cs))
                            if has_t13c and p_t13c is not None:
                                c["fn_in_top8_t13c_woken"] += 1
                                c["top8_rec_T13c"] += int(gid in p_t13c)

                if (not in_p0) and in_top8 and grp == "GROUP_NONBREAKING_INPLACE_M3_M4":
                    rec_any = gid in (p_s | p_repo | p_cs)
                    if not rec_any:
                        rejected_top8_m34_cases.append({
                            "model": m,
                            "task_id": tid,
                            "test_id": gid,
                            "mechanism": mc,
                            "sub_mechanism": gold_method_mech[(tid, gid)]["sub_mechanism"],
                            "has_p0_in_same_file": int(any(p.split("::", 1)[0] == gid.split("::", 1)[0] for p in p0_s)),
                            "p0_size": len(p0_s),
                            "s_repo_notes": str(t10["arms"]["S+Repo"].get("notes") or "")[:240] if t10 else "",
                            "t13c_notes": (
                                str(t13c_by_mt[(m, tid)]["arms"][V52_SINGLE_ARM].get("notes") or "")[:240]
                                if has_t13c else ""
                            ),
                        })

        for b in mech_order:
            c = agg[b]
            gt = max(1, c["gold_total"])
            fn = max(1, c["stage1_fn"])
            t8 = c["fn_in_top8"]
            t8_denom = max(1, t8)
            t8_t13 = max(1, c["fn_in_top8_t13c_woken"])
            funnel_rows.append({
                "model": m,
                "mechanism_bucket": b,
                "gold_total": c["gold_total"],
                "p0_hit": c["p0_hit"],
                "p0_recall_pct": round(100.0 * c["p0_hit"] / gt, 2),
                "stage1_fn": c["stage1_fn"],
                "fn_in_d_pool": c["fn_in_d_pool"],
                "fn_d_recall_pct": round(100.0 * c["fn_in_d_pool"] / fn, 2) if c["stage1_fn"] else 0.0,
                "fn_in_top8": t8,
                "fn_top8_display_pct": round(100.0 * t8 / fn, 2) if c["stage1_fn"] else 0.0,
                "conv_given_top8_R_pct": round(100.0 * c["top8_rec_R"] / t8_denom, 2) if t8 else 0.0,
                "conv_given_top8_S_pct": round(100.0 * c["top8_rec_S"] / t8_denom, 2) if t8 else 0.0,
                "conv_given_top8_S_Repo_pct": round(100.0 * c["top8_rec_S_Repo"] / t8_denom, 2) if t8 else 0.0,
                "conv_given_top8_S_Repo_CS_pct": round(100.0 * c["top8_rec_S_Repo_CS"] / t8_denom, 2) if t8 else 0.0,
                "conv_given_top8_any_static_pct": round(100.0 * c["top8_rec_any_static"] / t8_denom, 2) if t8 else 0.0,
                "rejected_despite_top8_all_static_pct": round(100.0 * (t8 - c["top8_rec_any_static"]) / t8_denom, 2) if t8 else 0.0,
                "fn_in_top8_t13c_woken": c["fn_in_top8_t13c_woken"],
                "conv_given_top8_T13c_pct": round(100.0 * c["top8_rec_T13c"] / t8_t13, 2) if c["fn_in_top8_t13c_woken"] else 0.0,
            })

    # 4. Three-Level Pre-PR Base-AST Discriminator Evaluation (`H1-H7`)
    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh) if r["task_id"] in strict_train197_ids}

    top8_cand_records: list[dict[str, Any]] = []
    within_file_method_records: list[dict[str, Any]] = []
    file_choice_feature_rows: list[dict[str, Any]] = []
    file_choices_by_tid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for fc in existing_file_choices:
        file_choices_by_tid[fc["task_id"]].append(fc)

    for tid in sorted(strict_train197_ids):
        is_neg = tid in train_neg_targets
        tmeta = train_neg_targets[tid] if is_neg else train_pos_targets[tid]
        tdir = Path(tmeta["task_dir"])
        ws = tdir / "workspace"
        task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        clues = extract_task_clues(task_md)
        pr_syms_low = {
            str(x["symbol"]).lower().rsplit(".", 1)[-1]
            for x in (clues.explicit_symbols or [])
            if len(str(x.get("symbol") or "")) >= 3
        }

        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_by_tid.get(tid, ""),
            workspace_dir=ws,
            cache_dir=source_index_cache_dir,
        )
        all_tests = s_idx.get("all_tests") or []
        tests_by_id: dict[str, dict[str, Any]] = {}
        tests_by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
        local_callee_fanin: dict[str, Counter[str]] = defaultdict(Counter)

        for t in all_tests:
            cid_t = str(t.get("test_id") or "")
            if not cid_t:
                continue
            rel_p = str(t.get("rel_path") or cid_t.split("::", 1)[0])
            tests_by_id[cid_t] = t
            tests_by_file[rel_p].append(t)
            for cl in {str(x).lower() for x in (t.get("called_leaves") or [])}:
                local_callee_fanin[rel_p][cl] += 1

        global_fanin = {k: len(v) for k, v in (s_idx.get("tests_by_called_leaf_lower") or {}).items()}
        prod_by_leaf = s_idx.get("prod_by_leaf_lower") or {}

        def _pure_base_method_features(cid: str, t_ast: dict[str, Any], rel_p: str) -> dict[str, Any]:
            ftests = tests_by_file.get(rel_p) or []
            fprof = _compute_file_convention_profile(ftests)
            m_leaf = str(t_ast.get("leaf") or cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1])
            called_lvs = [str(x) for x in (t_ast.get("called_leaves") or [])]
            called_low = {c.lower() for c in called_lvs}
            prod_callees = [lf for lf in called_low if lf in prod_by_leaf and global_fanin.get(lf, 0) > 0]

            calls_pr_anchor = int(bool(called_low & pr_syms_low))
            pr_matched_callees = [lf for lf in prod_callees if lf in pr_syms_low]
            active_callees = pr_matched_callees if pr_matched_callees else prod_callees
            min_local_fanin = min((local_callee_fanin[rel_p][c] for c in active_callees), default=99)
            min_global_fanin = min((global_fanin[c] for c in active_callees), default=999)

            ng = _analyze_method_name_granularity(m_leaf, called_lvs)
            other_leaves = [str(ot.get("leaf") or "") for ot in ftests if str(ot.get("test_id") or "") != cid]
            stem_toks = [x for x in (m_leaf[5:] if m_leaf.startswith("test_") else m_leaf).split("_") if x]
            first1_pref = f"test_{stem_toks[0]}_" if stem_toks else f"{m_leaf}_"
            same_1tok_siblings = sum(1 for ol in other_leaves if ol.startswith(first1_pref) or ol == first1_pref[:-1])

            decs_low = [str(d).lower() for d in (t_ast.get("decorators") or [])]
            has_param_dec = int(any("parametrize" in d or "data_provider" in d for d in decs_low))
            is_func_pytest = int(not bool(t_ast.get("class_name")))
            span_lines = max(1, int(t_ast.get("end_lineno") or 1) - int(t_ast.get("lineno") or 1) + 1)

            return {
                "calls_pr_explicit_symbol": calls_pr_anchor,
                "local_exclusive_caller_le2": int(min_local_fanin <= 2),
                "global_monopoly_caller_le5": int(min_global_fanin <= 5),
                "inv_local_fanin": round(1.0 / (1.0 + min(min_local_fanin, 50)), 4) if active_callees else 0.0,
                "is_api_umbrella_name": ng["is_api_umbrella_name"],
                "exact_callee_name_match": ng["exact_callee_umbrella_match"],
                "is_issue_or_ticket_named": ng["is_issue_or_ticket_named"],
                "low_prefix_siblings_le2": int(same_1tok_siblings <= 2),
                "has_parametrize_decorator": has_param_dec,
                "is_functional_pytest": is_func_pytest,
                "method_span_lines": span_lines,
                "file_parametrize_ratio": fprof["file_parametrize_ratio"],
                "file_class_method_ratio": fprof["file_class_method_ratio"],
                "file_umbrella_named_ratio": fprof["file_umbrella_named_ratio"],
            }

        # Level C: Same-existing-file convention features
        for fc in file_choices_by_tid.get(tid, []):
            fprof = _compute_file_convention_profile(tests_by_file.get(fc["rel_path"]) or [])
            file_choice_feature_rows.append({**fc, **fprof})

        # Level A: All 63 M3/M4 gold in-place methods vs bypassed existing methods in N1 (`train_neg40`) existing files
        g_set = gold_by_tid[tid]
        if not is_neg:
            for gid in sorted(g_set):
                if gold_method_mech[(tid, gid)]["mechanism"] in (
                    "M3_PARAM_OR_CASE_TABLE_APPEND",
                    "M4_INPLACE_ASSERTION_OR_STANZA_APPEND",
                ):
                    t_ast = tests_by_id.get(gid) or {}
                    rel_p = gid.split("::", 1)[0]
                    within_file_method_records.append({
                        "task_id": tid,
                        "test_id": gid,
                        "allocated_inplace_m34": 1,
                        **_pure_base_method_features(gid, t_ast, rel_p),
                    })
        else:
            for rel_p in sorted(n1_neg40_existing_files_by_tid.get(tid, set())):
                for t_ast in tests_by_file.get(rel_p) or []:
                    cid_b = str(t_ast.get("test_id") or "")
                    if cid_b:
                        within_file_method_records.append({
                            "task_id": tid,
                            "test_id": cid_b,
                            "allocated_inplace_m34": 0,
                            **_pure_base_method_features(cid_b, t_ast, rel_p),
                        })

        # Level B: Stage-2 Unselected Top-8 (`V \ P0`) candidate responsibility-allocation features (`H1-H7`)
        for m in models:
            if (m, tid) not in man_by_mt or (m, tid) not in t10b_by_mt or (m, tid) not in inf_by_mt:
                continue
            p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
            disp_ids = list(man_by_mt[(m, tid)].get("displayed_candidate_ids") or [])
            d_map = d_feats_by_mt[(m, tid)]
            feat_pr = inf_by_mt[(m, tid)]

            for cid in disp_ids:
                if cid in p0_s:
                    continue
                d_row = d_map.get(cid) or {}
                t_ast = tests_by_id.get(cid) or {}
                rel_p = cid.split("::", 1)[0]
                base_f = _pure_base_method_features(cid, t_ast, rel_p)

                cto = str(d_row.get("a_case_table_owner") or "unknown")
                h3_is_param_or_case_list = int(
                    cto in ("parametrize_table", "explicit_case_list", "input_loop")
                    or base_f["has_parametrize_decorator"] == 1
                )
                h3_extensible_container = int(
                    h3_is_param_or_case_list
                    or bool(d_row.get("b_multi_callsite_mix"))
                    or cto == "repeated_assertions"
                )
                tcm = str(d_row.get("a_target_call_match") or "none")
                h4_exact_prod_binding = int(tcm == "exact_prod_binding")
                h4_bound_target_call = int(tcm in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded"))
                h7_colocated_with_p0_file = int(any(p.split("::", 1)[0] == rel_p for p in p0_s))
                cls_prefix = cid.rsplit(".", 1)[0] if ("." in cid.split("::", 1)[-1]) else ""
                h7_colocated_with_p0_class = int(bool(cls_prefix) and any(p.startswith(cls_prefix + ".") for p in p0_s))
                h5_new_behavior_clue = int(int(float(feat_pr["clue_new_feature_lex_flag"])) == 1)

                # Interpretable Pre-PR Verification Responsibility Allocation Score (`R_alloc`)
                r_alloc_score = round(
                    1.40 * h7_colocated_with_p0_file
                    + 1.15 * h4_exact_prod_binding
                    + 0.85 * (h4_bound_target_call * (1 - h4_exact_prod_binding))
                    + 0.80 * h3_extensible_container
                    + 0.55 * h3_is_param_or_case_list
                    + 0.50 * base_f["calls_pr_explicit_symbol"]
                    + 0.40 * base_f["exact_callee_name_match"]
                    - 0.80 * base_f["is_issue_or_ticket_named"],
                    4,
                )

                if is_neg:
                    role = "DISTRACTOR_NEG40"
                elif cid in g_set:
                    mc = gold_method_mech[(tid, cid)]["mechanism"]
                    role = (
                        "GOLD_FN_M34_NONBREAKING"
                        if mc in ("M3_PARAM_OR_CASE_TABLE_APPEND", "M4_INPLACE_ASSERTION_OR_STANZA_APPEND")
                        else "GOLD_FN_M12_BREAKING"
                    )
                else:
                    role = "DISTRACTOR_POS156"

                top8_cand_records.append({
                    "model": m,
                    "task_id": tid,
                    "test_id": cid,
                    "role": role,
                    "h7_colocated_with_p0_file": h7_colocated_with_p0_file,
                    "h7_colocated_with_p0_class": h7_colocated_with_p0_class,
                    "h4_exact_prod_binding": h4_exact_prod_binding,
                    "h4_bound_target_call": h4_bound_target_call,
                    "h3_is_param_or_case_list": h3_is_param_or_case_list,
                    "h3_extensible_container": h3_extensible_container,
                    "h1_calls_pr_explicit_symbol": base_f["calls_pr_explicit_symbol"],
                    "h1_global_monopoly_le5": base_f["global_monopoly_caller_le5"],
                    "h2_is_api_umbrella_name": base_f["is_api_umbrella_name"],
                    "h2_exact_callee_name_match": base_f["exact_callee_name_match"],
                    "h2_low_prefix_siblings_le2": base_f["low_prefix_siblings_le2"],
                    "h5_new_behavior_clue": h5_new_behavior_clue,
                    "h6_file_parametrize_ratio": base_f["file_parametrize_ratio"],
                    "h6_file_class_method_ratio": base_f["file_class_method_ratio"],
                    "r_alloc_score": r_alloc_score,
                })

    # 5. Summarize statistical discriminators across all three levels
    # Level A: Within-Existing-File Method Allocation (63 M3/M4 gold methods vs N1 bypassed methods)
    wf_pos = [r for r in within_file_method_records if r["allocated_inplace_m34"] == 1]
    wf_neg = [r for r in within_file_method_records if r["allocated_inplace_m34"] == 0]
    within_file_disc_rows: list[dict[str, Any]] = []
    for key, is_bin in (
        ("calls_pr_explicit_symbol", True),
        ("exact_callee_name_match", True),
        ("is_api_umbrella_name", True),
        ("low_prefix_siblings_le2", True),
        ("local_exclusive_caller_le2", True),
        ("global_monopoly_caller_le5", True),
        ("inv_local_fanin", False),
        ("has_parametrize_decorator", True),
        ("is_functional_pytest", True),
        ("file_parametrize_ratio", False),
        ("file_class_method_ratio", False),
        ("file_umbrella_named_ratio", False),
        ("method_span_lines", False),
    ):
        vp = [float(r[key]) for r in wf_pos]
        vn = [float(r[key]) for r in wf_neg]
        within_file_disc_rows.append({
            "feature": key,
            "n_m34_gold_methods": len(vp),
            "n_n1_bypassed_existing_methods": len(vn),
            "mean_m34_gold": round(sum(vp) / max(1, len(vp)), 4),
            "mean_n1_bypassed": round(sum(vn) / max(1, len(vn)), 4),
            "auroc_m34_vs_n1_bypassed": _auroc_mann_whitney(vp, vn),
            "odds_ratio_m34_vs_n1_bypassed": (
                _odds_ratio_binary([int(x) for x in vp], [int(x) for x in vn]) if is_bin else ""
            ),
        })

    # Level B: Stage-2 Unselected Top-8 Candidates
    m34_rows = [r for r in top8_cand_records if r["role"] == "GOLD_FN_M34_NONBREAKING"]
    m12_rows = [r for r in top8_cand_records if r["role"] == "GOLD_FN_M12_BREAKING"]
    neg_dist_rows = [r for r in top8_cand_records if r["role"] == "DISTRACTOR_NEG40"]
    all_dist_rows = [r for r in top8_cand_records if r["role"] in ("DISTRACTOR_POS156", "DISTRACTOR_NEG40")]

    top8_specs = [
        ("H7_colocated_with_P0_same_file", "h7_colocated_with_p0_file", True),
        ("H7_colocated_with_P0_same_class", "h7_colocated_with_p0_class", True),
        ("H4_exact_prod_target_binding", "h4_exact_prod_binding", True),
        ("H4_bound_target_call_any", "h4_bound_target_call", True),
        ("H3_extensible_container_any", "h3_extensible_container", True),
        ("H3_param_or_case_table", "h3_is_param_or_case_list", True),
        ("H1_calls_PR_explicit_symbol", "h1_calls_pr_explicit_symbol", True),
        ("H1_global_monopoly_fanin_le5", "h1_global_monopoly_le5", True),
        ("H2_exact_callee_name_match", "h2_exact_callee_name_match", True),
        ("H2_api_umbrella_method_name", "h2_is_api_umbrella_name", True),
        ("H2_low_prefix_siblings_le2", "h2_low_prefix_siblings_le2", True),
        ("H5_new_behavior_lex_clue", "h5_new_behavior_clue", True),
        ("H6_file_parametrize_ratio", "h6_file_parametrize_ratio", False),
        ("H6_file_class_unittest_ratio", "h6_file_class_method_ratio", False),
        ("JOINT_R_alloc_score", "r_alloc_score", False),
    ]
    cand_disc_rows: list[dict[str, Any]] = []
    for label, key, is_bin in top8_specs:
        v_m34 = [float(r[key]) for r in m34_rows]
        v_m12 = [float(r[key]) for r in m12_rows]
        v_neg = [float(r[key]) for r in neg_dist_rows]
        v_all = [float(r[key]) for r in all_dist_rows]
        cand_disc_rows.append({
            "feature": label,
            "n_m34_nonbreaking_fn": len(v_m34),
            "n_m12_breaking_fn": len(v_m12),
            "n_neg40_distractors": len(v_neg),
            "n_all_distractors": len(v_all),
            "mean_m34_fn": round(sum(v_m34) / max(1, len(v_m34)), 4),
            "mean_m12_fn": round(sum(v_m12) / max(1, len(v_m12)), 4),
            "mean_neg40_distractor": round(sum(v_neg) / max(1, len(v_neg)), 4),
            "mean_all_distractor": round(sum(v_all) / max(1, len(v_all)), 4),
            "auroc_m34_vs_neg40": _auroc_mann_whitney(v_m34, v_neg),
            "auroc_m34_vs_all_distractors": _auroc_mann_whitney(v_m34, v_all),
            "odds_ratio_m34_vs_neg40": (
                _odds_ratio_binary([int(x) for x in v_m34], [int(x) for x in v_neg]) if is_bin else ""
            ),
            "odds_ratio_m34_vs_all_distractors": (
                _odds_ratio_binary([int(x) for x in v_m34], [int(x) for x in v_all]) if is_bin else ""
            ),
        })

    # Level C: Same-Existing-File Convention (`Pure M3/M4 File` vs `New Function Only File`)
    fc_pos = [r for r in file_choice_feature_rows if r["chose_inplace_m34"] == 1]
    fc_neg = [r for r in file_choice_feature_rows if r["chose_inplace_m34"] == 0]
    file_disc_rows: list[dict[str, Any]] = []
    for key in (
        "file_parametrize_ratio",
        "file_umbrella_named_ratio",
        "file_exact_callee_named_ratio",
        "file_class_method_ratio",
        "file_issue_named_ratio",
        "file_mean_lines_per_test",
        "file_test_count",
    ):
        vp = [float(r[key]) for r in fc_pos]
        vn = [float(r[key]) for r in fc_neg]
        file_disc_rows.append({
            "file_feature": key,
            "n_files_edited_inplace_m34": len(vp),
            "n_files_added_new_func_only": len(vn),
            "mean_inplace_m34_files": round(sum(vp) / max(1, len(vp)), 4),
            "mean_new_func_only_files": round(sum(vn) / max(1, len(vn)), 4),
            "auroc_inplace_vs_new_func": _auroc_mann_whitney(vp, vn),
        })

    _write_csv(output_dir / "train197-pr-allocation-modes.csv", pr_allocation_rows)
    _write_csv(output_dir / "train156-stage1-stage2-mechanism-funnel.csv", funnel_rows)
    _write_csv(output_dir / "train197-within-file-method-discriminators.csv", within_file_disc_rows)
    _write_csv(output_dir / "train197-top8-responsibility-discriminators.csv", cand_disc_rows)
    _write_csv(output_dir / "train197-existing-file-convention-discriminators.csv", file_disc_rows)
    _write_csv(output_dir / "train156-rejected-top8-m34-cases.csv", rejected_top8_m34_cases)

    summary = {
        "schema": "v52-train197-responsibility-reverse-analysis-v2",
        "created_at": now_utc(),
        "strict_scope": "Train-197 ONLY (157 train_pos157 + 40 train_neg40); ZERO Dev-63 or Test-173 access",
        "live_model_calls_made": 0,
        "gold_method_mechanism_counts": dict(sorted(mech_counts_global.items())),
        "gold_method_submechanism_counts": dict(sorted(submech_counts_global.items())),
        "active_pr_mechanism_prevalence_out_of_156": dict(sorted(pr_mech_prevalence.items())),
        "nonbreaking_m34_share_of_all_gold_methods_pct": round(
            100.0
            * (
                mech_counts_global["M3_PARAM_OR_CASE_TABLE_APPEND"]
                + mech_counts_global["M4_INPLACE_ASSERTION_OR_STANZA_APPEND"]
            )
            / max(1, sum(mech_counts_global.values())),
            2,
        ),
        "nonbreaking_m34_pr_prevalence_out_of_156_pct": round(
            100.0 * pr_mech_prevalence["ANY_NONBREAKING_M3_OR_M4"] / 156.0, 2
        ),
        "pr_allocation_mode_counts": dict(sorted(pr_mode_counts.items())),
        "stage1_stage2_funnel": funnel_rows,
        "within_existing_file_method_discriminators": within_file_disc_rows,
        "top8_responsibility_discriminators": cand_disc_rows,
        "existing_file_convention_discriminators": file_disc_rows,
        "rejected_top8_m34_case_count": len(rejected_top8_m34_cases),
    }
    write_json(output_dir / "train197-responsibility-summary.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="Zero-call Train-197 verification responsibility allocation reverse analysis")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_OUT_DIR)
    args = parser.parse_args()
    res = run_train197_responsibility_reverse_analysis(output_dir=args.output_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
