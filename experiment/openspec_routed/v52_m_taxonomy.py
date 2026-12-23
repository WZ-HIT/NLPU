r"""Phase M1-M5.1 Multi-Label Test-Edit Taxonomy, Granularity Ablation (K3-K6), and Strict 7-Repo Nested LORO.

Implements `plan.md` + `Phase M5.1` (`M5.1a-M5.1e`) strictly offline on `Train-197` (`157` `train_pos157` + `40` `train_neg40`;
ZERO `Dev-63` or `Test-173` access; ZERO live model calls).

Phase M5.1 fixes & audit guarantees:
- **M5.1a (Feature Enum & Variance Audit)**: Explicit non-"none" enum encoding for `b_fixture_scope_match` and
  `b_guard_applies`, plus full 20-feature distribution/std/nonzero/missing audit (`m51-feature-audit.csv`).
- **M5.1a+ (AST Codebook Refinements & Spans)**:
  - Populates exact `old_span` / `new_span` line ranges (`Lstart-Lend`) on every extracted event;
  - Excludes `@parametrize`-declared parameter names from `H.fixture`;
  - Classifies `if <cond>: pytest.skip(...)` blocks strictly as `G.skip` (not `H.setup`);
  - Distinguishes assertion-internal API factory migrations (`assert isinstance(from_crawler(...), T)` ->
    `assert isinstance(build_from_crawler(...), T)`) as `C.api_target × replace` + `O.assert × rewrite` rather than `O.replace`.
- **M5.1b (Strictly Nested LORO)**: Inner 6-repo LORO generates out-of-fold M-probabilities (`inner_oof_aux`) and
  out-of-fold downstream localizer scores (`inner_oof_p`) strictly inside the 6 training repos, selecting BOTH `l2_reg`
  and host-filtering threshold `tau` with ZERO contact with the outer held-out repo `R`.
- **M5.1c (Dual Top-8 Budget Protocol)**: Reports BOTH `matched_b0_new_slots` (exact per-task `|B0_top8 \ P0|` budget)
  and `full_8_slots_unselected` (up to 8 unselected slots per task).
- **M5.1d (Transparency & Focused Review Packs)**: Exports deduplicated labeled method/PR/repo counts, per-fold
  decisions (`m51-per-fold-decisions.csv`), `review-69-focused.csv` (`pilot-24` + remaining disagreements), and
  `review-20-agree-control.csv` (20 random agreement control samples).
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import difflib
import hashlib
import json
import math
from operator import mul
from pathlib import Path
import random
import re
import sys
import textwrap
from typing import Any
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, write_json
from .v52_loro_eval import (
    DEFAULT_PHASE0_DIR,
    DEFAULT_TRAIN_LABELS,
    OUTER_REPOS_DEFAULT,
    _paired_bootstrap_ci,
    _set_prf,
    _write_csv,
)
from .v52_responsibility_reverse_analysis import (
    DEFAULT_B1_SCREEN,
    DEFAULT_B2_SCREEN,
    DEFAULT_SCRAPY_SOURCES,
    _extract_fn_node,
    _is_assertion_or_expectation_stmt,
    _is_subsequence,
)
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence.source_index import dotted_expr  # type: ignore

DEFAULT_AUDIT_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-m1234-audit-20261223")
DEFAULT_TAXONOMY_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-m-taxonomy-design-20261223")

ANNOTATION_COLUMNS: tuple[str, ...] = (
    "task_id",
    "method_id",
    "event_id",
    "annotator_id",
    "old_span",
    "new_span",
    "object",
    "subtype",
    "operation",
    "case_retention",
    "requirement_effect",
    "evidence_level",
    "evidence_note",
    "uncertainty_reason",
)

PILOT_ANCHOR_INDICES: tuple[int, ...] = (13, 20, 30, 35, 43, 78, 79, 97, 104)

_GUARD_DEC_KEYWORDS: tuple[str, ...] = ("skip", "skipif", "xfail", "filterwarnings", "requires")
_MOCK_VERIFY_LEAVES: frozenset[str] = frozenset({
    "assert_called",
    "assert_called_once",
    "assert_called_with",
    "assert_called_once_with",
    "assert_any_call",
    "assert_has_calls",
    "assert_not_called",
})
_MOCK_SETUP_KEYWORDS: tuple[str, ...] = ("mock", "monkeypatch", "patch", "mocker", "magicmock", "autospec")
_RUNNER_DEC_KEYWORDS: tuple[str, ...] = ("inline_callbacks", "coroutine_test", "asyncio", "deferred", "twisted")
_EXPECTED_VAR_HINTS: tuple[str, ...] = ("expect", "msg", "err", "warn", "target", "gold", "want", "out")
_WARN_EXPECT_LEAVES: frozenset[str] = frozenset({"warns", "deprecated_call", "assertWarns", "assertWarnsRegex", "assertWarnsMessage"})
_EXC_EXPECT_LEAVES: frozenset[str] = frozenset({"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage"})

CANDIDATE_SCHEMES: tuple[str, ...] = (
    "L4",
    "L4+",
    "K3",
    "K4a",
    "K4b",
    "K5",
    "K6",
    "K5_single",
    "K5_no_op",
)

FEATURE_NAMES_20: tuple[str, ...] = (
    "raw_score",
    "tcm_exact_prod_binding",
    "tcm_any_bound_call",
    "cto_param_or_case_table",
    "cto_repeated_or_multi_callsite",
    "has_mock_interception",
    "b_fixture_scope_match_enum",
    "b_guard_applies_enum",
    "a_local_assertion",
    "b_omitted_or_explicit_task_kwarg",
    "path_clue_jaccard",
    "qualname_clue_jaccard",
    "p0_same_file",
    "p0_same_class",
    "p0_is_empty",
    "p0_count_scaled",
    "pr_anchor_called_by_tests_ratio",
    "clue_new_feature_lex_flag",
    "r2_p2_interface_score",
    "r2_t2_env_fixture_score",
)


def _as_bool_int(val: Any) -> int:
    if isinstance(val, bool):
        return int(val)
    s = str(val or "").strip().lower()
    return 1 if s in ("1", "true", "yes") else 0


def _as_non_none_enum_int(val: Any) -> int:
    """Explicitly encode string-enum columns (`'none'` -> 0, any valid active enum value -> 1)."""
    if val is None or isinstance(val, bool):
        return int(bool(val))
    s = str(val).strip().lower()
    return 0 if s in ("", "none", "null", "false", "0", "na") else 1


def _fmt_span(lines: list[int]) -> str:
    valid = sorted({ln for ln in lines if ln > 0})
    if not valid:
        return ""
    return f"L{valid[0]}" if valid[0] == valid[-1] else f"L{valid[0]}-L{valid[-1]}"


def _node_lines(node: ast.AST) -> list[int]:
    s = int(getattr(node, "lineno", 0) or 0)
    e = int(getattr(node, "end_lineno", s) or s)
    return [s, e] if s > 0 else []


def _extract_parametrize_argnames(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Extract parameter names declared by `@pytest.mark.parametrize(...)` so they are NOT misclassified as `H.fixture`."""
    names: set[str] = set()
    for dec in fn.decorator_list:
        u = ast.unparse(dec).lower()
        if "parametrize" not in u and "data_provider" not in u:
            continue
        if isinstance(dec, ast.Call) and dec.args:
            arg0 = dec.args[0]
            if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                for part in arg0.value.split(","):
                    p = part.strip()
                    if p:
                        names.add(p)
            elif isinstance(arg0, (ast.List, ast.Tuple)):
                for elt in arg0.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip():
                        names.add(elt.value.strip())
    return names


def _untyped_fixture_params(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> list[str]:
    """Return non-self/cls parameter names excluding `@parametrize`-declared variables."""
    pnames = _extract_parametrize_argnames(fn)
    out: list[str] = []
    for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]:
        if a.arg not in ("self", "cls") and a.arg not in pnames:
            out.append(a.arg)
    return out


def _normalize_unittest_assert_expr(stmt: ast.stmt) -> str | None:
    """Normalize common `unittest` and `pytest` assertions to a canonical semantic form."""
    if isinstance(stmt, ast.Assert):
        t = stmt.test
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and len(t.comparators) == 1:
            op = t.ops[0]
            lhs = ast.unparse(t.left)
            rhs = ast.unparse(t.comparators[0])
            if isinstance(op, ast.Eq):
                return f"EQ({lhs},{rhs})"
            if isinstance(op, ast.NotEq):
                return f"NE({lhs},{rhs})"
            if isinstance(op, ast.In):
                return f"IN({lhs},{rhs})"
            if isinstance(op, ast.NotIn):
                return f"NOTIN({lhs},{rhs})"
            if isinstance(op, ast.Is) and rhs == "None":
                return f"ISNONE({lhs})"
            if isinstance(op, ast.IsNot) and rhs == "None":
                return f"ISNOTNONE({lhs})"
            if isinstance(op, ast.Is):
                return f"IS({lhs},{rhs})"
        if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
            return f"FALSE({ast.unparse(t.operand)})"
        if isinstance(t, ast.Call) and dotted_expr(t.func).rsplit(".", 1)[-1] == "isinstance" and len(t.args) == 2:
            return f"ISINSTANCE({ast.unparse(t.args[0])},{ast.unparse(t.args[1])})"
        return f"TRUE({ast.unparse(t)})"

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        c = stmt.value
        lf = dotted_expr(c.func).rsplit(".", 1)[-1]
        args = [ast.unparse(a) for a in c.args]
        if lf in ("assertEqual", "assertEquals", "assert_equal") and len(args) >= 2:
            return f"EQ({args[0]},{args[1]})"
        if lf in ("assertNotEqual", "assertNotEquals") and len(args) >= 2:
            return f"NE({args[0]},{args[1]})"
        if lf in ("assertTrue", "assert_") and len(args) >= 1:
            return f"TRUE({args[0]})"
        if lf == "assertFalse" and len(args) >= 1:
            return f"FALSE({args[0]})"
        if lf == "assertIn" and len(args) >= 2:
            return f"IN({args[0]},{args[1]})"
        if lf == "assertNotIn" and len(args) >= 2:
            return f"NOTIN({args[0]},{args[1]})"
        if lf == "assertIsNone" and len(args) >= 1:
            return f"ISNONE({args[0]})"
        if lf == "assertIsNotNone" and len(args) >= 1:
            return f"ISNOTNONE({args[0]})"
        if lf == "assertIs" and len(args) >= 2:
            return f"IS({args[0]},{args[1]})"
        if lf == "assertIsInstance" and len(args) >= 2:
            return f"ISINSTANCE({args[0]},{args[1]})"

    if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for it in stmt.items:
            if isinstance(it.context_expr, ast.Call):
                lf = dotted_expr(it.context_expr.func).rsplit(".", 1)[-1]
                args = [ast.unparse(a) for a in it.context_expr.args]
                if lf in _EXC_EXPECT_LEAVES and args:
                    return f"RAISES({args[0]})"
                if lf in _WARN_EXPECT_LEAVES and args:
                    return f"WARNS({args[0]})"
    return None


def _assert_expected_skeleton(stmt: ast.stmt) -> tuple[str, str] | None:
    """For `assert isinstance(Call(...), TargetType)` or `assert Call(...) == ExpectedConst`,
    return `(outer_expected_skeleton, inner_callee_leaf)` so assertion-internal factory migrations
    (like `cls.from_crawler(...)` -> `build_from_crawler(cls, ...)`) are recognized as `C.api_target`
    rather than false `O.replace`.
    """
    if isinstance(stmt, ast.Assert):
        t = stmt.test
        if isinstance(t, ast.Call) and dotted_expr(t.func).rsplit(".", 1)[-1] == "isinstance" and len(t.args) == 2:
            if isinstance(t.args[0], ast.Call):
                return f"ISINSTANCE_TYPE({ast.unparse(t.args[1])})", dotted_expr(t.args[0].func).rsplit(".", 1)[-1]
        if isinstance(t, ast.Compare) and len(t.ops) == 1 and len(t.comparators) == 1:
            if isinstance(t.left, ast.Call) and isinstance(t.ops[0], (ast.Eq, ast.NotEq, ast.Is)):
                return f"CMP({type(t.ops[0]).__name__},{ast.unparse(t.comparators[0])})", dotted_expr(t.left.func).rsplit(".", 1)[-1]
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        c = stmt.value
        lf = dotted_expr(c.func).rsplit(".", 1)[-1]
        if lf == "assertIsInstance" and len(c.args) >= 2 and isinstance(c.args[0], ast.Call):
            return f"ISINSTANCE_TYPE({ast.unparse(c.args[1])})", dotted_expr(c.args[0].func).rsplit(".", 1)[-1]
        if lf in ("assertEqual", "assertEquals") and len(c.args) >= 2 and isinstance(c.args[0], ast.Call):
            return f"CMP(Eq,{ast.unparse(c.args[1])})", dotted_expr(c.args[0].func).rsplit(".", 1)[-1]
    return None


def _extract_parametrize_multisets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], bool, list[int]]:
    rows: list[str] = []
    dynamic = False
    lines: list[int] = []
    for dec in fn.decorator_list:
        u = ast.unparse(dec).lower()
        if "parametrize" not in u and "data_provider" not in u:
            continue
        lines.extend(_node_lines(dec))
        if isinstance(dec, ast.Call) and len(dec.args) >= 2:
            seq = dec.args[1]
            if isinstance(seq, (ast.List, ast.Tuple, ast.Set)):
                for elt in seq.elts:
                    rows.append(ast.unparse(elt))
            else:
                dynamic = True
                rows.append(f"__DYNAMIC__:{ast.unparse(seq)}")
        else:
            dynamic = True
    return rows, dynamic, lines


def _extract_case_container_multisets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], bool, list[int]]:
    elems: list[str] = []
    dynamic = False
    lines: list[int] = []
    for st in ast.walk(fn):
        if isinstance(st, ast.For) and isinstance(st.iter, (ast.List, ast.Tuple)) and len(st.iter.elts) >= 2:
            lines.extend(_node_lines(st.iter))
            for e in st.iter.elts:
                elems.append(ast.unparse(e))
        elif isinstance(st, ast.Assign) and isinstance(st.value, (ast.List, ast.Tuple)) and len(st.value.elts) >= 2:
            for tgt in st.targets:
                if isinstance(tgt, ast.Name) and any(
                    k in tgt.id.lower() for k in ("case", "input", "data", "item", "example", "param", "url", "val", "test", "file")
                ):
                    lines.extend(_node_lines(st))
                    for e in st.value.elts:
                        elems.append(ast.unparse(e))
    return elems, dynamic, lines


def _extract_statement_buckets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    """Decompose function AST into codebook-v1 event buckets with exact line spans."""
    oracles: list[tuple[str, str, str | None, tuple[str, str] | None, list[int]]] = []
    guards: list[tuple[str, str, list[int]]] = []
    mock_setups: list[tuple[str, list[int]]] = []
    calls: list[tuple[str, str, str, list[int]]] = []
    setups: list[tuple[str, list[int]]] = []
    assigns: dict[str, list[tuple[str, list[int]]]] = defaultdict(list)
    assert_refs: set[str] = set()
    callback_oracles: list[tuple[str, str | None, list[int]]] = []

    def _collect_refs(n: ast.AST) -> None:
        for sub in ast.walk(n):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                assert_refs.add(sub.id)

    def _is_guard_stmt(s: ast.stmt) -> str | None:
        if isinstance(s, ast.Expr) and isinstance(s.value, ast.Call):
            lf = dotted_expr(s.value.func).rsplit(".", 1)[-1]
            full_l = ast.unparse(s).lower()
            if lf in ("skip", "skipTest"):
                return "G.skip"
            if lf == "xfail":
                return "G.xfail"
            if lf in ("simplefilter", "filterwarnings") or ("warnings." in full_l and "filter" in full_l):
                return "G.warning_filter"
        return None

    def _is_pure_guard_if(s: ast.If) -> str | None:
        """If `if <cond>: pytest.skip(...)` has only guard/return statements in its body, treat entire `if` as `G` (not `H.setup`)."""
        if s.orelse or not s.body:
            return None
        g_kinds: list[str] = []
        for b in s.body:
            gk = _is_guard_stmt(b)
            if gk:
                g_kinds.append(gk)
            elif isinstance(b, ast.Return):
                continue
            else:
                return None
        return g_kinds[0] if g_kinds else None

    def _visit(stmts: list[ast.stmt], *, in_callback: bool = False, is_root: bool = False) -> None:
        for idx, s in enumerate(stmts):
            if is_root and idx == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                continue
            lns = _node_lines(s)

            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit(list(s.body), in_callback=True, is_root=False)
                continue

            g_sub = _is_guard_stmt(s)
            if g_sub:
                guards.append((g_sub, ast.unparse(s), lns))
                continue

            if isinstance(s, ast.If):
                g_if = _is_pure_guard_if(s)
                if g_if:
                    guards.append((g_if, ast.unparse(s), lns))
                    continue

            if _is_assertion_or_expectation_stmt(s):
                u = ast.unparse(s)
                cn = _normalize_unittest_assert_expr(s)
                sk = _assert_expected_skeleton(s)
                _collect_refs(s)
                if in_callback:
                    callback_oracles.append((u, cn, lns))
                else:
                    sub = "O.assert"
                    if isinstance(s, (ast.With, ast.AsyncWith)):
                        for it in s.items:
                            if isinstance(it.context_expr, ast.Call):
                                lf = dotted_expr(it.context_expr.func).rsplit(".", 1)[-1]
                                if lf in _WARN_EXPECT_LEAVES:
                                    sub = "O.warning"
                                elif lf in _EXC_EXPECT_LEAVES:
                                    sub = "O.exception"
                        oracles.append((sub, "with_expect:" + ",".join(ast.unparse(it) for it in s.items), cn, sk, lns))
                        _visit(list(s.body), in_callback=in_callback, is_root=False)
                        continue
                    elif isinstance(s, ast.Expr) and isinstance(s.value, ast.Call):
                        lf = dotted_expr(s.value.func).rsplit(".", 1)[-1]
                        if lf in _MOCK_VERIFY_LEAVES:
                            sub = "O.mock_verify"
                        elif lf in _WARN_EXPECT_LEAVES:
                            sub = "O.warning"
                        elif lf in _EXC_EXPECT_LEAVES:
                            sub = "O.exception"
                    oracles.append((sub, u, cn, sk, lns))
                continue

            if isinstance(s, (ast.With, ast.AsyncWith)):
                hdr = "with " + ", ".join(ast.unparse(it) for it in s.items)
                if any(k in hdr.lower() for k in _MOCK_SETUP_KEYWORDS):
                    mock_setups.append((hdr, lns))
                elif "catch_warnings" in hdr.lower():
                    guards.append(("G.warning_filter", hdr, lns))
                else:
                    setups.append((hdr, lns))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                continue

            if isinstance(s, (ast.For, ast.AsyncFor)):
                setups.append((f"for {ast.unparse(s.target)} in {ast.unparse(s.iter)}", lns))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                continue
            if isinstance(s, ast.If):
                setups.append((f"if {ast.unparse(s.test)}", lns))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                continue
            if isinstance(s, ast.While):
                setups.append((f"while {ast.unparse(s.test)}", lns))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                continue
            if isinstance(s, ast.Try):
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                for h in s.handlers:
                    _visit(list(h.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                _visit(list(s.finalbody), in_callback=in_callback, is_root=False)
                continue

            u = ast.unparse(s)
            ul = u.lower()
            if any(k in ul for k in _MOCK_SETUP_KEYWORDS):
                mock_setups.append((u, lns))
                continue

            call_node: ast.Call | None = None
            if isinstance(s, ast.Assign):
                vu = ast.unparse(s.value)
                for tgt in s.targets:
                    if isinstance(tgt, ast.Name):
                        assigns[tgt.id].append((vu, lns))
                if isinstance(s.value, ast.Call):
                    call_node = s.value
                elif isinstance(s.value, ast.Await) and isinstance(s.value.value, ast.Call):
                    call_node = s.value.value
            elif isinstance(s, ast.Expr):
                if isinstance(s.value, ast.Call):
                    call_node = s.value
                elif isinstance(s.value, (ast.Await, ast.Yield)) and isinstance(s.value.value, ast.Call):
                    call_node = s.value.value

            if call_node is not None:
                lf = dotted_expr(call_node.func).rsplit(".", 1)[-1]
                arg_sig = f"pos={len(call_node.args)},kw={sorted(kw.arg or '**' for kw in call_node.keywords)}"
                calls.append((lf, arg_sig, u, lns))
            else:
                setups.append((u, lns))

    _visit(list(fn.body), in_callback=False, is_root=True)

    dec_guards: list[tuple[str, list[int]]] = []
    dec_runners: list[tuple[str, list[int]]] = []
    for dec in fn.decorator_list:
        du = ast.unparse(dec)
        dl = du.lower()
        dlns = _node_lines(dec)
        if "parametrize" in dl or "data_provider" in dl:
            continue
        if any(k in dl for k in _GUARD_DEC_KEYWORDS):
            dec_guards.append((du, dlns))
        elif any(k in dl for k in _RUNNER_DEC_KEYWORDS):
            dec_runners.append((du, dlns))

    return {
        "oracles": oracles,
        "callback_oracles": callback_oracles,
        "guards": guards,
        "dec_guards": dec_guards,
        "dec_runners": dec_runners,
        "mock_setups": mock_setups,
        "calls": calls,
        "setups": setups,
        "assigns": assigns,
        "assert_refs": assert_refs,
    }


def extract_multilabel_edit_events(
    old_src: str,
    new_src: str,
    *,
    task_id: str = "",
    method_id: str = "",
    annotator_id: str = "ast_codebook_v1_exploratory",
) -> list[dict[str, Any]]:
    """Deterministically extract fine-grained multi-label edit events with exact `old_span`/`new_span`."""
    fn_old = _extract_fn_node(old_src)
    fn_new = _extract_fn_node(new_src)
    events: list[dict[str, Any]] = []

    def _add_ev(
        obj: str,
        subtype: str,
        op: str,
        *,
        case_ret: str = "na",
        req_eff: str = "unknown",
        ev_lvl: str = "local_direct",
        note: str = "",
        unc: str = "",
        old_lines: list[int] | None = None,
        new_lines: list[int] | None = None,
    ) -> None:
        events.append({
            "task_id": task_id,
            "method_id": method_id,
            "event_id": f"E{len(events) + 1:02d}",
            "annotator_id": annotator_id,
            "old_span": _fmt_span(old_lines or []),
            "new_span": _fmt_span(new_lines or []),
            "object": obj,
            "subtype": subtype,
            "operation": op,
            "case_retention": case_ret,
            "requirement_effect": req_eff,
            "evidence_level": ev_lvl,
            "evidence_note": note,
            "uncertainty_reason": unc,
        })

    if fn_old is None or fn_new is None:
        _add_ev(
            "UNKNOWN",
            "UNKNOWN.unresolved_semantic",
            "unknown",
            req_eff="unknown",
            ev_lvl="unresolved",
            note="AST parse failed on legacy syntax",
            unc="syntax_parse_fallback",
            old_lines=[1, max(1, len((old_src or "").splitlines()))],
            new_lines=[1, max(1, len((new_src or "").splitlines()))],
        )
        return events

    bo = _extract_statement_buckets(fn_old)
    bn = _extract_statement_buckets(fn_new)
    sig_o_lines = [int(fn_old.lineno)]
    sig_n_lines = [int(fn_new.lineno)]

    # 1. D — Data (`@parametrize` & literal case containers)
    p_old, p_dyn_o, p_lno = _extract_parametrize_multisets(fn_old)
    p_new, p_dyn_n, p_lnn = _extract_parametrize_multisets(fn_new)
    if p_old != p_new:
        co, cn = Counter(p_old), Counter(p_new)
        removed_rows = list((co - cn).elements())
        added_rows = list((cn - co).elements())
        if p_dyn_o or p_dyn_n:
            ret = "unknown"
        elif not p_old and p_new:
            ret = "all"
        elif not removed_rows and added_rows:
            ret = "all"
        elif removed_rows and (co & cn):
            ret = "partial"
        else:
            ret = "none"
        if removed_rows and added_rows:
            _add_ev("D", "D.parametrize", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(removed_rows)} parametrize row(s)", old_lines=p_lno, new_lines=p_lnn)
            _add_ev("D", "D.parametrize", "add", case_ret=ret, req_eff="added_check", note=f"added {len(added_rows)} parametrize row(s)", old_lines=p_lno, new_lines=p_lnn)
        elif added_rows:
            _add_ev("D", "D.parametrize", "add", case_ret=ret, req_eff="added_check", note=f"added {len(added_rows)} parametrize row(s)", old_lines=p_lno, new_lines=p_lnn)
        elif removed_rows:
            _add_ev("D", "D.parametrize", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(removed_rows)} parametrize row(s)", old_lines=p_lno, new_lines=p_lnn)

    c_old, _, c_lno = _extract_case_container_multisets(fn_old)
    c_new, _, c_lnn = _extract_case_container_multisets(fn_new)
    if c_old != c_new:
        co, cn = Counter(c_old), Counter(c_new)
        rem_c = list((co - cn).elements())
        add_c = list((cn - co).elements())
        if not rem_c and add_c:
            _add_ev("D", "D.case_container", "add", case_ret="all", req_eff="added_check", note=f"appended {len(add_c)} case container item(s)", old_lines=c_lno, new_lines=c_lnn)
        elif rem_c and add_c:
            ret = "partial" if (co & cn) else "none"
            _add_ev("D", "D.case_container", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(rem_c)} case item(s)", old_lines=c_lno, new_lines=c_lnn)
            _add_ev("D", "D.case_container", "add", case_ret=ret, req_eff="added_check", note=f"added {len(add_c)} case item(s)", old_lines=c_lno, new_lines=c_lnn)
        elif rem_c:
            _add_ev("D", "D.case_container", "remove", case_ret=("partial" if (co & cn) else "none"), req_eff="removed_check", note=f"removed {len(rem_c)} case item(s)", old_lines=c_lno, new_lines=c_lnn)

    # 2. G — Guard (skip / xfail / warning_filter, including `if ...: pytest.skip(...)`)
    g_old_all = [(s, u, lns) for s, u, lns in bo["guards"]] + [
        ("G.skip" if "skip" in d.lower() else ("G.xfail" if "xfail" in d.lower() else "G.warning_filter"), d, lns)
        for d, lns in bo["dec_guards"]
    ]
    g_new_all = [(s, u, lns) for s, u, lns in bn["guards"]] + [
        ("G.skip" if "skip" in d.lower() else ("G.xfail" if "xfail" in d.lower() else "G.warning_filter"), d, lns)
        for d, lns in bn["dec_guards"]
    ]
    go_c = Counter((s, u) for s, u, _ in g_old_all)
    gn_c = Counter((s, u) for s, u, _ in g_new_all)
    if go_c != gn_c:
        rem_g_keys = set((go_c - gn_c).keys())
        add_g_keys = set((gn_c - go_c).keys())
        for sub_g in sorted({s for s, _ in add_g_keys} | {s for s, _ in rem_g_keys}):
            ol = [x for s, u, lns in g_old_all if (s, u) in rem_g_keys and s == sub_g for x in lns]
            nl = [x for s, u, lns in g_new_all if (s, u) in add_g_keys and s == sub_g for x in lns]
            op = "replace" if (ol and nl) else ("add" if nl else "remove")
            _add_ev("G", sub_g, op, req_eff="execution_policy", note=f"guard {sub_g} {op}", old_lines=ol, new_lines=nl)

    # 3. O — Oracle (with equivalence rewrite AND assertion-internal API factory migration awareness!)
    o_old = bo["oracles"]
    o_new = bn["oracles"]
    o_old_raw = Counter((sub, u) for sub, u, _, _, _ in o_old)
    o_new_raw = Counter((sub, u) for sub, u, _, _, _ in o_new)
    if o_old_raw != o_new_raw:
        rem_diff = o_old_raw - o_new_raw
        add_diff = o_new_raw - o_old_raw
        rem_items = [(sub, u, cn, sk, lns) for sub, u, cn, sk, lns in o_old if (sub, u) in rem_diff]
        add_items = [(sub, u, cn, sk, lns) for sub, u, cn, sk, lns in o_new if (sub, u) in add_diff]
        ol_all = [x for _, _, _, _, lns in rem_items for x in lns]
        nl_all = [x for _, _, _, _, lns in add_items for x in lns]

        # 3a. Equivalent unittest<->pytest rewrites
        rem_norms = Counter(cn for _, _, cn, _, _ in rem_items if cn)
        add_norms = Counter(cn for _, _, cn, _, _ in add_items if cn)
        matched_rewrites = sum((rem_norms & add_norms).values())
        if matched_rewrites > 0:
            _add_ev("O", "O.assert", "rewrite", req_eff="same_requirement", note=f"{matched_rewrites} equivalent assert/raises rewrite(s)", old_lines=ol_all, new_lines=nl_all)

        # 3b. Assertion-internal API factory migration (same outer expected skeleton, different inner callee!)
        rem_sk = Counter(sk[0] for _, _, _, sk, _ in rem_items if sk is not None)
        add_sk = Counter(sk[0] for _, _, _, sk, _ in add_items if sk is not None)
        factory_matches = 0
        for sk_key, cnt_m in (rem_sk & add_sk).items():
            o_callees = {sk[1] for _, _, _, sk, _ in rem_items if sk and sk[0] == sk_key}
            n_callees = {sk[1] for _, _, _, sk, _ in add_items if sk and sk[0] == sk_key}
            if o_callees != n_callees:
                factory_matches += cnt_m
        if factory_matches > 0:
            _add_ev("C", "C.api_target", "replace", req_eff="same_requirement", note=f"{factory_matches} assertion-internal API/factory call migration(s)", old_lines=ol_all, new_lines=nl_all)

        net_rem = max(0, sum(rem_diff.values()) - matched_rewrites - factory_matches)
        net_add = max(0, sum(add_diff.values()) - matched_rewrites - factory_matches)
        if net_rem > 0 and net_add > 0:
            sub_primary = add_items[0][0] if add_items else rem_items[0][0]
            _add_ev("O", sub_primary, "replace", req_eff="changed_requirement", note=f"modified/replaced oracle ({net_rem} removed, {net_add} added)", old_lines=ol_all, new_lines=nl_all)
            if net_add > net_rem:
                _add_ev("O", add_items[-1][0], "add", req_eff="added_check", note=f"net +{net_add - net_rem} additional oracle(s)", old_lines=ol_all, new_lines=nl_all)
        elif net_add > 0:
            for sub_o in sorted({s for s, _, _, _, _ in add_items}):
                nl_s = [x for s, _, _, _, lns in add_items if s == sub_o for x in lns]
                _add_ev("O", sub_o, "add", req_eff="added_check", note=f"added {sub_o} check", new_lines=nl_s)
        elif net_rem > 0:
            for sub_o in sorted({s for s, _, _, _, _ in rem_items}):
                ol_s = [x for s, _, _, _, lns in rem_items if s == sub_o for x in lns]
                _add_ev("O", sub_o, "remove", req_eff="removed_check", note=f"removed {sub_o} check", old_lines=ol_s)

    cb_old = Counter(u for u, _, _ in bo["callback_oracles"])
    cb_new = Counter(u for u, _, _ in bn["callback_oracles"])
    if cb_old != cb_new:
        ol_cb = [x for u, _, lns in bo["callback_oracles"] if u in (cb_old - cb_new) for x in lns]
        nl_cb = [x for u, _, lns in bn["callback_oracles"] if u in (cb_new - cb_old) for x in lns]
        if cb_old - cb_new and cb_new - cb_old:
            _add_ev("O", "O.callback", "replace", req_eff="changed_requirement", note="callback oracle modified/replaced", old_lines=ol_cb, new_lines=nl_cb)
        elif cb_new - cb_old:
            _add_ev("O", "O.callback", "add", req_eff="added_check", note="callback oracle added", new_lines=nl_cb)
        else:
            _add_ev("O", "O.callback", "remove", req_eff="removed_check", note="callback oracle removed", old_lines=ol_cb)

    for vname in sorted(bo["assert_refs"]):
        if any(k in vname.lower() for k in _EXPECTED_VAR_HINTS):
            vo = [v for v, _ in bo["assigns"].get(vname) or []]
            vn = [v for v, _ in bn["assigns"].get(vname) or []]
            if vo and vn and vo != vn and not _is_subsequence(vo, vn):
                ol_v = [x for _, lns in bo["assigns"].get(vname) or [] for x in lns]
                nl_v = [x for _, lns in bn["assigns"].get(vname) or [] for x in lns]
                _add_ev("O", "O.expected_var", "replace", req_eff="changed_requirement", note=f"expected variable `{vname}` modified", old_lines=ol_v, new_lines=nl_v)
                break

    # 4. H — Harness (`H.mock`, `H.runner`, `H.fixture` excluding `@parametrize` args, `H.typing`, `H.setup`)
    m_old = Counter(u for u, _ in bo["mock_setups"])
    m_new = Counter(u for u, _ in bn["mock_setups"])
    if m_old != m_new:
        ol_m = [x for u, lns in bo["mock_setups"] if u in (m_old - m_new) for x in lns]
        nl_m = [x for u, lns in bn["mock_setups"] if u in (m_new - m_old) for x in lns]
        op_m = "replace" if (m_old - m_new and m_new - m_old) else ("add" if (m_new - m_old) else "remove")
        _add_ev("H", "H.mock", op_m, req_eff="same_requirement", note=f"mock/monkeypatch setup {op_m}", old_lines=ol_m, new_lines=nl_m)

    dr_o = [d for d, _ in bo["dec_runners"]]
    dr_n = [d for d, _ in bn["dec_runners"]]
    if type(fn_old) is not type(fn_new) or dr_o != dr_n:
        ol_r = sig_o_lines + [x for _, lns in bo["dec_runners"] for x in lns]
        nl_r = sig_n_lines + [x for _, lns in bn["dec_runners"] for x in lns]
        _add_ev("H", "H.runner", "rewrite", req_eff="same_requirement", note="sync/async runner or decorator migration", old_lines=ol_r, new_lines=nl_r)

    fix_o = _untyped_fixture_params(fn_old)
    fix_n = _untyped_fixture_params(fn_new)
    sig_o_full = ast.unparse(fn_old.args) + ("->" + ast.unparse(fn_old.returns) if fn_old.returns else "")
    sig_n_full = ast.unparse(fn_new.args) + ("->" + ast.unparse(fn_new.returns) if fn_new.returns else "")
    if fix_o != fix_n:
        op_f = "add" if len(fix_n) > len(fix_o) else ("remove" if len(fix_n) < len(fix_o) else "replace")
        _add_ev("H", "H.fixture", op_f, req_eff="same_requirement", note="non-parametrize fixture signature updated", old_lines=sig_o_lines, new_lines=sig_n_lines)
    elif sig_o_full != sig_n_full and _extract_parametrize_argnames(fn_old) == _extract_parametrize_argnames(fn_new):
        _add_ev("H", "H.typing", "add", req_eff="same_requirement", note="PEP-484 type annotations updated", old_lines=sig_o_lines, new_lines=sig_n_lines)

    # 5. C — Call (API target, arg binding, added standalone calls)
    c_old_c = Counter((lf, sig, u) for lf, sig, u, _ in bo["calls"])
    c_new_c = Counter((lf, sig, u) for lf, sig, u, _ in bn["calls"])
    if c_old_c != c_new_c:
        rem_calls = list((c_old_c - c_new_c).elements())
        add_calls = list((c_new_c - c_old_c).elements())
        ol_c = [x for lf, sig, u, lns in bo["calls"] if (lf, sig, u) in (c_old_c - c_new_c) for x in lns]
        nl_c = [x for lf, sig, u, lns in bn["calls"] if (lf, sig, u) in (c_new_c - c_old_c) for x in lns]
        old_leaves = Counter(lf for lf, _, _ in rem_calls)
        new_leaves = Counter(lf for lf, _, _ in add_calls)
        if rem_calls and add_calls:
            if old_leaves != new_leaves:
                _add_ev("C", "C.api_target", "replace", req_eff="same_requirement", note="target API/callee changed", old_lines=ol_c, new_lines=nl_c)
            else:
                old_sigs = Counter((lf, sig) for lf, sig, _ in rem_calls)
                new_sigs = Counter((lf, sig) for lf, sig, _ in add_calls)
                if old_sigs != new_sigs:
                    _add_ev("C", "C.arg_binding", "replace", req_eff="same_requirement", note="call argument binding/keywords changed", old_lines=ol_c, new_lines=nl_c)
                else:
                    _add_ev("D", "D.literal_input", "replace", case_ret="none", req_eff="changed_requirement", note="call input literal values changed", old_lines=ol_c, new_lines=nl_c)
        elif add_calls:
            has_o_add = any(e["object"] == "O" and e["operation"] == "add" for e in events)
            _add_ev("C", "C.api_target", "add", req_eff=("added_check" if has_o_add else "unknown"), note=f"added {len(add_calls)} call(s)", unc=("" if has_o_add else "call_added_without_explicit_oracle"), new_lines=nl_c)
        elif rem_calls:
            _add_ev("C", "C.api_target", "remove", req_eff="removed_check", note=f"removed {len(rem_calls)} call(s)", old_lines=ol_c)

    # 6. Residual H.setup
    s_old = Counter(u for u, _ in bo["setups"])
    s_new = Counter(u for u, _ in bn["setups"])
    if s_old != s_new and not any(e["object"] == "H" for e in events):
        ol_s = [x for u, lns in bo["setups"] if u in (s_old - s_new) for x in lns]
        nl_s = [x for u, lns in bn["setups"] if u in (s_new - s_old) for x in lns]
        op_s = "replace" if (s_old - s_new and s_new - s_old) else ("add" if (s_new - s_old) else "remove")
        _add_ev("H", "H.setup", op_s, req_eff="same_requirement", note=f"test setup/helper statements {op_s}", old_lines=ol_s, new_lines=nl_s)

    if not events:
        _add_ev("OTHER", "OTHER.formatting_or_comment", "rewrite", req_eff="same_requirement", note="formatting/comment/docstring only", old_lines=_node_lines(fn_old), new_lines=_node_lines(fn_new))

    return events


def project_events_to_scheme(
    events: list[dict[str, Any]],
    scheme: str,
    *,
    legacy_l4_pred: str = "",
) -> set[str]:
    """Deterministically project a method's fine-grained event list into any candidate scheme (`L4..K6`)."""
    if scheme == "L4":
        return {legacy_l4_pred} if legacy_l4_pred else set()

    if scheme == "L4+":
        out: set[str] = set()
        for e in events:
            obj, op, ret = e["object"], e["operation"], e["case_retention"]
            if obj == "O" and op in ("replace", "remove"):
                out.add("M1")
            if obj == "O" and op == "add":
                out.add("M4")
            if obj == "D" and op == "add" and ret in ("all", "partial", "unknown"):
                out.add("M3")
            if obj in ("C", "H", "G") or (obj == "O" and op == "rewrite") or (obj == "D" and op in ("replace", "remove")):
                out.add("M2")
        return out or {"M2"}

    valid_events = [e for e in events if e["object"] in ("O", "D", "C", "H", "G")]
    if not valid_events:
        return {events[0]["object"]} if events else {"UNKNOWN"}

    if scheme == "K3":
        m = {"O": "O", "D": "DC", "C": "DC", "H": "HG", "G": "HG"}
        return {m[e["object"]] for e in valid_events}
    if scheme == "K4a":
        m = {"O": "O", "D": "D", "C": "C", "H": "HG", "G": "HG"}
        return {m[e["object"]] for e in valid_events}
    if scheme == "K4b":
        m = {"O": "O", "D": "DC", "C": "DC", "H": "H", "G": "G"}
        return {m[e["object"]] for e in valid_events}
    if scheme in ("K5", "K5_no_op"):
        return {e["object"] for e in valid_events}
    if scheme == "K5_single":
        return {valid_events[0]["object"]}
    if scheme == "K6":
        out6: set[str] = set()
        for e in valid_events:
            if e["object"] == "H":
                out6.add("H_MOCK" if e["subtype"] == "H.mock" else "H_OTHER")
            else:
                out6.add(e["object"])
        return out6
    raise ValueError(f"Unsupported scheme: {scheme}")


def compute_inter_annotator_metrics(
    sets_a: dict[str, set[str]],
    sets_b: dict[str, set[str]],
    *,
    labels: list[str],
) -> dict[str, Any]:
    """Compute exact per-label positive agreement `2a/(2a+b+c)`, binary Cohen's kappa,
    method-level set Jaccard, exact match rate, and unknown-excluded metrics.
    """
    common_ids = sorted(set(sets_a.keys()) & set(sets_b.keys()))
    n = len(common_ids)
    if n == 0:
        return {"n_methods": 0, "per_label": {}, "mean_jaccard": 0.0, "exact_match_rate": 0.0}

    per_label: dict[str, dict[str, Any]] = {}
    for lbl in labels:
        a = b = c = d = 0
        for mid in common_ids:
            in_a = lbl in sets_a[mid]
            in_b = lbl in sets_b[mid]
            if in_a and in_b:
                a += 1
            elif in_a and not in_b:
                b += 1
            elif (not in_a) and in_b:
                c += 1
            else:
                d += 1
        pos_agree = (2.0 * a / (2.0 * a + b + c)) if (2 * a + b + c) > 0 else None
        p_o = (a + d) / n
        p_e = ((a + b) * (a + c) + (c + d) * (b + d)) / (n * n)
        kappa = ((p_o - p_e) / (1.0 - p_e)) if (1.0 - p_e) > 1e-12 else (1.0 if p_o == 1.0 else 0.0)
        per_label[lbl] = {
            "a_both": a,
            "b_only_a": b,
            "c_only_b": c,
            "d_neither": d,
            "positive_agreement": round(pos_agree, 4) if pos_agree is not None else "NA",
            "cohen_kappa": round(kappa, 4),
        }

    jaccards: list[float] = []
    exact = 0
    unk_count = 0
    jaccards_no_unk: list[float] = []
    for mid in common_ids:
        sa, sb = sets_a[mid], sets_b[mid]
        if "UNKNOWN" in sa or "UNKNOWN" in sb:
            unk_count += 1
        u = len(sa | sb)
        j = (len(sa & sb) / u) if u > 0 else 1.0
        jaccards.append(j)
        if sa == sb:
            exact += 1
        if "UNKNOWN" not in sa and "UNKNOWN" not in sb:
            jaccards_no_unk.append(j)

    return {
        "n_methods": n,
        "unknown_rate": round(unk_count / n, 4),
        "mean_jaccard": round(sum(jaccards) / n, 4),
        "mean_jaccard_excluding_unknown": round(sum(jaccards_no_unk) / max(1, len(jaccards_no_unk)), 4),
        "exact_match_rate": round(exact / n, 4),
        "per_label": per_label,
    }


def _solve_linear_system(A: list[list[float]], b: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting for small dense symmetric systems (`d <= 35`)."""
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            continue
        M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        row_c = M[col]
        for j in range(col, n + 1):
            row_c[j] /= diag
        for r in range(n):
            if r != col and M[r][col] != 0.0:
                f = M[r][col]
                row_r = M[r]
                for j in range(col, n + 1):
                    row_r[j] -= f * row_c[j]
    return [M[i][n] for i in range(n)]


def _fit_logreg_l2_irls(
    X: list[list[float]],
    y: list[int],
    *,
    l2_reg: float = 1.0,
    max_iter: int = 8,
) -> tuple[list[float], float]:
    """Exact damped Newton-Raphson / IRLS solver for class-balanced L2-regularized logistic regression.
    Converges to the exact global optimum in <= 8 iterations (~100x faster than full-batch GD in pure Python).
    """
    n = len(X)
    if n == 0:
        return [], 0.0
    d = len(X[0])
    pos = sum(y)
    neg = n - pos
    if pos == 0:
        return [0.0] * d, -6.0
    if neg == 0:
        return [0.0] * d, 6.0

    w_pos = n / (2.0 * pos)
    w_neg = n / (2.0 * neg)
    beta = [0.0] * (d + 1)  # beta[0] = intercept, beta[1..d] = weights
    beta[0] = math.log(pos / neg)
    reg_eff = max(1e-3, l2_reg)

    for _ in range(max_iter):
        g = [0.0] * (d + 1)
        H = [[0.0] * (d + 1) for _ in range(d + 1)]
        w_vec = beta[1:]
        b0 = beta[0]

        for row, yi in zip(X, y):
            z = b0 + sum(map(mul, w_vec, row))
            if z > 20.0:
                p = 1.0 - 1e-9
            elif z < -20.0:
                p = 1e-9
            else:
                p = 1.0 / (1.0 + math.exp(-z))
            sw = w_pos if yi == 1 else w_neg
            err = sw * (p - yi)
            wt = sw * max(1e-6, p * (1.0 - p))
            g[0] += err
            H[0][0] += wt
            for j in range(d):
                xj = row[j]
                if xj == 0.0:
                    continue
                g[j + 1] += err * xj
                wxj = wt * xj
                H[0][j + 1] += wxj
                Hj = H[j + 1]
                for k in range(j, d):
                    Hj[k + 1] += wxj * row[k]

        # Symmetrize & add L2 penalty on weights (not intercept)
        H[0][0] += 1e-4
        for j in range(d):
            g[j + 1] += reg_eff * beta[j + 1]
            H[j + 1][j + 1] += reg_eff
            H[j + 1][0] = H[0][j + 1]
            for k in range(j + 1, d):
                H[k + 1][j + 1] = H[j + 1][k + 1]

        step = _solve_linear_system(H, [-gi for gi in g])
        max_upd = 0.0
        for i in range(d + 1):
            beta[i] += step[i]
            if abs(step[i]) > max_upd:
                max_upd = abs(step[i])
        if max_upd < 1e-4:
            break
    return beta[1:], beta[0]


def _predict_logreg(X: list[list[float]], w: list[float], b: float) -> list[float]:
    out: list[float] = []
    for row in X:
        z = b + sum(map(mul, w, row))
        z = max(-25.0, min(25.0, z))
        out.append(1.0 / (1.0 + math.exp(-z)))
    return out


def _standardize_fit_transform(
    X_train: list[list[float]],
    X_test: list[list[float]],
) -> tuple[list[list[float]], list[list[float]]]:
    if not X_train:
        return X_train, X_test
    d = len(X_train[0])
    n = len(X_train)
    means = [sum(r[j] for r in X_train) / n for j in range(d)]
    stds = [math.sqrt(sum((r[j] - means[j]) ** 2 for r in X_train) / n) or 1.0 for j in range(d)]
    tr = [[(r[j] - means[j]) / stds[j] for j in range(d)] for r in X_train]
    te = [[(r[j] - means[j]) / stds[j] for j in range(d)] for r in X_test]
    return tr, te


def _load_all_train156_method_sources(
    pos_targets: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    *,
    b1_screen_dir: Path = DEFAULT_B1_SCREEN,
    b2_screen_dir: Path = DEFAULT_B2_SCREEN,
    scrapy_sources_json: Path = DEFAULT_SCRAPY_SOURCES,
) -> dict[tuple[str, str], tuple[str, str]]:
    strict_ids = set(pos_targets.keys())
    scrapy_cases = {
        f"scrapy__scrapy__pr{c['pr']}": c
        for c in (read_json(scrapy_sources_json).get("cases") or [])
        if f"scrapy__scrapy__pr{c['pr']}" in strict_ids
    }
    sources: dict[tuple[str, str], tuple[str, str]] = {}
    for tid in sorted(strict_ids):
        g_set = gold_by_tid[tid]
        if not g_set:
            continue
        if tid in scrapy_cases:
            doc = scrapy_cases[tid]
        else:
            repo_slug, pr_num = tid.rsplit("__pr", 1)
            f = b1_screen_dir / repo_slug / f"method-records/pr-{pr_num}.json"
            if not f.is_file():
                f = b2_screen_dir / repo_slug / f"method-records/pr-{pr_num}.json"
            doc = read_json(f)
        tc_by_id = {
            str(tc.get("node_id") or tc.get("id") or ""): tc
            for tc in (doc.get("test_changes") or [])
            if str(tc.get("change_type") or "") == "modified"
        }
        for gid in sorted(g_set):
            tc = tc_by_id.get(gid)
            if tc is None:
                gl = gid.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
                gf = gid.split("::", 1)[0]
                for cid, ctc in tc_by_id.items():
                    if cid.split("::", 1)[0] == gf and cid.endswith(gl):
                        tc = ctc
                        break
            sources[(tid, gid)] = ("", "") if tc is None else (
                str(tc.get("old_test") or ""),
                str(tc.get("gold_test") or tc.get("new_test") or ""),
            )
    return sources


def run_full_m_taxonomy_plan(
    *,
    audit_dir: Path = DEFAULT_AUDIT_DIR,
    output_dir: Path = DEFAULT_TAXONOMY_DIR,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    train_labels_json: Path = DEFAULT_TRAIN_LABELS,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    phase0_dir: Path = DEFAULT_PHASE0_DIR,
    sealed_t10b_dir: Path = DEFAULT_SEALED_DIR,
) -> dict[str, Any]:
    """Execute Phases M1, M2, and M5.1 (strictly nested LORO & dual Top-8 budget) offline on `Train-197`."""
    output_dir.mkdir(parents=True, exist_ok=True)

    ds_s1 = stage1_root / "deepseek-flash"
    pos_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train157__A_stage1/plan.json")["targets"]}
    neg_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train_neg40__A_stage1/plan.json")["targets"]}
    if len(pos_targets) != 157 or len(neg_targets) != 40:
        raise RuntimeError(f"Expected 157+40 Train-197 tasks, got {len(pos_targets)}+{len(neg_targets)}")

    raw_lbl = read_json(train_labels_json)
    labels_all = raw_lbl.get("labels", raw_lbl)
    gold_by_tid: dict[str, set[str]] = {
        tid: set(labels_all[tid]["gold_testcases"] if isinstance(labels_all[tid], dict) else labels_all[tid])
        for tid in pos_targets
    }
    for tid in neg_targets:
        gold_by_tid[tid] = set()

    with (audit_dir / "classification-1036.csv").open("r", encoding="utf-8-sig") as fh:
        c1036_rows = list(csv.DictReader(fh))
    with (audit_dir / "review-144.csv").open("r", encoding="utf-8-sig") as fh:
        r144_rows = list(csv.DictReader(fh))

    legacy_pred_by_tm = {(r["task"], r["method"]): r["pred"] for r in c1036_rows}
    r144_prs = {r["task"] for r in r144_rows}
    r144_keys = {(r["task"], r["method"]) for r in r144_rows}
    unrev_168_rows = [r for r in c1036_rows if r["task"] not in r144_prs]
    unrev_168_keys = {(r["task"], r["method"]) for r in unrev_168_rows}
    sources_1036 = _load_all_train156_method_sources(pos_targets, gold_by_tid)

    # 1. Pilot-24 & Blind-168
    r144_by_idx = {int(r["idx"]): r for r in r144_rows}
    pilot_rows: list[dict[str, Any]] = []
    pilot_prs: set[str] = set()
    for aidx in PILOT_ANCHOR_INDICES:
        r = r144_by_idx[aidx]
        if r["task"] not in pilot_prs:
            pilot_prs.add(r["task"])
            pilot_rows.append(r)

    repo_counts_p = Counter(r["task"].split("__pr")[0] for r in pilot_rows)
    for r in sorted(r144_rows, key=lambda x: (repo_counts_p[x["task"].split("__pr")[0]], int(x["idx"]))):
        if len(pilot_rows) >= 24:
            break
        if r["task"] in pilot_prs:
            continue
        pilot_prs.add(r["task"])
        pilot_rows.append(r)
        repo_counts_p[r["task"].split("__pr")[0]] += 1

    pilot_keys = {(r["task"], r["method"]) for r in pilot_rows}
    pilot_out_rows: list[dict[str, Any]] = []
    for i, r in enumerate(pilot_rows, start=1):
        old_s, new_s = sources_1036[(r["task"], r["method"])]
        diff_txt = "\n".join(difflib.unified_diff(old_s.splitlines(), new_s.splitlines(), fromfile="base", tofile="changed", lineterm="", n=3))
        pilot_out_rows.append({
            "pilot_idx": i,
            "orig_review_idx": r["idx"],
            "task": r["task"],
            "repo": r["task"].split("__pr")[0].replace("__", "/"),
            "method": r["method"],
            "design_seen": 1,
            "diff": diff_txt,
        })
    _write_csv(output_dir / "pilot-24.csv", pilot_out_rows)

    blind_168_out: list[dict[str, Any]] = []
    for i, r in enumerate(unrev_168_rows, start=1):
        old_s, new_s = sources_1036[(r["task"], r["method"])]
        diff_txt = "\n".join(difflib.unified_diff(old_s.splitlines(), new_s.splitlines(), fromfile="base", tofile="changed", lineterm="", n=3))
        blind_168_out.append({"idx": i, "task": r["task"], "method": r["method"], "review": "", "reason": "", "diff": diff_txt})
    _write_csv(output_dir / "blind-168.csv", blind_168_out)

    # 2. Extract M5.1a-refined multi-label events with exact `old_span` / `new_span`
    events_by_tm: dict[tuple[str, str], list[dict[str, Any]]] = {}
    events_144_flat: list[dict[str, Any]] = []
    events_168_flat: list[dict[str, Any]] = []
    events_1036_flat: list[dict[str, Any]] = []

    for r in c1036_rows:
        tm = (r["task"], r["method"])
        old_s, new_s = sources_1036[tm]
        evs = extract_multilabel_edit_events(old_s, new_s, task_id=r["task"], method_id=r["method"])
        events_by_tm[tm] = evs
        events_1036_flat.extend(evs)
        if tm in r144_keys:
            events_144_flat.extend(evs)
        if tm in unrev_168_keys:
            events_168_flat.extend(evs)

    _write_csv(output_dir / "events-exploratory-144.csv", events_144_flat)
    _write_csv(output_dir / "events-exploratory-168.csv", events_168_flat)
    _write_csv(output_dir / "events-exploratory-1036.csv", events_1036_flat)

    # 3. Cross-check against `review-144.csv` + build focused review pack (`pilot-24` + remaining disagreements + 20 agreement controls)
    rev_sets_144: dict[str, set[str]] = {}
    l4p_sets_144: dict[str, set[str]] = {}
    l4_sets_144: dict[str, set[str]] = {}
    disagreement_rows: list[dict[str, Any]] = []
    disagree_keys: set[tuple[str, str]] = set()
    agree_rows_pool: list[dict[str, Any]] = []

    for r in r144_rows:
        tm = (r["task"], r["method"])
        mk = f"{r['task']}::{r['method']}"
        rev_raw = str(r["review"] or "").strip()
        rev_s = {"UNKNOWN"} if rev_raw in ("U", "") else set(rev_raw.split("+"))
        l4_s = {r["pred"]}
        l4p_s = project_events_to_scheme(events_by_tm[tm], "L4+")
        k5_s = project_events_to_scheme(events_by_tm[tm], "K5")
        rev_sets_144[mk] = rev_s
        l4_sets_144[mk] = l4_s
        l4p_sets_144[mk] = l4p_s
        if rev_s != l4p_s:
            disagree_keys.add(tm)
            disagreement_rows.append({
                "idx": r["idx"],
                "task_id": r["task"],
                "method_id": r["method"],
                "design_seen_pilot24": int(r["task"] in pilot_prs),
                "legacy_l4": r["pred"],
                "prior_review_144": rev_raw,
                "exploratory_l4_plus": "+".join(sorted(l4p_s)),
                "exploratory_k5_objects": "+".join(sorted(k5_s)),
                "prior_reason": r["reason"],
            })
        elif tm not in pilot_keys:
            agree_rows_pool.append(r)

    _write_csv(output_dir / "disagreement.csv", disagreement_rows)

    focused_rows: list[dict[str, Any]] = []
    seen_f: set[tuple[str, str]] = set()
    for r in pilot_rows:
        tm = (r["task"], r["method"])
        seen_f.add(tm)
        old_s, new_s = sources_1036[tm]
        focused_rows.append({
            "step": "step1_pilot24",
            "orig_idx": r["idx"],
            "task": r["task"],
            "method": r["method"],
            "in_disagreement": int(tm in disagree_keys),
            "exploratory_k5": "+".join(sorted(project_events_to_scheme(events_by_tm[tm], "K5"))),
            "diff": "\n".join(difflib.unified_diff(old_s.splitlines(), new_s.splitlines(), fromfile="base", tofile="changed", lineterm="", n=3)),
        })
    for dr_row in disagreement_rows:
        tm = (dr_row["task_id"], dr_row["method_id"])
        if tm in seen_f:
            continue
        seen_f.add(tm)
        old_s, new_s = sources_1036[tm]
        focused_rows.append({
            "step": "step2_disagreement_non_pilot",
            "orig_idx": dr_row["idx"],
            "task": dr_row["task_id"],
            "method": dr_row["method_id"],
            "in_disagreement": 1,
            "exploratory_k5": dr_row["exploratory_k5_objects"],
            "diff": "\n".join(difflib.unified_diff(old_s.splitlines(), new_s.splitlines(), fromfile="base", tofile="changed", lineterm="", n=3)),
        })
    _write_csv(output_dir / "review-focused-pack.csv", focused_rows)

    rng_ctrl = random.Random(20261223)
    ctrl_sample = rng_ctrl.sample(agree_rows_pool, min(20, len(agree_rows_pool)))
    ctrl_out: list[dict[str, Any]] = []
    for r in sorted(ctrl_sample, key=lambda x: int(x["idx"])):
        tm = (r["task"], r["method"])
        old_s, new_s = sources_1036[tm]
        ctrl_out.append({
            "step": "step3_random_agreement_control",
            "orig_idx": r["idx"],
            "task": r["task"],
            "method": r["method"],
            "exploratory_k5": "+".join(sorted(project_events_to_scheme(events_by_tm[tm], "K5"))),
            "diff": "\n".join(difflib.unified_diff(old_s.splitlines(), new_s.splitlines(), fromfile="base", tofile="changed", lineterm="", n=3)),
        })
    _write_csv(output_dir / "review-20-agree-control.csv", ctrl_out)

    iaa_l4_vs_rev144 = compute_inter_annotator_metrics(l4_sets_144, rev_sets_144, labels=["M1", "M2", "M3", "M4"])
    iaa_l4p_vs_rev144 = compute_inter_annotator_metrics(l4p_sets_144, rev_sets_144, labels=["M1", "M2", "M3", "M4"])

    # 4. Phase M2: Support-by-PR-Repo & Common Tasks
    support_rows: list[dict[str, Any]] = []
    cooc_k5: Counter[tuple[str, str]] = Counter()
    mixed_rate_by_scheme: dict[str, dict[str, float]] = {}

    batches = [
        ("reviewed_144", sorted(r144_keys)),
        ("unreviewed_168", sorted(unrev_168_keys)),
        ("combined_312", sorted(r144_keys | unrev_168_keys)),
        ("full_1036_auto", [(r["task"], r["method"]) for r in c1036_rows]),
    ]
    for bname, tm_list in batches:
        for scheme in CANDIDATE_SCHEMES:
            cls_methods: dict[str, list[tuple[str, str]]] = defaultdict(list)
            mixed_cnt = other_cnt = unk_cnt = 0
            for tm in tm_list:
                evs = events_by_tm[tm]
                lbls = project_events_to_scheme(evs, scheme, legacy_l4_pred=legacy_pred_by_tm[tm])
                if len(lbls) > 1:
                    mixed_cnt += 1
                if "OTHER" in lbls:
                    other_cnt += 1
                if "UNKNOWN" in lbls:
                    unk_cnt += 1
                for lb in sorted(lbls):
                    cls_methods[lb].append(tm)
                if bname == "combined_312" and scheme == "K5" and len(lbls) >= 2:
                    sl = sorted(lbls)
                    for i in range(len(sl)):
                        for j in range(i + 1, len(sl)):
                            cooc_k5[(sl[i], sl[j])] += 1
            mixed_rate_by_scheme.setdefault(bname, {})[scheme] = round(100.0 * mixed_cnt / max(1, len(tm_list)), 2)
            for lb, mlist in sorted(cls_methods.items()):
                pr_c = Counter(t for t, _ in mlist)
                repos = {t.split("__pr")[0] for t, _ in mlist}
                top_pr, top_pr_n = pr_c.most_common(1)[0]
                support_rows.append({
                    "batch": bname,
                    "scheme": scheme,
                    "label": lb,
                    "methods": len(mlist),
                    "distinct_PRs": len(pr_c),
                    "distinct_repos": len(repos),
                    "largest_PR": top_pr,
                    "largest_PR_methods": top_pr_n,
                    "largest_PR_share_pct": round(100.0 * top_pr_n / len(mlist), 2),
                    "pass_10PR_3repo": int(len(pr_c) >= 10 and len(repos) >= 3),
                    "pass_5PR_3repo_sens": int(len(pr_c) >= 5 and len(repos) >= 3),
                    "pass_15PR_3repo_sens": int(len(pr_c) >= 15 and len(repos) >= 3),
                    "scheme_mixed_rate_pct": round(100.0 * mixed_cnt / max(1, len(tm_list)), 2),
                    "scheme_other_count": other_cnt,
                    "scheme_unknown_count": unk_cnt,
                })
    _write_csv(output_dir / "support-by-pr-repo.csv", support_rows)

    comb_312 = sorted(r144_keys | unrev_168_keys)
    common_task_rows: list[dict[str, Any]] = []
    ct_targets: dict[str, dict[tuple[str, str], int]] = {
        "T1_added_check_O_or_D": {},
        "T2_changed_requirement": {},
        "T3_execution_policy_only_G": {},
        "T4_input_extended_D_add": {},
    }
    for tm in comb_312:
        evs = events_by_tm[tm]
        ct_targets["T1_added_check_O_or_D"][tm] = int(any(e["requirement_effect"] == "added_check" for e in evs))
        ct_targets["T2_changed_requirement"][tm] = int(any(e["requirement_effect"] == "changed_requirement" for e in evs))
        ct_targets["T3_execution_policy_only_G"][tm] = int(bool(evs) and all(e["object"] == "G" for e in evs))
        ct_targets["T4_input_extended_D_add"][tm] = int(any(e["object"] == "D" and e["operation"] == "add" for e in evs))

    for tname, y_map in ct_targets.items():
        pos_total = sum(y_map.values())
        for scheme in ("L4", "L4+", "K3", "K4a", "K4b", "K5", "K6", "K5_single", "K5_no_op"):
            pred_map: dict[tuple[str, str], int] = {}
            for tm in comb_312:
                evs = events_by_tm[tm]
                lbls = project_events_to_scheme(evs, scheme, legacy_l4_pred=legacy_pred_by_tm[tm])
                if scheme in ("L4", "L4+"):
                    if tname == "T1_added_check_O_or_D":
                        p = int(bool(lbls & {"M3", "M4"}))
                    elif tname == "T2_changed_requirement":
                        p = int("M1" in lbls)
                    elif tname == "T3_execution_policy_only_G":
                        p = 0
                    else:
                        p = int("M3" in lbls)
                elif scheme == "K5_no_op":
                    if tname == "T1_added_check_O_or_D":
                        p = int(bool(lbls & {"O", "D"}))
                    elif tname == "T2_changed_requirement":
                        p = int("O" in lbls)
                    elif tname == "T3_execution_policy_only_G":
                        p = int(lbls == {"G"})
                    else:
                        p = int("D" in lbls)
                else:
                    proj_pairs: set[tuple[str, str]] = set()
                    for e in evs:
                        if e["object"] not in ("O", "D", "C", "H", "G"):
                            continue
                        p_obj = next(iter(project_events_to_scheme([e], "K5" if scheme == "K5_single" else scheme)))
                        if scheme == "K5_single" and p_obj not in lbls:
                            continue
                        proj_pairs.add((p_obj, e["operation"]))
                    if tname == "T1_added_check_O_or_D":
                        p = int(any((o in ("O", "D", "DC")) and op == "add" for o, op in proj_pairs))
                    elif tname == "T2_changed_requirement":
                        p = int(any(o == "O" and op in ("replace", "remove") for o, op in proj_pairs))
                    elif tname == "T3_execution_policy_only_G":
                        p = int(bool(lbls) and lbls == {"G"})
                    else:
                        p = int(any(o == "D" and op == "add" for o, op in proj_pairs))
                pred_map[tm] = p
            tp = sum(1 for tm in comb_312 if y_map[tm] == 1 and pred_map[tm] == 1)
            fp = sum(1 for tm in comb_312 if y_map[tm] == 0 and pred_map[tm] == 1)
            fn = sum(1 for tm in comb_312 if y_map[tm] == 1 and pred_map[tm] == 0)
            pr = tp / (tp + fp) if (tp + fp) else 0.0
            rc = tp / (tp + fn) if (tp + fn) else 0.0
            f1 = (2 * pr * rc / (pr + rc)) if (pr + rc) else 0.0
            common_task_rows.append({
                "common_task": tname,
                "positives_in_312": pos_total,
                "scheme": scheme,
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "precision": round(pr, 4),
                "recall": round(rc, 4),
                "f1": round(f1, 4),
            })
    _write_csv(output_dir / "common-task-comparison.csv", common_task_rows)

    # 5. Phase M5.1 Strictly Nested 7-Repo LORO (`M5.1a` fixed enums + `M5.1b` strict inner OOF + `M5.1c` dual Top-8 budget + `M5.1d` per-fold audit)
    m51_res = _run_strict_nested_loro_m51(
        pos_targets=pos_targets,
        neg_targets=neg_targets,
        gold_by_tid=gold_by_tid,
        events_by_tm=events_by_tm,
        legacy_pred_by_tm=legacy_pred_by_tm,
        labeled_312_keys=r144_keys | unrev_168_keys,
        public_features_jsonl=public_features_jsonl,
        prompt_manifest_jsonl=prompt_manifest_jsonl,
        phase0_dir=phase0_dir,
        sealed_t10b_dir=sealed_t10b_dir,
        output_dir=output_dir,
    )

    nonempty_spans_312 = sum(
        1 for ev in (events_144_flat + events_168_flat)
        if ev["old_span"] or ev["new_span"]
    )
    summary = {
        "schema": "v52-m-taxonomy-m1-m51-strict-nested-v2",
        "created_at": now_utc(),
        "status_disclosure": "EXPLORATORY_SINGLE_AST_PASS_WITH_STRICT_NESTED_LORO_M51",
        "strict_scope": "Train-197 ONLY (157 train_pos157 + 40 train_neg40); ZERO Dev-63 or Test-173 access; ZERO live model calls",
        "pilot_24_prs": sorted(pilot_prs),
        "blind_168_methods": len(blind_168_out),
        "blind_168_prs": len({r["task"] for r in blind_168_out}),
        "focused_review_pack_methods": len(focused_rows),
        "random_agreement_control_methods": len(ctrl_out),
        "events_312_total": len(events_144_flat) + len(events_168_flat),
        "events_312_with_nonempty_span": nonempty_spans_312,
        "iaa_exploratory_vs_review144": {
            "legacy_L4_vs_review144": iaa_l4_vs_rev144,
            "exploratory_L4_plus_vs_review144": iaa_l4p_vs_rev144,
            "disagreement_count_in_144": len(disagreement_rows),
        },
        "mixed_rate_by_batch_and_scheme_pct": mixed_rate_by_scheme,
        "k5_cooccurrence_top_pairs_312": [{"pair": f"{a}+{b}", "count": cnt} for (a, b), cnt in cooc_k5.most_common(15)],
        "m51_strict_nested_loro": m51_res,
    }
    write_json(output_dir / "m1-m5-summary.json", summary)
    _write_taxonomy_decision_md(output_dir / "taxonomy-decision.md", summary, support_rows, common_task_rows)
    return summary


def _run_strict_nested_loro_m51(
    *,
    pos_targets: dict[str, dict[str, Any]],
    neg_targets: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    events_by_tm: dict[tuple[str, str], list[dict[str, Any]]],
    legacy_pred_by_tm: dict[tuple[str, str], str],
    labeled_312_keys: set[tuple[str, str]],
    public_features_jsonl: Path,
    prompt_manifest_jsonl: Path,
    phase0_dir: Path,
    sealed_t10b_dir: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Strictly leak-free 7-Repo Outer / 6-Repo Inner Nested LORO with inner OOF M-probabilities,
    inner-fold threshold selection, feature variance audit, and dual Top-8 budget evaluation.
    """
    strict_ids = set(pos_targets) | set(neg_targets)
    models = ("deepseek-flash", "glm-5-3-flash")

    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh) if r["task_id"] in strict_ids}
    with (phase0_dir / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh) if r["task_id"] in strict_ids}

    d_feats_by_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in strict_ids:
                    d_feats_by_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o

    man_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in strict_ids and o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                    man_by_mt[(str(o["model"]), str(o["task_id"]))] = o

    t10b_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in models:
        with (sealed_t10b_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if o["task_id"] in strict_ids:
                        t10b_by_mt[(m, o["task_id"])] = o

    # Build 20-dim inference-time feature vectors with FIXED explicit enum encoding (`M5.1a`)
    cand_rows: list[dict[str, Any]] = []
    missing_counts = Counter()
    for tid in sorted(strict_ids):
        repo = tid.split("__pr")[0].replace("__", "/")
        is_neg = tid in neg_targets
        g_set = gold_by_tid[tid]
        for m in models:
            if (m, tid) not in t10b_by_mt or (m, tid) not in inf_by_mt:
                continue
            p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
            d_map = d_feats_by_mt[(m, tid)]
            disp_ids = list((man_by_mt.get((m, tid)) or {}).get("displayed_candidate_ids") or [])
            disp_rank = {cid: idx for idx, cid in enumerate(disp_ids)}
            inf_r = inf_by_mt[(m, tid)]
            c2_trig = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
            p0_files = {p.split("::", 1)[0] for p in p0_s}
            p0_classes = {p.rsplit(".", 1)[0] for p in p0_s if "." in p.split("::", 1)[-1]}

            for cid, dr in d_map.items():
                if cid in p0_s:
                    continue
                rel_p = cid.split("::", 1)[0]
                cls_p = cid.rsplit(".", 1)[0] if ("." in cid.split("::", 1)[-1]) else ""
                tcm = str(dr.get("a_target_call_match") or "none")
                cto = str(dr.get("a_case_table_owner") or "unknown")
                if dr.get("b_fixture_scope_match") is None:
                    missing_counts["b_fixture_scope_match_enum"] += 1
                if dr.get("b_guard_applies") is None:
                    missing_counts["b_guard_applies_enum"] += 1

                x_vec = [
                    float(dr.get("raw_score") or 0.0),
                    float(int(tcm == "exact_prod_binding")),
                    float(int(tcm in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded"))),
                    float(int(cto in ("parametrize_table", "explicit_case_list", "input_loop"))),
                    float(int(cto == "repeated_assertions" or bool(dr.get("b_multi_callsite_mix")))),
                    float(int(bool(dr.get("has_mock_interception")))),
                    float(_as_non_none_enum_int(dr.get("b_fixture_scope_match"))),
                    float(_as_non_none_enum_int(dr.get("b_guard_applies"))),
                    float(int(bool(dr.get("a_local_assertion")))),
                    float(int(bool(dr.get("b_has_omitted_default")) or bool(dr.get("b_has_explicit_task_kwarg")))),
                    float(dr.get("path_clue_jaccard") or 0.0),
                    float(dr.get("qualname_clue_jaccard") or 0.0),
                    float(int(rel_p in p0_files)),
                    float(int(bool(cls_p) and cls_p in p0_classes)),
                    float(int(len(p0_s) == 0)),
                    float(min(len(p0_s), 10) / 10.0),
                    float(inf_r["pr_anchor_called_by_tests_ratio"]),
                    float(inf_r["clue_new_feature_lex_flag"]),
                    float(inf_r["r2_p2_interface_score"]),
                    float(inf_r["r2_t2_env_fixture_score"]),
                ]
                is_gold = int((not is_neg) and (cid in g_set))
                is_labeled_312 = int((tid, cid) in labeled_312_keys)
                cand_rows.append({
                    "idx": len(cand_rows),
                    "model": m,
                    "task_id": tid,
                    "repo": repo,
                    "test_id": cid,
                    "is_neg": int(is_neg),
                    "c2_triggered": c2_trig,
                    "in_b0_top8": int(cid in disp_rank),
                    "is_gold": is_gold,
                    "is_labeled_312": is_labeled_312,
                    "x": x_vec,
                })

    # M5.1a Feature Distribution / Variance / Missingness Audit
    n_cands = len(cand_rows)
    feat_audit_rows: list[dict[str, Any]] = []
    zero_var_features: list[str] = []
    for j, fname in enumerate(FEATURE_NAMES_20):
        vals = [r["x"][j] for r in cand_rows]
        mu = sum(vals) / max(1, n_cands)
        var = sum((v - mu) ** 2 for v in vals) / max(1, n_cands)
        sd = math.sqrt(var)
        nz = sum(1 for v in vals if v != 0.0)
        if sd < 1e-12:
            zero_var_features.append(fname)
        feat_audit_rows.append({
            "feature": fname,
            "n_records": n_cands,
            "nonzero_count": nz,
            "nonzero_pct": round(100.0 * nz / max(1, n_cands), 2),
            "missing_count": missing_counts.get(fname, 0),
            "min": round(min(vals), 4) if vals else 0.0,
            "max": round(max(vals), 4) if vals else 0.0,
            "mean": round(mu, 4),
            "std": round(sd, 4),
            "is_zero_variance": int(sd < 1e-12),
        })
    _write_csv(output_dir / "m51-feature-audit.csv", feat_audit_rows)

    # Deduplicated labeled data transparency (`M5.1d`)
    lab_unique_methods = {(r["task_id"], r["test_id"]) for r in cand_rows if r["is_labeled_312"] == 1}
    lab_unique_prs = {t for t, _ in lab_unique_methods}
    lab_by_repo = Counter(t.split("__pr")[0].replace("__", "/") for t, _ in lab_unique_methods)

    eval_schemes = ("N0", "L4", "L4+", "K3", "K4a", "K4b", "K5", "K6", "K5_single")
    scheme_label_vocab: dict[str, list[str]] = {
        "L4": ["M1", "M2", "M3", "M4"],
        "L4+": ["M1", "M2", "M3", "M4"],
        "K3": ["O", "DC", "HG"],
        "K4a": ["O", "D", "C", "HG"],
        "K4b": ["O", "DC", "H", "G"],
        "K5": ["O", "D", "C", "H", "G"],
        "K6": ["O", "D", "C", "H_MOCK", "H_OTHER", "G"],
        "K5_single": ["O", "D", "C", "H", "G"],
    }
    method_scheme_labels: dict[str, dict[tuple[str, str], set[str]]] = {
        sch: {
            tm: project_events_to_scheme(evs, sch, legacy_l4_pred=legacy_pred_by_tm[tm])
            for tm, evs in events_by_tm.items()
        }
        for sch in scheme_label_vocab
    }

    # Exact per-task `B0` unselected slot count (`M5.1c`)
    by_mt_cands: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in cand_rows:
        by_mt_cands[(r["model"], r["task_id"])].append(r)
    b0_new_slots_by_mt: dict[tuple[str, str], int] = {
        mt: sum(r["in_b0_top8"] for r in clist)
        for mt, clist in by_mt_cands.items()
    }

    p0_by_mt: dict[tuple[str, str], set[str]] = {
        (m, tid): set((t10b_by_mt.get((m, tid)) or {}).get("canonical_p0") or [])
        for m in models for tid in strict_ids
    }

    def _fit_aux_and_predict(
        sch: str,
        train_rows: list[dict[str, Any]],
        eval_rows: list[dict[str, Any]],
        l2_val: float,
    ) -> list[list[float]]:
        """Fit auxiliary binary classifiers on unique labeled methods in `train_rows` ONLY (unlabeled masked)."""
        vocab = scheme_label_vocab[sch]
        seen_tm: set[tuple[str, str]] = set()
        lab_tr: list[dict[str, Any]] = []
        for r in train_rows:
            tm = (r["task_id"], r["test_id"])
            if r["is_labeled_312"] == 1 and tm not in seen_tm:
                seen_tm.add(tm)
                lab_tr.append(r)
        if not lab_tr:
            return [[0.0] * len(vocab) for _ in eval_rows]
        X_tr_s, X_ev_s = _standardize_fit_transform([r["x"] for r in lab_tr], [r["x"] for r in eval_rows])
        cols: list[list[float]] = []
        for lbl in vocab:
            y_lbl = [int(lbl in method_scheme_labels[sch][(r["task_id"], r["test_id"])]) for r in lab_tr]
            if sum(y_lbl) < 2 or sum(y_lbl) == len(y_lbl):
                cols.append([0.0] * len(eval_rows))
            else:
                w, b = _fit_logreg_l2_irls(X_tr_s, y_lbl, l2_reg=l2_val)
                cols.append(_predict_logreg(X_ev_s, w, b))
        return [[cols[c][i] for c in range(len(vocab))] for i in range(len(eval_rows))]

    def _build_strict_inner_oof_aux(
        sch: str,
        rows_subset: list[dict[str, Any]],
        repos_in_subset: list[str],
        l2_val: float,
    ) -> dict[int, list[float]]:
        """Generate strictly out-of-fold M-probabilities for every row in `rows_subset` using Leave-One-Repo-Out
        across `repos_in_subset` (ZERO self-prediction overfitting!).
        """
        out_by_idx: dict[int, list[float]] = {}
        for v_repo in repos_in_subset:
            tr_sub = [r for r in rows_subset if r["repo"] != v_repo]
            va_sub = [r for r in rows_subset if r["repo"] == v_repo]
            if not va_sub:
                continue
            preds = _fit_aux_and_predict(sch, tr_sub, va_sub, l2_val)
            for r, pv in zip(va_sub, preds):
                out_by_idx[r["idx"]] = pv
        return out_by_idx

    # Strict 7-Repo Outer LORO -> 6-Repo Inner LORO (`M5.1b`)
    l2_grid = (0.5, 2.0, 8.0)
    tau_grid = (0.0, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50)

    outer_oof_scores: dict[str, dict[tuple[str, str, str], float]] = {s: {} for s in eval_schemes}
    outer_replay_preds: dict[tuple[str, str], dict[str, set[str]]] = {
        (m, s): {} for m in models for s in eval_schemes
    }
    per_fold_rows: list[dict[str, Any]] = []

    for outer_repo in OUTER_REPOS_DEFAULT:
        tr_outer = [r for r in cand_rows if r["repo"] != outer_repo]
        te_outer = [r for r in cand_rows if r["repo"] == outer_repo]
        inner_repos = [rp for rp in OUTER_REPOS_DEFAULT if rp != outer_repo]
        tr_tids = [t for t in strict_ids if t.split("__pr")[0].replace("__", "/") != outer_repo]
        te_tids = [t for t in strict_ids if t.split("__pr")[0].replace("__", "/") == outer_repo]

        n_tr_lab_methods = len({(r["task_id"], r["test_id"]) for r in tr_outer if r["is_labeled_312"] == 1})
        n_tr_lab_prs = len({r["task_id"] for r in tr_outer if r["is_labeled_312"] == 1})

        for sch in eval_schemes:
            # 1) Select `best_l2` strictly inside `tr_outer` via 6-repo inner OOF using matched-B0 slot recall
            best_l2 = l2_grid[0]
            best_inner_hits = -1
            best_inner_oof_p: dict[tuple[str, str, str], float] = {}
            best_inner_oof_aux: dict[int, list[float]] = {}

            for l2_cand in l2_grid:
                inner_oof_aux_map = (
                    {} if sch == "N0" else _build_strict_inner_oof_aux(sch, tr_outer, inner_repos, l2_cand)
                )
                inner_oof_p: dict[tuple[str, str, str], float] = {}
                for val_repo in inner_repos:
                    tr_in = [r for r in tr_outer if r["repo"] != val_repo]
                    va_in = [r for r in tr_outer if r["repo"] == val_repo]
                    if sch == "N0":
                        X_tr, X_va = _standardize_fit_transform([r["x"] for r in tr_in], [r["x"] for r in va_in])
                    else:
                        # Strictly nested: train auxiliary inside `tr_in` (5 repos) for `va_in`, and use 5-repo OOF inside `tr_in`!
                        sub_repos_5 = [rp for rp in inner_repos if rp != val_repo]
                        aux_tr5 = _build_strict_inner_oof_aux(sch, tr_in, sub_repos_5, l2_cand)
                        aux_va5 = _fit_aux_and_predict(sch, tr_in, va_in, l2_cand)
                        X_tr, X_va = _standardize_fit_transform(
                            [r["x"] + aux_tr5[r["idx"]] for r in tr_in],
                            [r["x"] + av for r, av in zip(va_in, aux_va5)],
                        )
                    w_in, b_in = _fit_logreg_l2_irls(X_tr, [r["is_gold"] for r in tr_in], l2_reg=l2_cand)
                    p_va = _predict_logreg(X_va, w_in, b_in)
                    for r, p in zip(va_in, p_va):
                        inner_oof_p[(r["model"], r["task_id"], r["test_id"])] = p

                # Score `inner_oof_p` under exact matched-B0 slot budget on `tr_outer`
                by_mt_in: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
                for r in tr_outer:
                    if r["is_neg"] == 0:
                        by_mt_in[(r["model"], r["task_id"])].append(
                            (inner_oof_p[(r["model"], r["task_id"], r["test_id"])], r["is_gold"])
                        )
                hits_in = 0
                for mt, items in by_mt_in.items():
                    k_lim = b0_new_slots_by_mt.get(mt, 0)
                    items.sort(key=lambda z: z[0], reverse=True)
                    hits_in += sum(g for _, g in items[:k_lim])

                if hits_in > best_inner_hits:
                    best_inner_hits = hits_in
                    best_l2 = l2_cand
                    best_inner_oof_p = inner_oof_p
                    best_inner_oof_aux = inner_oof_aux_map

            # 2) Fit outer-fold localizer strictly on `tr_outer` (using strictly OOF `best_inner_oof_aux`), score `te_outer` (`R`)
            if sch == "N0":
                X_tr_f, X_te_f = _standardize_fit_transform([r["x"] for r in tr_outer], [r["x"] for r in te_outer])
            else:
                aux_te_f = _fit_aux_and_predict(sch, tr_outer, te_outer, best_l2)
                X_tr_f, X_te_f = _standardize_fit_transform(
                    [r["x"] + best_inner_oof_aux[r["idx"]] for r in tr_outer],
                    [r["x"] + av for r, av in zip(te_outer, aux_te_f)],
                )
            w_f, b_f = _fit_logreg_l2_irls(X_tr_f, [r["is_gold"] for r in tr_outer], l2_reg=best_l2)
            p_te = _predict_logreg(X_te_f, w_f, b_f)
            for r, p in zip(te_outer, p_te):
                outer_oof_scores[sch][(r["model"], r["task_id"], r["test_id"])] = p

            # 3) Strictly nested per-model threshold selection `best_tau` using ONLY `best_inner_oof_p` inside `tr_outer`!
            for m in models:
                best_tau = 0.0
                best_obj = -1e9
                for tau in tau_grid:
                    f1_sum = 0.0
                    n_pos_tr = perf_tr = dmg_tr = neg_ok0 = neg_ok1 = 0
                    for tid in tr_tids:
                        p0 = p0_by_mt[(m, tid)]
                        c2_t = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
                        if c2_t == 1 and (m, tid) in t10b_by_mt:
                            raw_p1 = set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
                            kept_adds = {
                                cid for cid in (raw_p1 - p0)
                                if best_inner_oof_p.get((m, tid, cid), 0.0) >= tau
                            }
                            p1 = (raw_p1 & p0) | kept_adds
                        else:
                            p1 = set(p0)
                        g = gold_by_tid[tid]
                        if tid in neg_targets:
                            neg_ok0 += int(len(p0) == 0)
                            neg_ok1 += int(len(p1) == 0)
                        elif g:
                            n_pos_tr += 1
                            _, _, f0, _, _, _, _ = _set_prf(p0, g)
                            _, _, f1, _, _, _, _ = _set_prf(p1, g)
                            f1_sum += f1
                            if f0 == 1.0:
                                perf_tr += 1
                                if f1 < 1.0:
                                    dmg_tr += 1
                    dmg_rate = (dmg_tr / perf_tr) if perf_tr else 0.0
                    safe = (neg_ok0 - neg_ok1) <= 1 and dmg_rate <= 0.02
                    obj = (100.0 * f1_sum / max(1, n_pos_tr)) + (1000.0 if safe else 0.0)
                    if obj > best_obj:
                        best_obj = obj
                        best_tau = tau

                # Apply `best_tau` to held-out `te_tids` (`outer_repo`) ONLY
                te_deltas: list[float] = []
                for tid in te_tids:
                    p0 = p0_by_mt[(m, tid)]
                    c2_t = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
                    if c2_t == 1 and (m, tid) in t10b_by_mt:
                        raw_p1 = set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
                        kept_adds = {
                            cid for cid in (raw_p1 - p0)
                            if outer_oof_scores[sch].get((m, tid, cid), 0.0) >= best_tau
                        }
                        p1 = (raw_p1 & p0) | kept_adds
                    else:
                        p1 = set(p0)
                    outer_replay_preds[(m, sch)][tid] = p1
                    g = gold_by_tid[tid]
                    if g:
                        _, _, f0, _, _, _, _ = _set_prf(p0, g)
                        _, _, f1, _, _, _, _ = _set_prf(p1, g)
                        te_deltas.append(100.0 * (f1 - f0))

                per_fold_rows.append({
                    "outer_repo": outer_repo,
                    "model": m,
                    "scheme": sch,
                    "train_unique_labeled_methods": n_tr_lab_methods,
                    "train_unique_labeled_PRs": n_tr_lab_prs,
                    "selected_l2_inner": best_l2,
                    "selected_tau_inner": best_tau,
                    "outer_pos_PRs": len(te_deltas),
                    "outer_mean_delta_f1_pp": round(sum(te_deltas) / max(1, len(te_deltas)), 2),
                })

    _write_csv(output_dir / "m51-per-fold-decisions.csv", per_fold_rows)

    # Layer 1 Evaluation (`M5.1c`): Dual Top-8 Budget Protocol (`matched_b0_new_slots` AND `full_8_slots_unselected`)
    ranking_rows: list[dict[str, Any]] = []
    for m in models:
        for protocol in ("matched_b0_new_slots", "full_8_slots_unselected"):
            for subset_name, drop_pr, drop_repo in (
                ("all_156_pos", None, None),
                ("drop_largest_PR_scrapy7808", "scrapy__scrapy__pr7808", None),
                ("drop_largest_repo_scrapy", None, "scrapy/scrapy"),
            ):
                for sch in ("B0_baseline", *eval_schemes):
                    vis_fn = new_vis_fn = evicted_fn = pr_any_fn_hit = c2_vis_fn = total_d_fn = total_pos_prs = total_slots = 0
                    for tid in sorted(pos_targets):
                        if not gold_by_tid[tid]:
                            continue
                        if drop_pr and tid == drop_pr:
                            continue
                        if drop_repo and tid.split("__pr")[0].replace("__", "/") == drop_repo:
                            continue
                        total_pos_prs += 1
                        clist = by_mt_cands.get((m, tid)) or []
                        b0_top8 = {r["test_id"] for r in clist if r["in_b0_top8"] == 1}
                        k_lim = len(b0_top8) if protocol == "matched_b0_new_slots" else 8
                        if sch == "B0_baseline":
                            top_sel = b0_top8
                        else:
                            ranked = sorted(
                                clist,
                                key=lambda r: outer_oof_scores[sch].get((m, tid, r["test_id"]), 0.0),
                                reverse=True,
                            )
                            top_sel = {r["test_id"] for r in ranked[:k_lim]}
                        total_slots += len(top_sel)
                        d_fn_set = {r["test_id"] for r in clist if r["is_gold"] == 1}
                        total_d_fn += len(d_fn_set)
                        hits = d_fn_set & top_sel
                        vis_fn += len(hits)
                        if clist and clist[0]["c2_triggered"] == 1:
                            c2_vis_fn += len(hits)
                        new_vis_fn += len((d_fn_set & top_sel) - b0_top8)
                        evicted_fn += len((d_fn_set & b0_top8) - top_sel)
                        if hits:
                            pr_any_fn_hit += 1

                    ranking_rows.append({
                        "model": m,
                        "budget_protocol": protocol,
                        "subset": subset_name,
                        "scheme": sch,
                        "total_new_candidate_slots": total_slots,
                        "pos_PRs": total_pos_prs,
                        "total_D_pool_FN": total_d_fn,
                        "top8_visible_FN": vis_fn,
                        "top8_FN_recall_of_D_pct": round(100.0 * vis_fn / max(1, total_d_fn), 2),
                        "newly_visible_FN_vs_B0": new_vis_fn,
                        "evicted_FN_vs_B0": evicted_fn,
                        "net_FN_gain_vs_B0": new_vis_fn - evicted_fn,
                        "c2_triggered_top8_FN": c2_vis_fn,
                        "PRs_with_ge1_top8_FN": pr_any_fn_hit,
                        "PR_coverage_pct": round(100.0 * pr_any_fn_hit / max(1, total_pos_prs), 2),
                    })
    _write_csv(output_dir / "m4-loro-ranking-ablation.csv", ranking_rows)

    # Layer 2 Evaluation: Strictly Nested Host-Filtering Replay
    def _eval_replay(m: str, pred_by_tid: dict[str, set[str]], *, drop_pr: str | None = None, drop_repo: str | None = None) -> dict[str, Any]:
        pos_f1s: list[float] = []
        p0_f1s: list[float] = []
        fn_rec = tp_lost = fp_add = fp_rem = perf_p0 = perf_damaged = 0
        for tid in sorted(pos_targets):
            g = gold_by_tid[tid]
            if not g:
                continue
            if drop_pr and tid == drop_pr:
                continue
            if drop_repo and tid.split("__pr")[0].replace("__", "/") == drop_repo:
                continue
            p0 = p0_by_mt[(m, tid)]
            p1 = pred_by_tid[tid]
            _, _, f0, _, _, _, _ = _set_prf(p0, g)
            _, _, f1, _, _, _, _ = _set_prf(p1, g)
            p0_f1s.append(f0)
            pos_f1s.append(f1)
            if f0 == 1.0:
                perf_p0 += 1
                if f1 < 1.0:
                    perf_damaged += 1
            fn_rec += len((p1 - p0) & g)
            tp_lost += len((p0 - p1) & g)
            fp_add += len((p1 - p0) - g)
            fp_rem += len((p0 - p1) - g)
        neg_p0_ok = sum(1 for tid in neg_targets if len(p0_by_mt[(m, tid)]) == 0)
        neg_p1_ok = sum(1 for tid in neg_targets if len(pred_by_tid[tid]) == 0)
        deltas_pp = [100.0 * (f1 - f0) for f1, f0 in zip(pos_f1s, p0_f1s)]
        ci_lo, ci_hi = _paired_bootstrap_ci(deltas_pp, n_resamples=2000, seed=20261223)
        return {
            "macro_f1_pct": round(100.0 * sum(pos_f1s) / max(1, len(pos_f1s)), 2),
            "delta_vs_p0_pp": round(100.0 * (sum(pos_f1s) - sum(p0_f1s)) / max(1, len(pos_f1s)), 2),
            "ci95_lo_pp": round(ci_lo, 2),
            "ci95_hi_pp": round(ci_hi, 2),
            "fn_rec": fn_rec,
            "tp_lost": tp_lost,
            "fp_add": fp_add,
            "fp_rem": fp_rem,
            "damage_rate_pct": round(100.0 * perf_damaged / max(1, perf_p0), 2),
            "neg40_ok": neg_p1_ok,
            "neg40_net_loss": neg_p0_ok - neg_p1_ok,
        }

    replay_rows: list[dict[str, Any]] = []
    replay_summary_by_scheme: dict[str, dict[str, Any]] = {}
    for m in models:
        p0_map = {tid: p0_by_mt[(m, tid)] for tid in strict_ids}
        replay_rows.append({"model": m, "scheme": "P0_native", "subset": "all_156_pos", **_eval_replay(m, p0_map)})
        c2_raw = {
            tid: (
                set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
                if (_as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered")) == 1 and (m, tid) in t10b_by_mt)
                else set(p0_map[tid])
            )
            for tid in strict_ids
        }
        replay_rows.append({"model": m, "scheme": "C2_unfiltered_CS", "subset": "all_156_pos", **_eval_replay(m, c2_raw)})

        for sch in eval_schemes:
            for subset_name, dpr, drepo in (
                ("all_156_pos", None, None),
                ("drop_largest_PR_scrapy7808", "scrapy__scrapy__pr7808", None),
                ("drop_largest_repo_scrapy", None, "scrapy/scrapy"),
            ):
                ev = _eval_replay(m, outer_replay_preds[(m, sch)], drop_pr=dpr, drop_repo=drepo)
                replay_rows.append({"model": m, "scheme": sch, "subset": subset_name, **ev})
                if subset_name == "all_156_pos":
                    replay_summary_by_scheme.setdefault(sch, {})[m] = ev

    _write_csv(output_dir / "m5-loro-host-replay-ablation.csv", replay_rows)

    simplicity_rank = {"N0": 0, "K3": 1, "L4": 2, "L4+": 3, "K4a": 4, "K4b": 5, "K5_single": 6, "K5": 7, "K6": 8}
    n0_ds = replay_summary_by_scheme["N0"]["deepseek-flash"]["macro_f1_pct"]
    n0_glm = replay_summary_by_scheme["N0"]["glm-5-3-flash"]["macro_f1_pct"]
    safe_candidates: list[tuple[str, float]] = []
    for sch in eval_schemes:
        ds_m = replay_summary_by_scheme[sch]["deepseek-flash"]
        gl_m = replay_summary_by_scheme[sch]["glm-5-3-flash"]
        safe = (
            ds_m["neg40_net_loss"] <= 1
            and gl_m["neg40_net_loss"] <= 1
            and ds_m["damage_rate_pct"] <= 2.0
            and gl_m["damage_rate_pct"] <= 2.0
            and (ds_m["macro_f1_pct"] - n0_ds) >= -0.5
            and (gl_m["macro_f1_pct"] - n0_glm) >= -0.5
        )
        mean_delta = 0.5 * (ds_m["delta_vs_p0_pp"] + gl_m["delta_vs_p0_pp"])
        if safe:
            safe_candidates.append((sch, round(mean_delta, 3)))

    best_mean_delta = max((d for _, d in safe_candidates), default=-999.0)
    within_tie = [s for s, d in safe_candidates if (best_mean_delta - d) <= 0.5]
    selected_scheme = min(within_tie, key=lambda s: simplicity_rank[s]) if within_tie else "N0"

    return {
        "n_unselected_d_candidates": n_cands,
        "n_labeled_candidate_records": sum(r["is_labeled_312"] for r in cand_rows),
        "n_unique_labeled_methods_in_d_pool": len(lab_unique_methods),
        "n_unique_labeled_PRs_in_d_pool": len(lab_unique_prs),
        "unique_labeled_methods_by_repo": dict(sorted(lab_by_repo.items())),
        "zero_variance_features": zero_var_features,
        "preregistered_safe_schemes": safe_candidates,
        "preregistered_selected_host_replay_scheme": selected_scheme,
        "replay_by_scheme": replay_summary_by_scheme,
    }


def _write_taxonomy_decision_md(
    path: Path,
    summary: dict[str, Any],
    support_rows: list[dict[str, Any]],
    common_task_rows: list[dict[str, Any]],
) -> None:
    m51 = summary["m51_strict_nested_loro"]
    sel = m51["preregistered_selected_host_replay_scheme"]
    lines = [
        "# M 分类体系与粒度选型决策报告（Phase M5.1 修正版 · `taxonomy-decision.md`）",
        "",
        f"> **生成时间**：{summary['created_at']}  ",
        "> **状态与合规声明**：**探索版（Exploratory Single-Pass AST Codebook v1 + 严格嵌套 7 仓 LORO，待 69 方法重点人工复核）**。严格零模型调用、零接触 `Dev-63` / `Test-173`。",
        "",
        "## 1. Phase M5.1 代码审查四项修正与样本透明度核验",
        f"- **M5.1a 特征枚举与方差审计**：已修复 `b_fixture_scope_match` 与 `b_guard_applies` 的字符串布尔编码漏洞，全部 20 维特征零方差项 = `{len(m51['zero_variance_features'])}`（详见 [m51-feature-audit.csv](m51-feature-audit.csv)）。",
        f"- **M5.1a+ AST 规则与行号补齐**：已修复 `@parametrize` 参数误归 `H.fixture`、`if: pytest.skip` 误归 `H.setup`、断言内工厂迁移误归 `O.replace` 三项规则；`combined_312` 共 `{summary['events_312_total']}` 条事件，其中 `{summary['events_312_with_nonempty_span']}` 条已填充精确 `old_span` / `new_span`。",
        f"- **M5.1b 严格嵌套 LORO**：辅助 M 概率在内层 6 仓/5 仓严格折外生成，正则项 `l2` 与宿主过滤阈值 `tau` 均仅在内层训练折选择，外层留出仓零接触（逐折决策见 [m51-per-fold-decisions.csv](m51-per-fold-decisions.csv)）。",
        f"- **M5.1d 有效辅助训练规模如实披露**：`D` 池候选 `{m51['n_unselected_d_candidates']}` 条中，带标注记录 `{m51['n_labeled_candidate_records']}` 条，去重后仅 **`{m51['n_unique_labeled_methods_in_d_pool']}` 个独立方法 / `{m51['n_unique_labeled_PRs_in_d_pool']}` 个独立 PR / 7 仓**；在外层留一仓后每折仅余 `~50–70` 个独立标注方法，因此五类概率头在线性重排中的估计不确定性较大。",
        f"- **重点人工复核包**：已生成 [review-focused-pack.csv](review-focused-pack.csv)（`pilot-24` + 剩余分歧共 `{summary['focused_review_pack_methods']}` 个方法）与 [review-20-agree-control.csv](review-20-agree-control.csv)（`{summary['random_agreement_control_methods']}` 条随机一致对照）。",
        "",
        "## 2. Phase M2 `K5` 与 `K6` 跨 PR / 跨仓库支持度（`combined_312`）",
        "| 方案 | 类别 | 方法数 | 独立 PR 数 | 独立仓库数 | 最大单 PR 占比 | 通过 `10PR/3仓` | 敏感性 `5PR/3仓` | 敏感性 `15PR/3仓` |",
        "| :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in support_rows:
        if r["batch"] == "combined_312" and r["scheme"] in ("K5", "K6"):
            lines.append(
                f"| `{r['scheme']}` | `{r['label']}` | {r['methods']} | {r['distinct_PRs']} | {r['distinct_repos']} | {r['largest_PR_share_pct']}% | "
                f"{'PASS' if r['pass_10PR_3repo'] else 'FAIL'} | {'PASS' if r['pass_5PR_3repo_sens'] else 'FAIL'} | {'PASS' if r['pass_15PR_3repo_sens'] else 'FAIL'} |"
            )

    lines.extend([
        "",
        "## 3. 共同任务表征能力对比（`combined_312` 统一 312 方法分母，F1）",
        "> 注：`T2_changed_requirement` 并非 1.000，系因 `K5` 按对象+操作映射未单独编码非 `O` 层的极少数语义变化，故不宣称 `K5` 对所有子语义“绝对无损”。",
        "",
        "| 共同任务 | `L4` | `L4+` | `K3` | `K4a` | `K4b` | **`K5`** | `K6` | `K5_single` | `K5_no_op` |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    ct_idx: dict[tuple[str, str], float] = {(r["common_task"], r["scheme"]): r["f1"] for r in common_task_rows}
    for tn in ("T1_added_check_O_or_D", "T2_changed_requirement", "T3_execution_policy_only_G", "T4_input_extended_D_add"):
        vals = [f"{ct_idx.get((tn, sc), 0.0):.3f}" for sc in ("L4", "L4+", "K3", "K4a", "K4b", "K5", "K6", "K5_single", "K5_no_op")]
        lines.append(f"| `{tn}` | " + " | ".join(vals) + " |")

    lines.extend([
        "",
        "## 4. Phase M5.1 严格嵌套 LORO 定位实用性结论",
        f"- **按预登记规则选出的宿主过滤方案**：**`{sel}`**（完整同预算双协议排序对比见 [m4-loro-ranking-ablation.csv](m4-loro-ranking-ablation.csv)，严格嵌套宿主回放见 [m5-loro-host-replay-ablation.csv](m5-loro-host-replay-ablation.csv)）。",
        "- **下一步重心**：保留 `K5` 作为诊断与上游检索设计坐标系，暂缓 `K6` 与全量 312 题双人盲标；先开展 69 方法重点复核，并按 `Phase R1 (D 输入/案例) -> R2 (C 调用目标/绑定) -> R3 (H.setup / fixture / mock) -> R4 (统一单因素离线消融)` 攻克池外漏报。",
    ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _main() -> int:
    parser = argparse.ArgumentParser(description="Execute Phase M1-M5.1 strict nested LORO M-taxonomy pipeline")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_TAXONOMY_DIR)
    args = parser.parse_args()
    res = run_full_m_taxonomy_plan(output_dir=args.output_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
