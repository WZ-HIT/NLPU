"""Deterministic fine-grained AST structural facts for v5.1.5 Gate 3 (T8b).

Strictly public, zero-oracle, read-only base AST extraction:
1. Multi-source case organization & assertion counts (parametrize rows, explicit input
   list lengths, independent assertion counts; stacked parametrize kept separate and
   NEVER multiplied into execution counts; dynamic/truncated sources recorded as None).
2. Assertion modes & direct target objects (membership, exact_count with verified
   operator + integer value + AST ref, equality, inequality, identity, isinstance,
   raises/warns; unknown/complex targets recorded as None).
3. Local assertion vs shared helper & callback paths (requires BOTH callsite AND
   definition AST refs; unresolved calls are never attributed).

Does NOT modify `structural_features.py` or B0/B3 ranking inputs.
Zero benchmark repository names, zero PR numbers, zero gold labels.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from typing import Any

from .analyzers import _find_ast_test_node
from .source_index import dotted_expr

FACT_RULE_VERSION = "v515-structural-facts-v1"

_MAX_ASSERTION_REFS = 20
_MAX_EXPLICIT_LIST_REFS = 10
_MAX_HELPER_REFS = 10
_MAX_CALLBACK_REFS = 10

_CALLBACK_KWARG_NAMES: frozenset[str] = frozenset({
    "callback",
    "errback",
    "cb",
    "func",
    "fn",
    "handler",
    "hook",
    "key",
    "validator",
    "predicate",
})
_CALLBACK_REG_CALLEES: frozenset[str] = frozenset({
    "addCallback",
    "addErrback",
    "addBoth",
    "add_done_callback",
    "connect",
    "register",
})


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_ref_id(
    model_profile: str,
    task_id: str,
    test_id: str,
    fact_kind: str,
    file_path: str,
    start_line: int,
    end_line: int,
    ordinal: int,
) -> str:
    raw = f"{model_profile}|{task_id}|{test_id}|{fact_kind}|{file_path}|{start_line}|{end_line}|{ordinal}"
    return "fr_" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _normalize_target_expr(node: ast.AST) -> str | None:
    """Return a clean deterministic target expression (max 80 chars) or None if complex/unknown."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        d = dotted_expr(node)
        return d if (d and len(d) <= 80) else None
    if isinstance(node, ast.Subscript):
        base = _normalize_target_expr(node.value)
        if base is None:
            return None
        sl = node.slice
        if isinstance(sl, ast.Constant) and isinstance(sl.value, (str, int)):
            rep = repr(sl.value)
            out = f"{base}[{rep}]"
            return out if len(out) <= 80 else None
        if isinstance(sl, ast.Name):
            out = f"{base}[{sl.id}]"
            return out if len(out) <= 80 else None
        return None
    if isinstance(node, ast.Call):
        fn = dotted_expr(node.func)
        leaf = fn.rsplit(".", 1)[-1] if fn else ""
        if leaf == "len" and len(node.args) == 1 and not node.keywords:
            return _normalize_target_expr(node.args[0])
        if leaf == "count" and isinstance(node.func, ast.Attribute):
            return _normalize_target_expr(node.func.value)
        if fn and len(fn) <= 60:
            return f"{fn}(...)"
        return None
    return None


def _const_int(node: ast.AST) -> int | None:
    """Return deterministic integer literal value (excluding bool) or None."""
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return int(node.value)
    if (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.USub)
        and isinstance(node.operand, ast.Constant)
        and type(node.operand.value) is int
    ):
        return -int(node.operand.value)
    return None


def _is_count_call(node: ast.AST) -> tuple[bool, str | None]:
    """Return `(True, direct_target)` if `node` is `len(X)` or `X.count(...)`."""
    if not isinstance(node, ast.Call):
        return False, None
    fn = dotted_expr(node.func)
    leaf = fn.rsplit(".", 1)[-1] if fn else ""
    if leaf == "len" and len(node.args) == 1 and not node.keywords:
        return True, _normalize_target_expr(node.args[0])
    if leaf == "count" and isinstance(node.func, ast.Attribute):
        return True, _normalize_target_expr(node.func.value)
    return False, None


def _op_str(op: ast.cmpop) -> str:
    mapping = {
        ast.Eq: "==",
        ast.NotEq: "!=",
        ast.Lt: "<",
        ast.LtE: "<=",
        ast.Gt: ">",
        ast.GtE: ">=",
        ast.In: "in",
        ast.NotIn: "not in",
        ast.Is: "is",
        ast.IsNot: "is not",
    }
    return mapping.get(type(op), type(op).__name__)


def _extract_parametrize_facts(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_node: ast.ClassDef | None,
) -> list[dict[str, Any]]:
    """Extract ALL `@parametrize` decorators independently (never multiplying stacked decorators)."""
    out: list[dict[str, Any]] = []
    sources: list[tuple[str, ast.expr]] = []
    if cls_node is not None:
        sources.extend(("class", d) for d in cls_node.decorator_list)
    sources.extend(("method", d) for d in fn_node.decorator_list)

    for scope, dec in sources:
        if not isinstance(dec, ast.Call):
            continue
        leaf = dotted_expr(dec.func).rsplit(".", 1)[-1]
        if leaf != "parametrize":
            continue
        # Find argvalues: positional arg[1] or keyword `argvalues`
        argvals: ast.expr | None = None
        if len(dec.args) >= 2:
            argvals = dec.args[1]
        else:
            for kw in dec.keywords:
                if kw.arg == "argvalues":
                    argvals = kw.value
                    break
        if isinstance(argvals, (ast.List, ast.Tuple)):
            has_starred = any(isinstance(e, ast.Starred) for e in argvals.elts)
            row_count: int | None = None if has_starred else len(argvals.elts)
            is_dynamic = has_starred
        else:
            row_count = None
            is_dynamic = True
        out.append({
            "scope": scope,
            "row_count": row_count,
            "is_dynamic": is_dynamic,
            "start_line": int(getattr(dec, "lineno", fn_node.lineno)),
            "end_line": int(getattr(dec, "end_lineno", getattr(dec, "lineno", fn_node.lineno)) or fn_node.lineno),
        })
    return out


def _extract_explicit_list_and_loop_facts(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract explicit literal input lists iterated in `for` loops AND dynamic `for` loops."""
    local_seqs: dict[str, tuple[int | None, bool, int, int]] = {}
    for st in fn_node.body:
        if isinstance(st, ast.Assign) and isinstance(st.value, (ast.List, ast.Tuple)):
            has_starred = any(isinstance(e, ast.Starred) for e in st.value.elts)
            n_el = None if has_starred else len(st.value.elts)
            sl = int(st.lineno)
            el = int(getattr(st, "end_lineno", sl) or sl)
            for tgt in st.targets:
                if isinstance(tgt, ast.Name):
                    local_seqs[tgt.id] = (n_el, has_starred, sl, el)

    explicit_lists: list[dict[str, Any]] = []
    dynamic_loops: list[dict[str, Any]] = []
    for node in ast.walk(fn_node):
        if not isinstance(node, ast.For):
            continue
        sl = int(node.lineno)
        el = int(getattr(node, "end_lineno", sl) or sl)
        it = node.iter
        if isinstance(it, (ast.List, ast.Tuple)):
            has_starred = any(isinstance(e, ast.Starred) for e in it.elts)
            if has_starred:
                dynamic_loops.append({"start_line": sl, "end_line": el, "kind": "starred_literal_loop"})
            else:
                explicit_lists.append({
                    "length": len(it.elts),
                    "source": "inline_for_iter",
                    "start_line": sl,
                    "end_line": el,
                })
        elif isinstance(it, ast.Name) and it.id in local_seqs:
            n_el, has_starred, asl, ael = local_seqs[it.id]
            if has_starred or n_el is None:
                dynamic_loops.append({"start_line": sl, "end_line": el, "kind": "starred_var_loop"})
            else:
                explicit_lists.append({
                    "length": n_el,
                    "source": "local_var_for_iter",
                    "start_line": asl,
                    "end_line": ael,
                })
        else:
            dynamic_loops.append({"start_line": sl, "end_line": el, "kind": "dynamic_iter_loop"})
    return explicit_lists, dynamic_loops


def _extract_detailed_assertions(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
) -> list[dict[str, Any]]:
    """Extract every AST assertion with kind, operator, direct target, exact count (if verified), and lines."""
    items: list[dict[str, Any]] = []

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assert):
            sl = int(node.lineno)
            el = int(getattr(node, "end_lineno", sl) or sl)
            test = node.test
            if isinstance(test, ast.Compare) and len(test.ops) == 1 and len(test.comparators) == 1:
                op = test.ops[0]
                op_s = _op_str(op)
                lhs = test.left
                rhs = test.comparators[0]
                if isinstance(op, ast.Eq):
                    l_is_cnt, l_tgt = _is_count_call(lhs)
                    r_is_cnt, r_tgt = _is_count_call(rhs)
                    if l_is_cnt:
                        cnt_val = _const_int(rhs)
                        items.append({
                            "kind": "exact_count",
                            "operator": op_s,
                            "direct_target": l_tgt,
                            "exact_count_value": cnt_val,
                            "start_line": sl,
                            "end_line": el,
                        })
                    elif r_is_cnt:
                        cnt_val = _const_int(lhs)
                        items.append({
                            "kind": "exact_count",
                            "operator": op_s,
                            "direct_target": r_tgt,
                            "exact_count_value": cnt_val,
                            "start_line": sl,
                            "end_line": el,
                        })
                    else:
                        items.append({
                            "kind": "equality",
                            "operator": op_s,
                            "direct_target": _normalize_target_expr(lhs),
                            "exact_count_value": None,
                            "start_line": sl,
                            "end_line": el,
                        })
                elif isinstance(op, ast.NotEq):
                    items.append({
                        "kind": "inequality",
                        "operator": op_s,
                        "direct_target": _normalize_target_expr(lhs),
                        "exact_count_value": None,
                        "start_line": sl,
                        "end_line": el,
                    })
                elif isinstance(op, (ast.In, ast.NotIn)):
                    items.append({
                        "kind": "membership",
                        "operator": op_s,
                        "direct_target": _normalize_target_expr(rhs),
                        "exact_count_value": None,
                        "start_line": sl,
                        "end_line": el,
                    })
                elif isinstance(op, (ast.Is, ast.IsNot)):
                    items.append({
                        "kind": "identity",
                        "operator": op_s,
                        "direct_target": _normalize_target_expr(lhs),
                        "exact_count_value": None,
                        "start_line": sl,
                        "end_line": el,
                    })
                else:
                    items.append({
                        "kind": "other",
                        "operator": op_s,
                        "direct_target": _normalize_target_expr(lhs),
                        "exact_count_value": None,
                        "start_line": sl,
                        "end_line": el,
                    })
            elif isinstance(test, ast.Call) and dotted_expr(test.func).rsplit(".", 1)[-1] == "isinstance":
                tgt = _normalize_target_expr(test.args[0]) if test.args else None
                items.append({
                    "kind": "isinstance_type",
                    "operator": "isinstance",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            else:
                items.append({
                    "kind": "other",
                    "operator": "assert_expr",
                    "direct_target": _normalize_target_expr(test),
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })

        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    leaf = dotted_expr(item.context_expr.func).rsplit(".", 1)[-1]
                    if leaf in {"raises", "assertRaises", "assertRaisesRegex"}:
                        sl = int(node.lineno)
                        el = int(getattr(node, "end_lineno", sl) or sl)
                        exc_tgt = _normalize_target_expr(item.context_expr.args[0]) if item.context_expr.args else None
                        items.append({
                            "kind": "raises_scope",
                            "operator": f"with:{leaf}",
                            "direct_target": exc_tgt,
                            "exact_count_value": None,
                            "start_line": sl,
                            "end_line": el,
                        })
                    elif leaf in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                        sl = int(node.lineno)
                        el = int(getattr(node, "end_lineno", sl) or sl)
                        w_tgt = _normalize_target_expr(item.context_expr.args[0]) if item.context_expr.args else None
                        items.append({
                            "kind": "warns_scope",
                            "operator": f"with:{leaf}",
                            "direct_target": w_tgt,
                            "exact_count_value": None,
                            "start_line": sl,
                            "end_line": el,
                        })

        elif isinstance(node, ast.Call):
            leaf = dotted_expr(node.func).rsplit(".", 1)[-1]
            if not (leaf.startswith("assert") or leaf in {"compare_figure", "check_figures_equal"}):
                continue
            low = leaf.lower()
            if low in {"assertraises", "assertraisesregex", "assertwarns", "assertwarnsregex"}:
                # Handled by `ast.With` if used as context manager; include if standalone call with >= 2 args
                if len(node.args) < 2:
                    continue
            sl = int(getattr(node, "lineno", fn_node.lineno))
            el = int(getattr(node, "end_lineno", sl) or sl)
            if low in {"assertin", "assertnotin"}:
                tgt = _normalize_target_expr(node.args[1]) if len(node.args) >= 2 else None
                items.append({
                    "kind": "membership",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            elif low in {"assertequal", "assertequals"} and len(node.args) >= 2:
                l_cnt, l_tgt = _is_count_call(node.args[0])
                r_cnt, r_tgt = _is_count_call(node.args[1])
                if l_cnt:
                    items.append({
                        "kind": "exact_count",
                        "operator": f"call:{leaf}",
                        "direct_target": l_tgt,
                        "exact_count_value": _const_int(node.args[1]),
                        "start_line": sl,
                        "end_line": el,
                    })
                elif r_cnt:
                    items.append({
                        "kind": "exact_count",
                        "operator": f"call:{leaf}",
                        "direct_target": r_tgt,
                        "exact_count_value": _const_int(node.args[0]),
                        "start_line": sl,
                        "end_line": el,
                    })
                else:
                    items.append({
                        "kind": "equality",
                        "operator": f"call:{leaf}",
                        "direct_target": _normalize_target_expr(node.args[0]),
                        "exact_count_value": None,
                        "start_line": sl,
                        "end_line": el,
                    })
            elif low in {"assertnotequal", "assertnotequals"}:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "inequality",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            elif "count" in low:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                cnt_v = _const_int(node.args[1]) if len(node.args) >= 2 else None
                items.append({
                    "kind": "exact_count",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": cnt_v,
                    "start_line": sl,
                    "end_line": el,
                })
            elif "isinstance" in low:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "isinstance_type",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            elif "equal" in low:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "equality",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            elif "raises" in low:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "raises_scope",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            elif "warns" in low:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "warns_scope",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })
            else:
                tgt = _normalize_target_expr(node.args[0]) if node.args else None
                items.append({
                    "kind": "other",
                    "operator": f"call:{leaf}",
                    "direct_target": tgt,
                    "exact_count_value": None,
                    "start_line": sl,
                    "end_line": el,
                })

    items.sort(key=lambda x: (x["start_line"], x["end_line"], x["kind"], x["operator"]))
    return items


def _index_local_defs(
    tree: ast.Module,
    cls_node: ast.ClassDef | None,
) -> tuple[dict[str, ast.FunctionDef | ast.AsyncFunctionDef], dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Index top-level functions and enclosing-class methods (plus nested defs) in the same file."""
    top_funcs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for st in tree.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_funcs[st.name] = st
    cls_methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    if cls_node is not None:
        for st in cls_node.body:
            if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                cls_methods[st.name] = st
    return top_funcs, cls_methods


def _extract_helpers_and_callbacks(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_node: ast.ClassDef | None,
    tree: ast.Module,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Resolve same-file / same-class shared helpers and callback paths with BOTH callsite & definition lines."""
    top_funcs, cls_methods = _index_local_defs(tree, cls_node)
    nested_defs: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
        st.name: st
        for st in fn_node.body
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef))
    }

    def _resolve_expr(expr: ast.expr) -> tuple[str, ast.FunctionDef | ast.AsyncFunctionDef] | None:
        if isinstance(expr, ast.Name):
            if expr.id in nested_defs:
                return f"{fn_node.name}.{expr.id}", nested_defs[expr.id]
            if expr.id in top_funcs and expr.id != fn_node.name:
                return expr.id, top_funcs[expr.id]
        elif (
            isinstance(expr, ast.Attribute)
            and isinstance(expr.value, ast.Name)
            and expr.value.id in {"self", "cls"}
            and cls_node is not None
            and expr.attr in cls_methods
            and expr.attr != fn_node.name
        ):
            return f"{cls_node.name}.{expr.attr}", cls_methods[expr.attr]
        return None

    helpers_seen: dict[tuple[str, int], dict[str, Any]] = {}
    callbacks_seen: dict[tuple[str, int], dict[str, Any]] = {}
    unresolved_local_calls = 0
    assertion_cache: dict[int, tuple[bool, list[str]]] = {}

    def _fn_assert_info(target_fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, list[str]]:
        key = id(target_fn)
        if key not in assertion_cache:
            det = _extract_detailed_assertions(target_fn)
            kinds = sorted({a["kind"] for a in det})
            assertion_cache[key] = (bool(det), kinds)
        return assertion_cache[key]

    for node in ast.walk(fn_node):
        if not isinstance(node, ast.Call):
            continue
        sl = int(getattr(node, "lineno", fn_node.lineno))
        el = int(getattr(node, "end_lineno", sl) or sl)

        # 1. Direct call to same-class or same-file helper
        resolved = _resolve_expr(node.func)
        if resolved is not None:
            h_name, h_node = resolved
            if not h_node.name.startswith("assert"):
                h_has_assert, h_kinds = _fn_assert_info(h_node)
                h_key = (h_name, sl)
                if h_key not in helpers_seen:
                    helpers_seen[h_key] = {
                        "helper_name": h_name,
                        "callsite_start_line": sl,
                        "callsite_end_line": el,
                        "def_start_line": int(h_node.lineno),
                        "def_end_line": int(getattr(h_node, "end_lineno", h_node.lineno) or h_node.lineno),
                        "helper_has_assertion": h_has_assert,
                        "helper_assert_kinds": h_kinds,
                    }
        else:
            # Count unresolved `self.xxx(...)` non-assert calls (e.g. inherited from base class)
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"self", "cls"}
                and not node.func.attr.startswith("assert")
            ):
                unresolved_local_calls += 1

        # 2. Callback references passed via keyword args (`callback=...`) or registration calls (`addCallback(...)`)
        callee_leaf = dotted_expr(node.func).rsplit(".", 1)[-1]
        for kw in node.keywords:
            if kw.arg and kw.arg in _CALLBACK_KWARG_NAMES:
                cb_res = _resolve_expr(kw.value)
                if cb_res is not None:
                    cb_name, cb_node = cb_res
                    cb_has_assert, cb_kinds = _fn_assert_info(cb_node)
                    cb_key = (cb_name, sl)
                    if cb_key not in callbacks_seen:
                        callbacks_seen[cb_key] = {
                            "callback_name": cb_name,
                            "kwarg_or_callee": f"kwarg:{kw.arg}",
                            "callsite_start_line": sl,
                            "callsite_end_line": el,
                            "def_start_line": int(cb_node.lineno),
                            "def_end_line": int(getattr(cb_node, "end_lineno", cb_node.lineno) or cb_node.lineno),
                            "callback_has_assertion": cb_has_assert,
                            "callback_assert_kinds": cb_kinds,
                        }
        if callee_leaf in _CALLBACK_REG_CALLEES and node.args:
            cb_res = _resolve_expr(node.args[0])
            if cb_res is not None:
                cb_name, cb_node = cb_res
                cb_has_assert, cb_kinds = _fn_assert_info(cb_node)
                cb_key = (cb_name, sl)
                if cb_key not in callbacks_seen:
                    callbacks_seen[cb_key] = {
                        "callback_name": cb_name,
                        "kwarg_or_callee": f"callee:{callee_leaf}",
                        "callsite_start_line": sl,
                        "callsite_end_line": el,
                        "def_start_line": int(cb_node.lineno),
                        "def_end_line": int(getattr(cb_node, "end_lineno", cb_node.lineno) or cb_node.lineno),
                        "callback_has_assertion": cb_has_assert,
                        "callback_assert_kinds": cb_kinds,
                    }

    helpers = sorted(helpers_seen.values(), key=lambda x: (x["callsite_start_line"], x["helper_name"]))
    callbacks = sorted(callbacks_seen.values(), key=lambda x: (x["callsite_start_line"], x["callback_name"]))
    return helpers, callbacks, unresolved_local_calls


def extract_task_structural_facts(
    *,
    workspace_dir: Path,
    model_profile: str,
    task_id: str,
    base_sha: str,
    candidate_test_ids: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract deterministic fine-grained structural facts and refs for `candidate_test_ids` from read-only `workspace_dir`.

    Returns `(fact_rows, fact_ref_rows)` — both strictly public, zero-oracle.
    """
    ast_cache: dict[str, tuple[ast.Module | None, str]] = {}
    fact_rows: list[dict[str, Any]] = []
    fact_refs: list[dict[str, Any]] = []

    def _get_tree(rel_path: str) -> tuple[ast.Module | None, str]:
        if rel_path not in ast_cache:
            fp = workspace_dir / rel_path
            if not fp.is_file():
                ast_cache[rel_path] = (None, "")
            else:
                sha = _file_sha256(fp)
                try:
                    tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=rel_path)
                except SyntaxError:
                    tree = None
                ast_cache[rel_path] = (tree, sha)
        return ast_cache[rel_path]

    for tid in candidate_test_ids:
        if "::" not in tid:
            continue
        rel_path, qualname = tid.split("::", 1)
        tree, fsha = _get_tree(rel_path)
        fn_node, cls_node = _find_ast_test_node(tree, qualname) if tree is not None else (None, None)

        ref_ord = 0

        def _add_ref(fact_kind: str, sl: int, el: int, detail: str = "") -> str:
            nonlocal ref_ord
            ref_ord += 1
            rid = _make_ref_id(model_profile, task_id, tid, fact_kind, rel_path, sl, el, ref_ord)
            fact_refs.append({
                "ref_id": rid,
                "rule_version": FACT_RULE_VERSION,
                "model_profile": model_profile,
                "task_id": task_id,
                "base_sha": base_sha,
                "test_id": tid,
                "fact_kind": fact_kind,
                "file_path": rel_path,
                "start_line": int(sl),
                "end_line": int(el),
                "file_sha256": fsha,
                "detail": detail,
            })
            return rid

        if fn_node is None or tree is None:
            fact_rows.append({
                "rule_version": FACT_RULE_VERSION,
                "model_profile": model_profile,
                "task_id": task_id,
                "base_sha": base_sha,
                "test_id": tid,
                "ast_resolved": False,
                "parametrize_decorator_count": 0,
                "parametrize_stacked": False,
                "parametrize_row_counts": [],
                "parametrize_max_rows_known": None,
                "parametrize_has_dynamic": False,
                "parametrize_ref_ids": [],
                "explicit_list_count": 0,
                "explicit_list_lengths": [],
                "explicit_list_max_len": None,
                "has_dynamic_input_loop": False,
                "explicit_list_ref_ids": [],
                "dynamic_loop_ref_ids": [],
                "assertion_count": 0,
                "assertions_truncated": False,
                "assert_kinds": [],
                "has_membership_assert": False,
                "has_exact_count_assert": False,
                "has_equality_assert": False,
                "exact_count_checks": [],
                "assert_direct_targets": [],
                "assertions": [],
                "has_local_assertion": False,
                "shared_helpers": [],
                "callback_paths": [],
                "unresolved_helper_calls": 0,
                "ownership_mode": "unresolved_or_none",
            })
            continue

        # Family 1: Multi-source case organization & independent assertion counts
        param_decs = _extract_parametrize_facts(fn_node, cls_node)
        param_ref_ids = [
            _add_ref(
                "parametrize_table",
                d["start_line"],
                d["end_line"],
                f"scope={d['scope']},rows={d['row_count']},dynamic={d['is_dynamic']}",
            )
            for d in param_decs
        ]
        param_counts = [d["row_count"] for d in param_decs]
        known_param_counts = [c for c in param_counts if c is not None]
        param_max_known = max(known_param_counts) if known_param_counts else None
        param_has_dyn = any(d["is_dynamic"] for d in param_decs)

        exp_lists, dyn_loops = _extract_explicit_list_and_loop_facts(fn_node)
        exp_ref_ids = [
            _add_ref(
                "explicit_input_list",
                d["start_line"],
                d["end_line"],
                f"source={d['source']},len={d['length']}",
            )
            for d in exp_lists[:_MAX_EXPLICIT_LIST_REFS]
        ]
        dyn_loop_ref_ids = [
            _add_ref("dynamic_input_loop", d["start_line"], d["end_line"], d["kind"])
            for d in dyn_loops[:_MAX_EXPLICIT_LIST_REFS]
        ]
        exp_lens = [int(d["length"]) for d in exp_lists]
        exp_max_len = max(exp_lens) if exp_lens else None

        # Family 2: Assertion modes & direct target objects
        det_asserts = _extract_detailed_assertions(fn_node)
        asserts_trunc = len(det_asserts) > _MAX_ASSERTION_REFS
        assert_entries: list[dict[str, Any]] = []
        exact_count_checks: list[dict[str, Any]] = []

        for a in det_asserts[:_MAX_ASSERTION_REFS]:
            fk = "exact_count_assertion" if a["kind"] == "exact_count" else "assertion"
            det_str = f"kind={a['kind']},op={a['operator']},target={a['direct_target'] or 'unknown'}"
            if a["exact_count_value"] is not None:
                det_str += f",count={a['exact_count_value']}"
            rid = _add_ref(fk, a["start_line"], a["end_line"], det_str)
            entry = {
                "kind": a["kind"],
                "operator": a["operator"],
                "direct_target": a["direct_target"],
                "exact_count_value": a["exact_count_value"],
                "ref_id": rid,
            }
            assert_entries.append(entry)
            if a["kind"] == "exact_count" and a["exact_count_value"] is not None:
                exact_count_checks.append({
                    "target": a["direct_target"],
                    "operator": a["operator"],
                    "count_value": a["exact_count_value"],
                    "ref_id": rid,
                })

        assert_kinds = sorted({a["kind"] for a in det_asserts})
        direct_targets = sorted({a["direct_target"] for a in det_asserts if a["direct_target"] is not None})

        # Family 3: Local check vs shared helpers & callback paths (BOTH callsite & definition refs)
        raw_helpers, raw_callbacks, unresolved_calls = _extract_helpers_and_callbacks(fn_node, cls_node, tree)
        helpers_out: list[dict[str, Any]] = []
        for h in raw_helpers[:_MAX_HELPER_REFS]:
            cs_rid = _add_ref("helper_callsite", h["callsite_start_line"], h["callsite_end_line"], h["helper_name"])
            df_rid = _add_ref("helper_definition", h["def_start_line"], h["def_end_line"], h["helper_name"])
            helpers_out.append({
                "helper_name": h["helper_name"],
                "callsite_ref_id": cs_rid,
                "definition_ref_id": df_rid,
                "helper_has_assertion": bool(h["helper_has_assertion"]),
                "helper_assert_kinds": list(h["helper_assert_kinds"]),
            })

        callbacks_out: list[dict[str, Any]] = []
        for cb in raw_callbacks[:_MAX_CALLBACK_REFS]:
            cs_rid = _add_ref(
                "callback_callsite",
                cb["callsite_start_line"],
                cb["callsite_end_line"],
                f"{cb['kwarg_or_callee']}->{cb['callback_name']}",
            )
            df_rid = _add_ref("callback_definition", cb["def_start_line"], cb["def_end_line"], cb["callback_name"])
            callbacks_out.append({
                "callback_name": cb["callback_name"],
                "kwarg_or_callee": cb["kwarg_or_callee"],
                "callsite_ref_id": cs_rid,
                "definition_ref_id": df_rid,
                "callback_has_assertion": bool(cb["callback_has_assertion"]),
                "callback_assert_kinds": list(cb["callback_assert_kinds"]),
            })

        has_local = len(det_asserts) > 0
        has_assert_helper = any(h["helper_has_assertion"] for h in helpers_out)
        has_assert_cb = any(cb["callback_has_assertion"] for cb in callbacks_out)
        if has_local and not has_assert_helper and not has_assert_cb:
            own_mode = "local_only"
        elif has_local and (has_assert_helper or has_assert_cb):
            own_mode = "local_and_shared_helper"
        elif (not has_local) and has_assert_cb:
            own_mode = "callback_assisted"
        elif (not has_local) and has_assert_helper:
            own_mode = "shared_helper_only"
        else:
            own_mode = "unresolved_or_none"

        fact_rows.append({
            "rule_version": FACT_RULE_VERSION,
            "model_profile": model_profile,
            "task_id": task_id,
            "base_sha": base_sha,
            "test_id": tid,
            "ast_resolved": True,
            # Family 1
            "parametrize_decorator_count": len(param_decs),
            "parametrize_stacked": len(param_decs) >= 2,
            "parametrize_row_counts": param_counts,
            "parametrize_max_rows_known": param_max_known,
            "parametrize_has_dynamic": param_has_dyn,
            "parametrize_ref_ids": param_ref_ids,
            "explicit_list_count": len(exp_lists),
            "explicit_list_lengths": exp_lens,
            "explicit_list_max_len": exp_max_len,
            "has_dynamic_input_loop": len(dyn_loops) > 0,
            "explicit_list_ref_ids": exp_ref_ids,
            "dynamic_loop_ref_ids": dyn_loop_ref_ids,
            "assertion_count": len(det_asserts),
            "assertions_truncated": asserts_trunc,
            # Family 2
            "assert_kinds": assert_kinds,
            "has_membership_assert": "membership" in assert_kinds,
            "has_exact_count_assert": "exact_count" in assert_kinds,
            "has_equality_assert": "equality" in assert_kinds,
            "exact_count_checks": exact_count_checks,
            "assert_direct_targets": direct_targets,
            "assertions": assert_entries,
            # Family 3
            "has_local_assertion": has_local,
            "shared_helpers": helpers_out,
            "callback_paths": callbacks_out,
            "unresolved_helper_calls": unresolved_calls,
            "ownership_mode": own_mode,
        })

    return fact_rows, fact_refs
