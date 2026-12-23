"""Phase M1-M5 Multi-Label Test-Edit Taxonomy Design, Granularity Ablation (K3-K6), and 7-Repo Nested LORO Evaluation.

Implements `/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-m-taxonomy-design-20261223/plan.md` strictly offline
on `Train-197` (`157` `train_pos157` + `40` `train_neg40`; ZERO `Dev-63` or `Test-173` access; ZERO live model calls).

Key guarantees:
- **Exploratory honesty**: Automated codebook-v1 event annotations are explicitly tagged
  `annotator_id = ast_codebook_v1_exploratory` (never claimed as dual-human ground truth). The exact dual-annotator
  agreement engine (`compute_inter_annotator_metrics`) is provided and unit-tested for human adjudication.
- **Strict partition separation**: `blind-144.csv` (72 design/audit PRs, including `pilot-24.csv`) and `blind-168.csv`
  (84 previously unreviewed PRs) are stored and evaluated in physically separate tables.
- **Zero-leakage inference utility evaluation (Section 6.C)**: All `N0` vs `L4 / L4+ / K3 / K4a / K4b / K5 / K6`
  ranking and host-replay ablations use ONLY `(task.md, base source-index, public-features, sealed P0)` inside strict
  7-repo outer / 6-repo inner nested LORO cross-validation, masking unlabeled methods rather than treating them as zeros.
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
from pathlib import Path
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
    _strip_type_annotations_from_args,
)
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
    load_cached_source_index_payload,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence.source_index import dotted_expr  # type: ignore
from public_static_evidence.task_clues import extract_task_clues  # type: ignore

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
_GUARD_CALL_LEAVES: frozenset[str] = frozenset({
    "skip",
    "skipTest",
    "xfail",
    "simplefilter",
    "filterwarnings",
})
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


def _as_bool_int(val: Any) -> int:
    if isinstance(val, bool):
        return int(val)
    s = str(val or "").strip().lower()
    return 1 if s in ("1", "true", "yes") else 0


def _sha256_text(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8")).hexdigest()


def _normalize_unittest_assert_expr(stmt: ast.stmt) -> str | None:
    """Normalize common `unittest` and `pytest` assertions to a canonical semantic form so
    pure framework migrations (`self.assertEqual(a, b)` <-> `assert a == b`) are detected as `rewrite`.
    """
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


def _extract_parametrize_multisets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], bool]:
    """Return `(normalized_case_rows, has_dynamic_unenumerable_source)` from `@parametrize` decorators."""
    rows: list[str] = []
    dynamic = False
    for dec in fn.decorator_list:
        u = ast.unparse(dec).lower()
        if "parametrize" not in u and "data_provider" not in u:
            continue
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
    return rows, dynamic


def _extract_case_container_multisets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], bool]:
    """Return `(normalized_case_elements, has_dynamic)` from literal `for ... in [...]` or `cases = [...]`."""
    elems: list[str] = []
    dynamic = False
    for st in ast.walk(fn):
        if isinstance(st, ast.For) and isinstance(st.iter, (ast.List, ast.Tuple)) and len(st.iter.elts) >= 2:
            for e in st.iter.elts:
                elems.append(ast.unparse(e))
        elif isinstance(st, ast.Assign) and isinstance(st.value, (ast.List, ast.Tuple)) and len(st.value.elts) >= 2:
            for tgt in st.targets:
                if isinstance(tgt, ast.Name) and any(
                    k in tgt.id.lower() for k in ("case", "input", "data", "item", "example", "param", "url", "val", "test", "file")
                ):
                    for e in st.value.elts:
                        elems.append(ast.unparse(e))
    return elems, dynamic


def _extract_statement_buckets(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    """Decompose function AST into codebook-v1 event buckets without double-counting nested nodes."""
    oracles: list[tuple[str, str, str | None, int]] = []  # (subtype, raw_unparse, canon_norm, lineno)
    guards: list[tuple[str, str, int]] = []
    mock_setups: list[tuple[str, int]] = []
    calls: list[tuple[str, str, str, int]] = []  # (callee_leaf, arg_sig, full_unparse, lineno)
    setups: list[tuple[str, int]] = []
    assigns: dict[str, list[str]] = defaultdict(list)
    assert_refs: set[str] = set()
    callback_oracles: list[tuple[str, str | None, int]] = []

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

    def _visit(stmts: list[ast.stmt], *, in_callback: bool = False, is_root: bool = False) -> None:
        for idx, s in enumerate(stmts):
            if is_root and idx == 0 and isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant) and isinstance(s.value.value, str):
                continue
            ln = int(getattr(s, "lineno", 0) or 0)

            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)):
                _visit(list(s.body), in_callback=True, is_root=False)
                continue

            g_sub = _is_guard_stmt(s)
            if g_sub:
                guards.append((g_sub, ast.unparse(s), ln))
                continue

            if _is_assertion_or_expectation_stmt(s):
                u = ast.unparse(s)
                cn = _normalize_unittest_assert_expr(s)
                _collect_refs(s)
                if in_callback:
                    callback_oracles.append((u, cn, ln))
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
                        oracles.append((sub, "with_expect:" + ",".join(ast.unparse(it) for it in s.items), cn, ln))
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
                    oracles.append((sub, u, cn, ln))
                continue

            if isinstance(s, (ast.With, ast.AsyncWith)):
                hdr = "with " + ", ".join(ast.unparse(it) for it in s.items)
                if any(k in hdr.lower() for k in _MOCK_SETUP_KEYWORDS):
                    mock_setups.append((hdr, ln))
                elif "catch_warnings" in hdr.lower():
                    guards.append(("G.warning_filter", hdr, ln))
                else:
                    setups.append((hdr, ln))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                continue

            if isinstance(s, (ast.For, ast.AsyncFor)):
                setups.append((f"for {ast.unparse(s.target)} in {ast.unparse(s.iter)}", ln))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                continue
            if isinstance(s, ast.If):
                setups.append((f"if {ast.unparse(s.test)}", ln))
                _visit(list(s.body), in_callback=in_callback, is_root=False)
                _visit(list(s.orelse), in_callback=in_callback, is_root=False)
                continue
            if isinstance(s, ast.While):
                setups.append((f"while {ast.unparse(s.test)}", ln))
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
                mock_setups.append((u, ln))
                continue

            # Track variable assignments for indirect expected-value changes
            call_node: ast.Call | None = None
            if isinstance(s, ast.Assign):
                vu = ast.unparse(s.value)
                for tgt in s.targets:
                    if isinstance(tgt, ast.Name):
                        assigns[tgt.id].append(vu)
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
                arg_sig = (
                    f"pos={len(call_node.args)},kw={sorted(kw.arg or '**' for kw in call_node.keywords)}"
                )
                calls.append((lf, arg_sig, u, ln))
            else:
                setups.append((u, ln))

    _visit(list(fn.body), in_callback=False, is_root=True)

    # Decorators split into guard, runner, parametrize, other
    dec_guards: list[str] = []
    dec_runners: list[str] = []
    dec_other: list[str] = []
    for dec in fn.decorator_list:
        du = ast.unparse(dec)
        dl = du.lower()
        if "parametrize" in dl or "data_provider" in dl:
            continue
        if any(k in dl for k in _GUARD_DEC_KEYWORDS):
            dec_guards.append(du)
        elif any(k in dl for k in _RUNNER_DEC_KEYWORDS):
            dec_runners.append(du)
        else:
            dec_other.append(du)

    return {
        "oracles": oracles,
        "callback_oracles": callback_oracles,
        "guards": guards,
        "dec_guards": dec_guards,
        "dec_runners": dec_runners,
        "dec_other": dec_other,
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
    """Deterministically extract fine-grained multi-label edit events per `codebook-v1.md`."""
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
        old_sp: str = "",
        new_sp: str = "",
    ) -> None:
        events.append({
            "task_id": task_id,
            "method_id": method_id,
            "event_id": f"E{len(events) + 1:02d}",
            "annotator_id": annotator_id,
            "old_span": old_sp,
            "new_span": new_sp,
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
        )
        return events

    bo = _extract_statement_buckets(fn_old)
    bn = _extract_statement_buckets(fn_new)

    # 1. D — Data (`@parametrize` & literal case containers) with multiset retention
    p_old, p_dyn_o = _extract_parametrize_multisets(fn_old)
    p_new, p_dyn_n = _extract_parametrize_multisets(fn_new)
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
            _add_ev("D", "D.parametrize", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(removed_rows)} parametrize row(s)")
            _add_ev("D", "D.parametrize", "add", case_ret=ret, req_eff="added_check", note=f"added {len(added_rows)} parametrize row(s)")
        elif added_rows:
            _add_ev("D", "D.parametrize", "add", case_ret=ret, req_eff="added_check", note=f"added {len(added_rows)} parametrize row(s)")
        elif removed_rows:
            _add_ev("D", "D.parametrize", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(removed_rows)} parametrize row(s)")

    c_old, _ = _extract_case_container_multisets(fn_old)
    c_new, _ = _extract_case_container_multisets(fn_new)
    if c_old != c_new:
        co, cn = Counter(c_old), Counter(c_new)
        rem_c = list((co - cn).elements())
        add_c = list((cn - co).elements())
        if not rem_c and add_c:
            _add_ev("D", "D.case_container", "add", case_ret="all", req_eff="added_check", note=f"appended {len(add_c)} case container item(s)")
        elif rem_c and add_c:
            ret = "partial" if (co & cn) else "none"
            _add_ev("D", "D.case_container", "remove", case_ret=ret, req_eff="removed_check", note=f"removed {len(rem_c)} case item(s)")
            _add_ev("D", "D.case_container", "add", case_ret=ret, req_eff="added_check", note=f"added {len(add_c)} case item(s)")
        elif rem_c:
            _add_ev("D", "D.case_container", "remove", case_ret=("partial" if (co & cn) else "none"), req_eff="removed_check", note=f"removed {len(rem_c)} case item(s)")

    # 2. G — Guard (skip / xfail / warning_filter)
    g_old_all = [(s, u) for s, u, _ in bo["guards"]] + [("G.skip" if "skip" in d.lower() else ("G.xfail" if "xfail" in d.lower() else "G.warning_filter"), d) for d in bo["dec_guards"]]
    g_new_all = [(s, u) for s, u, _ in bn["guards"]] + [("G.skip" if "skip" in d.lower() else ("G.xfail" if "xfail" in d.lower() else "G.warning_filter"), d) for d in bn["dec_guards"]]
    if g_old_all != g_new_all:
        go_c, gn_c = Counter(g_old_all), Counter(g_new_all)
        rem_g = list((go_c - gn_c).elements())
        add_g = list((gn_c - go_c).elements())
        for sub_g in sorted({s for s, _ in add_g} | {s for s, _ in rem_g}):
            has_r = any(s == sub_g for s, _ in rem_g)
            has_a = any(s == sub_g for s, _ in add_g)
            op = "replace" if (has_r and has_a) else ("add" if has_a else "remove")
            _add_ev("G", sub_g, op, req_eff="execution_policy", note=f"guard {sub_g} {op}")

    # 3. O — Oracle (assertions, exceptions, warnings, mock_verify, callbacks, expected vars)
    o_old = bo["oracles"]
    o_new = bn["oracles"]
    o_old_raw = Counter((sub, u) for sub, u, _, _ in o_old)
    o_new_raw = Counter((sub, u) for sub, u, _, _ in o_new)
    if o_old_raw != o_new_raw:
        rem_o = list((o_old_raw - o_new_raw).elements())
        add_o = list((o_new_raw - o_old_raw).elements())
        # Check canonical unittest<->pytest equivalence on removed vs added
        rem_norms = Counter(cn for sub, u, cn, _ in o_old if (sub, u) in (o_old_raw - o_new_raw) and cn)
        add_norms = Counter(cn for sub, u, cn, _ in o_new if (sub, u) in (o_new_raw - o_old_raw) and cn)
        matched_rewrites = sum((rem_norms & add_norms).values())
        if matched_rewrites > 0:
            _add_ev("O", "O.assert", "rewrite", req_eff="same_requirement", note=f"{matched_rewrites} equivalent assert/raises framework rewrite(s)")
        net_rem = len(rem_o) - matched_rewrites
        net_add = len(add_o) - matched_rewrites
        # Emit per-subtype non-rewrite changes
        if net_rem > 0 and net_add > 0:
            sub_primary = add_o[0][0] if add_o else rem_o[0][0]
            _add_ev("O", sub_primary, "replace", req_eff="changed_requirement", note=f"modified/replaced oracle ({net_rem} removed, {net_add} added)")
            if net_add > net_rem:
                _add_ev("O", add_o[-1][0], "add", req_eff="added_check", note=f"net +{net_add - net_rem} additional oracle(s)")
        elif net_add > 0:
            for sub_o in sorted({s for s, _ in add_o}):
                _add_ev("O", sub_o, "add", req_eff="added_check", note=f"added {sub_o} check")
        elif net_rem > 0:
            for sub_o in sorted({s for s, _ in rem_o}):
                _add_ev("O", sub_o, "remove", req_eff="removed_check", note=f"removed {sub_o} check")

    # Callback nested oracles (e.g. idx 79)
    cb_old = Counter(u for u, _, _ in bo["callback_oracles"])
    cb_new = Counter(u for u, _, _ in bn["callback_oracles"])
    if cb_old != cb_new:
        if cb_old - cb_new and cb_new - cb_old:
            _add_ev("O", "O.callback", "replace", req_eff="changed_requirement", note="callback oracle modified/replaced")
        elif cb_new - cb_old:
            _add_ev("O", "O.callback", "add", req_eff="added_check", note="callback oracle added")
        else:
            _add_ev("O", "O.callback", "remove", req_eff="removed_check", note="callback oracle removed")

    # Indirect expected-value variable modifications referenced in assertions
    for vname in sorted(bo["assert_refs"]):
        if any(k in vname.lower() for k in _EXPECTED_VAR_HINTS):
            vo = bo["assigns"].get(vname) or []
            vn = bn["assigns"].get(vname) or []
            if vo and vn and vo != vn and not _is_subsequence(vo, vn):
                _add_ev("O", "O.expected_var", "replace", req_eff="changed_requirement", note=f"expected variable `{vname}` modified")
                break

    # 4. H — Harness (H.mock, H.runner, H.typing, H.fixture, H.setup)
    m_old = Counter(u for u, _ in bo["mock_setups"])
    m_new = Counter(u for u, _ in bn["mock_setups"])
    if m_old != m_new:
        op_m = "replace" if (m_old - m_new and m_new - m_old) else ("add" if (m_new - m_old) else "remove")
        _add_ev("H", "H.mock", op_m, req_eff="same_requirement", note=f"mock/monkeypatch setup {op_m}")

    if type(fn_old) is not type(fn_new) or bo["dec_runners"] != bn["dec_runners"]:
        _add_ev("H", "H.runner", "rewrite", req_eff="same_requirement", note="sync/async runner or decorator migration")

    sig_o_untyped = _strip_type_annotations_from_args(fn_old.args)
    sig_n_untyped = _strip_type_annotations_from_args(fn_new.args)
    sig_o_full = ast.unparse(fn_old.args) + ("->" + ast.unparse(fn_old.returns) if fn_old.returns else "")
    sig_n_full = ast.unparse(fn_new.args) + ("->" + ast.unparse(fn_new.returns) if fn_new.returns else "")
    if sig_o_untyped != sig_n_untyped:
        op_f = "add" if len(sig_n_untyped) > len(sig_o_untyped) else "replace"
        _add_ev("H", "H.fixture", op_f, req_eff="same_requirement", note="test parameter/fixture signature updated")
    elif sig_o_full != sig_n_full:
        _add_ev("H", "H.typing", "add", req_eff="same_requirement", note="PEP-484 type annotations updated")

    # 5. C — Call (API target, arg binding, added standalone calls)
    c_old_list = [(lf, sig, u) for lf, sig, u, _ in bo["calls"]]
    c_new_list = [(lf, sig, u) for lf, sig, u, _ in bn["calls"]]
    if c_old_list != c_new_list:
        rem_calls = list((Counter(c_old_list) - Counter(c_new_list)).elements())
        add_calls = list((Counter(c_new_list) - Counter(c_old_list)).elements())
        old_leaves = Counter(lf for lf, _, _ in rem_calls)
        new_leaves = Counter(lf for lf, _, _ in add_calls)
        if rem_calls and add_calls:
            if old_leaves != new_leaves:
                _add_ev("C", "C.api_target", "replace", req_eff="same_requirement", note="target API/callee changed")
            else:
                old_sigs = Counter((lf, sig) for lf, sig, _ in rem_calls)
                new_sigs = Counter((lf, sig) for lf, sig, _ in add_calls)
                if old_sigs != new_sigs:
                    _add_ev("C", "C.arg_binding", "replace", req_eff="same_requirement", note="call argument binding/keywords changed")
                else:
                    # Same callee and same arg count/keywords -> literal input value changed (`D.literal_input`)
                    _add_ev("D", "D.literal_input", "replace", case_ret="none", req_eff="changed_requirement", note="call input literal values changed")
        elif add_calls:
            has_o_add = any(e["object"] == "O" and e["operation"] == "add" for e in events)
            _add_ev(
                "C",
                "C.api_target",
                "add",
                req_eff=("added_check" if has_o_add else "unknown"),
                note=f"added {len(add_calls)} call(s)",
                unc=("" if has_o_add else "call_added_without_explicit_oracle"),
            )
        elif rem_calls:
            _add_ev("C", "C.api_target", "remove", req_eff="removed_check", note=f"removed {len(rem_calls)} call(s)")

    # 6. Residual H.setup if setup statements changed and no H event yet (and no O.expected_var already explained it)
    s_old = Counter(u for u, _ in bo["setups"])
    s_new = Counter(u for u, _ in bn["setups"])
    if s_old != s_new and not any(e["object"] == "H" for e in events):
        op_s = "replace" if (s_old - s_new and s_new - s_old) else ("add" if (s_new - s_old) else "remove")
        _add_ev("H", "H.setup", op_s, req_eff="same_requirement", note=f"test setup/helper statements {op_s}")

    if not events:
        _add_ev("OTHER", "OTHER.formatting_or_comment", "rewrite", req_eff="same_requirement", note="formatting/comment/docstring only")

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
        # Independent multi-label legacy mapping without priority shadowing; positive M2 on C/H/G/O.rewrite
        out: set[str] = set()
        for e in events:
            obj, op, eff, ret = e["object"], e["operation"], e["requirement_effect"], e["case_retention"]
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
        # Pre-registered deterministic primary object order (first event in source/codebook order)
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


def _fit_logreg_l2(
    X: list[list[float]],
    y: list[int],
    *,
    l2_reg: float = 1.0,
    lr: float = 0.25,
    steps: int = 220,
) -> tuple[list[float], float]:
    """Deterministic pure-Python L2-regularized logistic regression with class-balanced weighting."""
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
    w = [0.0] * d
    b = math.log(pos / neg)

    for _ in range(steps):
        gw = [0.0] * d
        gb = 0.0
        for row, yi in zip(X, y):
            z = b + sum(wj * xj for wj, xj in zip(w, row))
            z = max(-25.0, min(25.0, z))
            p = 1.0 / (1.0 + math.exp(-z))
            sw = w_pos if yi == 1 else w_neg
            err = sw * (p - yi)
            gb += err
            for j in range(d):
                gw[j] += err * row[j]
        inv_n = 1.0 / n
        b -= lr * gb * inv_n
        for j in range(d):
            w[j] -= lr * (gw[j] * inv_n + l2_reg * w[j] * inv_n)
    return w, b


def _predict_logreg(X: list[list[float]], w: list[float], b: float) -> list[float]:
    out: list[float] = []
    for row in X:
        z = b + sum(wj * xj for wj, xj in zip(w, row))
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
    stds = [
        math.sqrt(sum((r[j] - means[j]) ** 2 for r in X_train) / n) or 1.0
        for j in range(d)
    ]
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
    """Load exact `(old_test, new_test)` source strings for all 1,036 Train-156 gold modified methods."""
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
            if tc is None:
                sources[(tid, gid)] = ("", "")
            else:
                sources[(tid, gid)] = (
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
    """Execute Phases M1, M2, and M4-M5 of `plan.md` strictly offline on `Train-197`."""
    output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Load Train-197 targets & verify exact alignment with `classification-1036.csv` and `review-144.csv`
    ds_s1 = stage1_root / "deepseek-flash"
    pos_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train157__A_stage1/plan.json")["targets"]}
    neg_targets = {t["task_id"]: t for t in read_json(ds_s1 / "train_neg40__A_stage1/plan.json")["targets"]}
    strict_train197 = frozenset(pos_targets) | frozenset(neg_targets)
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
    if len(r144_rows) != 144 or len(unrev_168_rows) != 168:
        raise RuntimeError(f"Expected 144 + 168 split, got {len(r144_rows)} + {len(unrev_168_rows)}")

    sources_1036 = _load_all_train156_method_sources(pos_targets, gold_by_tid)

    # 2. Build `pilot-24.csv` (24 distinct PRs from the 72 reviewed PRs) and `blind-168.csv` (84 unreviewed PRs)
    r144_by_idx = {int(r["idx"]): r for r in r144_rows}
    pilot_rows: list[dict[str, Any]] = []
    pilot_prs: set[str] = set()
    for aidx in PILOT_ANCHOR_INDICES:
        r = r144_by_idx[aidx]
        if r["task"] not in pilot_prs:
            pilot_prs.add(r["task"])
            pilot_rows.append(r)

    # Fill remaining to 24 distinct PRs balancing repos & legacy classes
    repo_counts_p = Counter(r["task"].split("__pr")[0] for r in pilot_rows)
    for r in sorted(r144_rows, key=lambda x: (repo_counts_p[x["task"].split("__pr")[0]], int(x["idx"]))):
        if len(pilot_rows) >= 24:
            break
        if r["task"] in pilot_prs:
            continue
        pilot_prs.add(r["task"])
        pilot_rows.append(r)
        repo_counts_p[r["task"].split("__pr")[0]] += 1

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
        blind_168_out.append({
            "idx": i,
            "task": r["task"],
            "method": r["method"],
            "review": "",
            "reason": "",
            "diff": diff_txt,
        })
    _write_csv(output_dir / "blind-168.csv", blind_168_out)

    # 3. Phase M1 Exploratory Multi-Label Event Extraction (strictly separated 144 vs 168 + full 1036)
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

    # Cross-check exploratory L4+ against `review-144.csv` (transparent disagreement log)
    rev_sets_144: dict[str, set[str]] = {}
    l4p_sets_144: dict[str, set[str]] = {}
    l4_sets_144: dict[str, set[str]] = {}
    disagreement_rows: list[dict[str, Any]] = []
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
    _write_csv(output_dir / "disagreement.csv", disagreement_rows)

    iaa_l4_vs_rev144 = compute_inter_annotator_metrics(l4_sets_144, rev_sets_144, labels=["M1", "M2", "M3", "M4"])
    iaa_l4p_vs_rev144 = compute_inter_annotator_metrics(l4p_sets_144, rev_sets_144, labels=["M1", "M2", "M3", "M4"])

    # 4. Phase M2: Support-by-PR-Repo & Granularity Ablation across all schemes on 312 (144 / 168 / 312 / 1036)
    support_rows: list[dict[str, Any]] = []
    cooc_k5: Counter[tuple[str, str]] = Counter()
    mixed_rate_by_scheme: dict[str, dict[str, float]] = {}

    batches = [
        ("reviewed_144", [tm for tm in sorted(r144_keys)]),
        ("unreviewed_168", [tm for tm in sorted(unrev_168_keys)]),
        ("combined_312", [tm for tm in sorted(r144_keys | unrev_168_keys)]),
        ("full_1036_auto", [(r["task"], r["method"]) for r in c1036_rows]),
    ]

    for bname, tm_list in batches:
        for scheme in CANDIDATE_SCHEMES:
            cls_methods: dict[str, list[tuple[str, str]]] = defaultdict(list)
            mixed_cnt = 0
            other_cnt = 0
            unk_cnt = 0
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

    # Common-Task Structural Representability on the exact same 312 methods (`combined_312`)
    comb_312 = sorted(r144_keys | unrev_168_keys)
    common_task_rows: list[dict[str, Any]] = []
    # Define 4 common tasks on `comb_312` from fine-grained events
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

    # Measure how faithfully each scheme's label space (with vs without operation) recovers each common task (exact F1 of best rule on scheme labels)
    for tname, y_map in ct_targets.items():
        pos_total = sum(y_map.values())
        for scheme in ("L4", "L4+", "K3", "K4a", "K4b", "K5", "K6", "K5_single", "K5_no_op"):
            # With operation unless scheme == K5_no_op or L4/L4+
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
                        p = 0  # L4/L4+ cannot isolate G from M2!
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
                    # Scheme object projection + operation preserved (except K5_single collapses multi-label to primary object)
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

    # 5. Phase M4-M5: Strict 7-Repo Nested LORO Same-Pool Ranking + Sealed Host-Replay Utility Ablation (Section 6.C)
    m4_m5_res = _run_section_6c_nested_loro_utility(
        pos_targets=pos_targets,
        neg_targets=neg_targets,
        gold_by_tid=gold_by_tid,
        events_by_tm=events_by_tm,
        legacy_pred_by_tm=legacy_pred_by_tm,
        labeled_312_keys=r144_keys | unrev_168_keys,
        public_features_jsonl=public_features_jsonl,
        prompt_manifest_jsonl=prompt_manifest_jsonl,
        source_index_cache_dir=source_index_cache_dir,
        phase0_dir=phase0_dir,
        sealed_t10b_dir=sealed_t10b_dir,
        output_dir=output_dir,
    )

    # 6. Write summary JSON & `taxonomy-decision.md`
    summary = {
        "schema": "v52-m-taxonomy-m1-m5-exploratory-v1",
        "created_at": now_utc(),
        "status_disclosure": "EXPLORATORY_SINGLE_AST_PASS_PENDING_DUAL_HUMAN_ADJUDICATION",
        "strict_scope": "Train-197 ONLY (157 train_pos157 + 40 train_neg40); ZERO Dev-63 or Test-173 access; ZERO live model calls",
        "pilot_24_prs": sorted(pilot_prs),
        "blind_168_methods": len(blind_168_out),
        "blind_168_prs": len({r["task"] for r in blind_168_out}),
        "iaa_exploratory_vs_review144": {
            "legacy_L4_vs_review144": iaa_l4_vs_rev144,
            "exploratory_L4_plus_vs_review144": iaa_l4p_vs_rev144,
            "disagreement_count_in_144": len(disagreement_rows),
        },
        "mixed_rate_by_batch_and_scheme_pct": mixed_rate_by_scheme,
        "k5_cooccurrence_top_pairs_312": [
            {"pair": f"{a}+{b}", "count": cnt}
            for (a, b), cnt in cooc_k5.most_common(15)
        ],
        "m4_m5_nested_loro_summary": m4_m5_res,
    }
    write_json(output_dir / "m1-m5-summary.json", summary)
    _write_taxonomy_decision_md(output_dir / "taxonomy-decision.md", summary, support_rows, common_task_rows)
    return summary


def _run_section_6c_nested_loro_utility(
    *,
    pos_targets: dict[str, dict[str, Any]],
    neg_targets: dict[str, dict[str, Any]],
    gold_by_tid: dict[str, set[str]],
    events_by_tm: dict[tuple[str, str], list[dict[str, Any]]],
    legacy_pred_by_tm: dict[tuple[str, str], str],
    labeled_312_keys: set[tuple[str, str]],
    public_features_jsonl: Path,
    prompt_manifest_jsonl: Path,
    source_index_cache_dir: Path,
    phase0_dir: Path,
    sealed_t10b_dir: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Execute Section 6.C zero-leakage 7-repo nested LORO ranking & sealed host-replay ablation."""
    strict_ids = set(pos_targets) | set(neg_targets)
    models = ("deepseek-flash", "glm-5-3-flash")

    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh) if r["task_id"] in strict_ids}
    with (phase0_dir / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh) if r["task_id"] in strict_ids}

    d_feats_by_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in strict_ids:
                    d_feats_by_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                    if o.get("tree_sha256"):
                        tree_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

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

    # Build purely public inference-time feature vector for every unselected `D`-pool candidate!
    # Strict anti-leakage: ONLY `(public_features, inference_features, sealed P0, base source_index)`!
    cand_rows: list[dict[str, Any]] = []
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
                x_vec = [
                    float(dr.get("raw_score") or 0.0),
                    float(int(tcm == "exact_prod_binding")),
                    float(int(tcm in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded"))),
                    float(int(cto in ("parametrize_table", "explicit_case_list", "input_loop"))),
                    float(int(cto == "repeated_assertions" or bool(dr.get("b_multi_callsite_mix")))),
                    float(int(bool(dr.get("has_mock_interception")))),
                    float(int(bool(dr.get("b_fixture_scope_match")))),
                    float(int(bool(dr.get("b_guard_applies")))),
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
                    "model": m,
                    "task_id": tid,
                    "repo": repo,
                    "test_id": cid,
                    "is_neg": int(is_neg),
                    "c2_triggered": c2_trig,
                    "in_b0_top8": int(cid in disp_rank),
                    "b0_rank": disp_rank.get(cid, 999),
                    "is_gold": is_gold,
                    "is_labeled_312": is_labeled_312,
                    "x": x_vec,
                })

    # Schemes evaluated in Section 6.C (`N0` + 8 taxonomy schemes)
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

    # Precompute method-level scheme label sets for all 1,036 modified methods
    method_scheme_labels: dict[str, dict[tuple[str, str], set[str]]] = {}
    for sch in scheme_label_vocab:
        method_scheme_labels[sch] = {
            tm: project_events_to_scheme(evs, sch, legacy_l4_pred=legacy_pred_by_tm[tm])
            for tm, evs in events_by_tm.items()
        }

    # Strict 7-Repo Outer LORO + 6-Repo Inner LOGO regularization selection (grouped by repo; same PR/both models never cross folds)
    l2_grid = (0.25, 1.0, 4.0)
    oof_scores: dict[str, dict[tuple[str, str, str], float]] = {s: {} for s in eval_schemes}

    def _build_aux_probs(
        sch: str,
        train_rows: list[dict[str, Any]],
        eval_rows: list[dict[str, Any]],
        l2_val: float,
    ) -> list[list[float]]:
        """Train auxiliary edit-type binary classifiers ONLY on labeled (`is_labeled_312 == 1`) modified methods in `train_rows`
        (unlabeled methods strictly masked, never treated as all-zero!).
        """
        vocab = scheme_label_vocab[sch]
        # Deduplicate by `(task_id, test_id)` inside train fold so both models don't duplicate training labels
        seen_tm: set[tuple[str, str]] = set()
        lab_train: list[dict[str, Any]] = []
        for r in train_rows:
            tm = (r["task_id"], r["test_id"])
            if r["is_labeled_312"] == 1 and tm not in seen_tm:
                seen_tm.add(tm)
                lab_train.append(r)

        X_tr_raw = [r["x"] for r in lab_train]
        X_ev_raw = [r["x"] for r in eval_rows]
        X_tr_s, X_ev_s = _standardize_fit_transform(X_tr_raw, X_ev_raw)

        aux_cols: list[list[float]] = []
        for lbl in vocab:
            y_lbl = [int(lbl in method_scheme_labels[sch][(r["task_id"], r["test_id"])]) for r in lab_train]
            if sum(y_lbl) < 2 or sum(y_lbl) == len(y_lbl):
                aux_cols.append([0.0] * len(eval_rows))
            else:
                w, b = _fit_logreg_l2(X_tr_s, y_lbl, l2_reg=l2_val, lr=0.2, steps=160)
                aux_cols.append(_predict_logreg(X_ev_s, w, b))
        return [[aux_cols[c][i] for c in range(len(vocab))] for i in range(len(eval_rows))]

    for outer_repo in OUTER_REPOS_DEFAULT:
        tr_outer = [r for r in cand_rows if r["repo"] != outer_repo]
        te_outer = [r for r in cand_rows if r["repo"] == outer_repo]
        inner_repos = [rp for rp in OUTER_REPOS_DEFAULT if rp != outer_repo]

        for sch in eval_schemes:
            # Select l2_reg via inner 6-repo LOGO maximizing Top-8 FN recall on `tr_outer`
            best_l2 = 1.0
            best_inner_hits = -1
            for l2_cand in l2_grid:
                inner_hits = 0
                for val_repo in inner_repos:
                    tr_in = [r for r in tr_outer if r["repo"] != val_repo]
                    va_in = [r for r in tr_outer if r["repo"] == val_repo]
                    if sch == "N0":
                        X_tr, X_va = _standardize_fit_transform([r["x"] for r in tr_in], [r["x"] for r in va_in])
                    else:
                        aux_tr = _build_aux_probs(sch, tr_in, tr_in, l2_cand)
                        aux_va = _build_aux_probs(sch, tr_in, va_in, l2_cand)
                        X_tr, X_va = _standardize_fit_transform(
                            [r["x"] + a for r, a in zip(tr_in, aux_tr)],
                            [r["x"] + a for r, a in zip(va_in, aux_va)],
                        )
                    w, b = _fit_logreg_l2(X_tr, [r["is_gold"] for r in tr_in], l2_reg=l2_cand, lr=0.2, steps=150)
                    preds = _predict_logreg(X_va, w, b)
                    by_mt_va: dict[tuple[str, str], list[tuple[float, int]]] = defaultdict(list)
                    for r, p in zip(va_in, preds):
                        if r["is_neg"] == 0:
                            by_mt_va[(r["model"], r["task_id"])].append((p, r["is_gold"]))
                    for items in by_mt_va.values():
                        items.sort(key=lambda z: z[0], reverse=True)
                        inner_hits += sum(g for _, g in items[:8])
                if inner_hits > best_inner_hits:
                    best_inner_hits = inner_hits
                    best_l2 = l2_cand

            # Fit final outer-fold model with `best_l2` and score `te_outer`
            if sch == "N0":
                X_tr_f, X_te_f = _standardize_fit_transform([r["x"] for r in tr_outer], [r["x"] for r in te_outer])
            else:
                aux_tr_f = _build_aux_probs(sch, tr_outer, tr_outer, best_l2)
                aux_te_f = _build_aux_probs(sch, tr_outer, te_outer, best_l2)
                X_tr_f, X_te_f = _standardize_fit_transform(
                    [r["x"] + a for r, a in zip(tr_outer, aux_tr_f)],
                    [r["x"] + a for r, a in zip(te_outer, aux_te_f)],
                )
            w_f, b_f = _fit_logreg_l2(X_tr_f, [r["is_gold"] for r in tr_outer], l2_reg=best_l2, lr=0.2, steps=180)
            p_te = _predict_logreg(X_te_f, w_f, b_f)
            for r, p in zip(te_outer, p_te):
                oof_scores[sch][(r["model"], r["task_id"], r["test_id"])] = p

    # Layer 1 Evaluation: Same-Pool `D` -> `Top-8` Ranking Comparison (Fixed `D` pool, `k=8`, `C2` trigger set)
    ranking_rows: list[dict[str, Any]] = []
    by_mt_cands: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for r in cand_rows:
        by_mt_cands[(r["model"], r["task_id"])].append(r)

    for m in models:
        for subset_name, drop_pr, drop_repo in (
            ("all_156_pos", None, None),
            ("drop_largest_PR_scrapy7808", "scrapy__scrapy__pr7808", None),
            ("drop_largest_repo_scrapy", None, "scrapy/scrapy"),
        ):
            for sch in ("B0_baseline", *eval_schemes):
                vis_fn = new_vis_fn = evicted_fn = vis_neg_dist = pr_any_fn_hit = 0
                c2_vis_fn = 0
                total_d_fn = 0
                total_pos_prs = 0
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
                    if sch == "B0_baseline":
                        top8 = b0_top8
                    else:
                        ranked = sorted(
                            clist,
                            key=lambda r: oof_scores[sch].get((m, tid, r["test_id"]), 0.0),
                            reverse=True,
                        )
                        top8 = {r["test_id"] for r in ranked[:8]}
                    d_fn_set = {r["test_id"] for r in clist if r["is_gold"] == 1}
                    total_d_fn += len(d_fn_set)
                    hits = d_fn_set & top8
                    vis_fn += len(hits)
                    if clist and clist[0]["c2_triggered"] == 1:
                        c2_vis_fn += len(hits)
                    new_vis_fn += len((d_fn_set & top8) - b0_top8)
                    evicted_fn += len((d_fn_set & b0_top8) - top8)
                    if hits:
                        pr_any_fn_hit += 1

                # Neg-40 visible distractors in Top-8 (always 0 gold, report mean score separation)
                if subset_name == "all_156_pos":
                    for tid in sorted(neg_targets):
                        clist = by_mt_cands.get((m, tid)) or []
                        vis_neg_dist += min(8, len(clist))

                ranking_rows.append({
                    "model": m,
                    "subset": subset_name,
                    "scheme": sch,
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

    # Layer 2 Evaluation: Fixed-Candidate Sealed Host-Filtering Replay (strictly on existing matched `C2` + `S+Repo+CS` arm outputs!)
    # For every task triggered by frozen `C2`, filter Stage-2 added methods `m in (P1 \ P0)` using out-of-fold probability `oof_scores[sch]`
    # with threshold tuned on inner 6-repo LOGO under the pre-registered safety constraints (`Neg-40` net loss <= 1/40, `Damage Rate` <= 2%).
    replay_rows: list[dict[str, Any]] = []
    tau_grid = (0.0, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50)

    def _eval_replay_predictions(
        m: str,
        pred_by_tid: dict[str, set[str]],
        p0_by_tid: dict[str, set[str]],
        *,
        drop_pr: str | None = None,
        drop_repo: str | None = None,
    ) -> dict[str, Any]:
        pos_f1s: list[float] = []
        p0_f1s: list[float] = []
        fn_rec = tp_lost = fp_add = fp_rem = 0
        perf_p0 = perf_damaged = 0
        for tid in sorted(pos_targets):
            g = gold_by_tid[tid]
            if not g:
                continue
            if drop_pr and tid == drop_pr:
                continue
            if drop_repo and tid.split("__pr")[0].replace("__", "/") == drop_repo:
                continue
            p0 = p0_by_tid[tid]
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
        neg_p0_ok = sum(1 for tid in neg_targets if len(p0_by_tid[tid]) == 0)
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

    replay_summary_by_scheme: dict[str, dict[str, Any]] = {}
    for m in models:
        p0_by_tid = {
            tid: set((t10b_by_mt.get((m, tid)) or {}).get("canonical_p0") or [])
            for tid in strict_ids
        }
        # Baseline 1: `P0`
        r_p0 = _eval_replay_predictions(m, p0_by_tid, p0_by_tid)
        replay_rows.append({"model": m, "scheme": "P0_native", "subset": "all_156_pos", **r_p0})

        # Baseline 2: `C2_unfiltered_CS` (sealed `C2` + `S+Repo+CS`, zero filtering)
        c2_raw_pred: dict[str, set[str]] = {}
        for tid in strict_ids:
            c2_t = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
            if c2_t == 1 and (m, tid) in t10b_by_mt:
                c2_raw_pred[tid] = set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
            else:
                c2_raw_pred[tid] = set(p0_by_tid[tid])
        r_c2 = _eval_replay_predictions(m, c2_raw_pred, p0_by_tid)
        replay_rows.append({"model": m, "scheme": "C2_unfiltered_CS", "subset": "all_156_pos", **r_c2})

        # Evaluated schemes (`N0` + `L4..K6` host-side OOF probability filtering on `C2` + `S+Repo+CS` additions)
        for sch in eval_schemes:
            pred_oof: dict[str, set[str]] = {}
            for outer_repo in OUTER_REPOS_DEFAULT:
                tr_tids = [t for t in strict_ids if t.split("__pr")[0].replace("__", "/") != outer_repo]
                te_tids = [t for t in strict_ids if t.split("__pr")[0].replace("__", "/") == outer_repo]

                # Tune tau strictly on `tr_tids` respecting pre-registered safety bounds
                best_tau = 0.0
                best_obj = -1e9
                for tau in tau_grid:
                    tr_pred: dict[str, set[str]] = {}
                    for tid in tr_tids:
                        p0 = p0_by_tid[tid]
                        c2_t = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
                        if c2_t == 1 and (m, tid) in t10b_by_mt:
                            raw_p1 = set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
                            kept_adds = {
                                cid for cid in (raw_p1 - p0)
                                if oof_scores[sch].get((m, tid, cid), 0.0) >= tau
                            }
                            tr_pred[tid] = (raw_p1 & p0) | kept_adds
                        else:
                            tr_pred[tid] = set(p0)
                    # Evaluate safety + mean F1 on `tr_tids`
                    f1_sum = 0.0
                    n_pos_tr = 0
                    perf_tr = dmg_tr = 0
                    neg_ok0 = neg_ok1 = 0
                    for tid in tr_tids:
                        g = gold_by_tid[tid]
                        if tid in neg_targets:
                            neg_ok0 += int(len(p0_by_tid[tid]) == 0)
                            neg_ok1 += int(len(tr_pred[tid]) == 0)
                        elif g:
                            n_pos_tr += 1
                            _, _, f0, _, _, _, _ = _set_prf(p0_by_tid[tid], g)
                            _, _, f1, _, _, _, _ = _set_prf(tr_pred[tid], g)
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

                for tid in te_tids:
                    p0 = p0_by_tid[tid]
                    c2_t = _as_bool_int(diag_by_mt.get((m, tid), {}).get("c2_triggered"))
                    if c2_t == 1 and (m, tid) in t10b_by_mt:
                        raw_p1 = set(t10b_by_mt[(m, tid)]["arms"]["S+Repo+CS"]["p1"])
                        kept_adds = {
                            cid for cid in (raw_p1 - p0)
                            if oof_scores[sch].get((m, tid, cid), 0.0) >= best_tau
                        }
                        pred_oof[tid] = (raw_p1 & p0) | kept_adds
                    else:
                        pred_oof[tid] = set(p0)

            for subset_name, dpr, drepo in (
                ("all_156_pos", None, None),
                ("drop_largest_PR_scrapy7808", "scrapy__scrapy__pr7808", None),
                ("drop_largest_repo_scrapy", None, "scrapy/scrapy"),
            ):
                ev = _eval_replay_predictions(m, pred_oof, p0_by_tid, drop_pr=dpr, drop_repo=drepo)
                replay_rows.append({"model": m, "scheme": sch, "subset": subset_name, **ev})
                if subset_name == "all_156_pos":
                    replay_summary_by_scheme.setdefault(sch, {})[m] = ev

    _write_csv(output_dir / "m5-loro-host-replay-ablation.csv", replay_rows)

    # Apply pre-registered selection rule across `eval_schemes` (simplicity order: N0 < K3 < L4 < K4a/K4b/L4+ < K5_single < K5 < K6)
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
        "n_unselected_d_candidates": len(cand_rows),
        "n_labeled_312_in_d_pool": sum(r["is_labeled_312"] for r in cand_rows),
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
    """Write `taxonomy-decision.md` synthesizing Phase M1, M2, and M4-M5 findings."""
    sel = summary["m4_m5_nested_loro_summary"]["preregistered_selected_host_replay_scheme"]
    lines = [
        "# M 分类体系与粒度选型决策报告（`taxonomy-decision.md`）",
        "",
        f"> **生成时间**：{summary['created_at']}  ",
        "> **状态声明**：**探索版（Exploratory Single-Pass AST Codebook v1，待双人独立人工盲标裁决）**。严格零调用、零接触 `Dev-63` / `Test-173`。",
        "",
        "## 1. Phase M1 样本隔离与标注基础设施核验",
        f"- **试标集**：`pilot-24.csv`（24 个独立 PR，已标记 `design_seen=1`，完整覆盖 `idx 13/20/30/35/43/78/79/97/104` 全部边界情形）。",
        f"- **未复核盲标集**：`blind-168.csv`（**{summary['blind_168_prs']} 个全新 PR / {summary['blind_168_methods']} 个方法**，与原 72 PR / 144 方法零 PR 交集，已隐去旧标签、模型输出与得分）。",
        f"- **与原 `review-144.csv` 对账（`L4` vs `L4+`）**：",
        f"  - 原单标签 `L4` 方法级集合 Jaccard = `{summary['iaa_exploratory_vs_review144']['legacy_L4_vs_review144']['mean_jaccard']}`，完全一致率 = `{summary['iaa_exploratory_vs_review144']['legacy_L4_vs_review144']['exact_match_rate']}`。",
        f"  - 探索多标签 `L4+` 方法级集合 Jaccard = `{summary['iaa_exploratory_vs_review144']['exploratory_L4_plus_vs_review144']['mean_jaccard']}`，完全一致率 = `{summary['iaa_exploratory_vs_review144']['exploratory_L4_plus_vs_review144']['exact_match_rate']}`（分歧样本共 `{summary['iaa_exploratory_vs_review144']['disagreement_count_in_144']}` 条，已全量落盘至 [disagreement.csv](disagreement.csv) 供人工裁决）。",
        "",
        "## 2. Phase M2 3 / 4 / 5 / 6 类粒度支持度与共同任务消融（`combined_312` 同分母）",
        "",
        "### 2.1 `K5` 与 `K6` 各类别跨 PR / 跨仓库支持度（`combined_312`，门槛：`≥10 PR` 且 `≥3 仓`）",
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
        "### 2.2 共同任务表征能力对比（`combined_312` 统一 312 方法分母，F1）",
        "| 共同任务 | `L4` | `L4+` | `K3` | `K4a` | `K4b` | **`K5`** | `K6` | `K5_single` | `K5_no_op` |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ])
    ct_idx: dict[tuple[str, str], float] = {(r["common_task"], r["scheme"]): r["f1"] for r in common_task_rows}
    for tn in ("T1_added_check_O_or_D", "T2_changed_requirement", "T3_execution_policy_only_G", "T4_input_extended_D_add"):
        vals = [f"{ct_idx.get((tn, sc), 0.0):.3f}" for sc in ("L4", "L4+", "K3", "K4a", "K4b", "K5", "K6", "K5_single", "K5_no_op")]
        lines.append(f"| `{tn}` | " + " | ".join(vals) + " |")

    lines.extend([
        "",
        "## 3. Phase M4-M5 零泄漏 7 仓嵌套 LORO 定位实用性结论",
        f"- **按预登记规则（`Neg-40` 净损 `≤1/40`、`Damage Rate ≤2%`、双模型较 `N0` 均不跌超 `0.5 pp`、`0.5 pp` 内优选更简方案）选出方案**：**`{sel}`**。",
        "- 详细同池 `Top-8` 排序增益见 [m4-loro-ranking-ablation.csv](m4-loro-ranking-ablation.csv)，固定输出宿主回放见 [m5-loro-host-replay-ablation.csv](m5-loro-host-replay-ablation.csv)。",
        "- **重要科学边界**：本轮仅完成探索性单通 AST 事件提取与离线回放；在完成 `blind-144.csv` + `blind-168.csv` 双人独立人工盲标与裁决前，不宣称任何 `K` 为最终部署最优类数，也不修改冻结的 `v5.2-HostVerified`。",
    ])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _main() -> int:
    parser = argparse.ArgumentParser(description="Execute Phase M1-M5 M-taxonomy plan offline on Train-197")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_TAXONOMY_DIR)
    args = parser.parse_args()
    res = run_full_m_taxonomy_plan(output_dir=args.output_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
