"""Restricted Python test semantic modeler + intra-test call-origin dataflow (`public_v53/test_modeler.py`).

Shared identically across `F0`, `F0+`, `F1`, and `F1+` (`/run/v53-spec`).
Extracts for each candidate test method `t`:
1. P0 inputs & organization: `@parametrize` static literal rows (bound per-row parameter dicts),
   explicit literal input lists, production target signature lookup & argument bindings
   (`explicit_literal`, `explicit_expr`, `omitted_default`, `star_unpack_unknown`).
2. P0/P1 assertions & intra-test SSA-lite call-origin dataflow (`verified_call_origin`):
   - Tracks `var = target(...)` -> `assert ...(var)`, `len(var)`, `var.count(...)`,
     `with pytest.raises/warns(...)`, and 1-hop same-file/base-class helpers (both target-returning
     helpers and assertion-owning helpers with paired `(callsite_span, definition_span)`).
   - Scans repository/module `filterwarnings=error` and `@skip` / `@xfail` markers.
3. P2 / `UNKNOWN` uncertainty flags: `p2_mock_interception`, `p2_callback_indirection`,
   `p2_async_or_dynamic_fixture`, `dynamic_arg_unpack`.
4. Structural 2D `Extension` ownership hint (`CLEAR_OWNER`, `CLEAR_NON_OWNER`, `UNKNOWN`)
   supporting Problem 4 (`UpdateCandidate(t) = Impact(t, C) v Extension(t, C)`).
"""
from __future__ import annotations

import ast
from pathlib import Path
import tokenize
from typing import Any

from .identity import decorator_leaf_names, dotted_expr, resolve_test_identities

TEST_MODEL_SCHEMA_VERSION = "v53-test-semantic-model-v1"

_SENTINEL_UNPARSED = object()


def _eval_literal(node: ast.AST) -> Any:
    """Safely evaluate scalar/container AST literals; return `_SENTINEL_UNPARSED` if non-literal."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        sub = _eval_literal(node.operand)
        if isinstance(sub, (int, float)) and not isinstance(sub, bool):
            return -sub
        return _SENTINEL_UNPARSED
    if isinstance(node, (ast.Tuple, ast.List)):
        items = [_eval_literal(e) for e in node.elts]
        if any(x is _SENTINEL_UNPARSED for x in items):
            return _SENTINEL_UNPARSED
        return tuple(items) if isinstance(node, ast.Tuple) else items
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for k, v in zip(node.keys, node.values):
            if k is None:
                return _SENTINEL_UNPARSED
            ek = _eval_literal(k)
            ev = _eval_literal(v)
            if ek is _SENTINEL_UNPARSED or ev is _SENTINEL_UNPARSED or not isinstance(ek, (str, int, bool)):
                return _SENTINEL_UNPARSED
            out[ek] = ev
        return out
    # Handle `pytest.param(a, b, ...)` wrapper cleanly
    if isinstance(node, ast.Call) and dotted_expr(node.func).rsplit(".", 1)[-1] == "param":
        items = [_eval_literal(a) for a in node.args]
        if any(x is _SENTINEL_UNPARSED for x in items):
            return _SENTINEL_UNPARSED
        return items[0] if len(items) == 1 else tuple(items)
    return _SENTINEL_UNPARSED


def _extract_production_signatures(repo_root: Path, clauses: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Parse base production function/method parameter signatures & default values for contract anchors."""
    sigs: dict[str, dict[str, Any]] = {}
    for c in clauses:
        anc = c.get("target_anchor") or {}
        sym = str(anc.get("symbol") or "").strip()
        fpath = str(anc.get("file_path") or "").strip()
        if not sym:
            continue
        leaf = sym.rsplit(".", 1)[-1].rsplit("::", 1)[-1]
        if not fpath:
            continue
        full = repo_root / fpath
        if not full.is_file():
            continue
        try:
            with tokenize.open(full) as stream:
                tree = ast.parse(stream.read())
        except (OSError, UnicodeError, SyntaxError):
            continue

        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == leaf:
                pos_args = [a.arg for a in node.args.posonlyargs] + [a.arg for a in node.args.args]
                is_method = bool(pos_args and pos_args[0] in {"self", "cls"})
                eff_pos = pos_args[1:] if is_method else pos_args
                defaults_map: dict[str, Any] = {}
                n_def = len(node.args.defaults)
                if n_def:
                    for p_name, d_node in zip(pos_args[-n_def:], node.args.defaults):
                        val = _eval_literal(d_node)
                        defaults_map[p_name] = {"is_literal": val is not _SENTINEL_UNPARSED, "value": None if val is _SENTINEL_UNPARSED else val}
                for kw_a, kw_d in zip(node.args.kwonlyargs, node.args.kw_defaults):
                    if kw_d is not None:
                        val = _eval_literal(kw_d)
                        defaults_map[kw_a.arg] = {"is_literal": val is not _SENTINEL_UNPARSED, "value": None if val is _SENTINEL_UNPARSED else val}

                sig_rec = {
                    "symbol": sym,
                    "leaf": leaf,
                    "file_path": fpath,
                    "lineno": node.lineno,
                    "positional_params": eff_pos,
                    "kwonly_params": [a.arg for a in node.args.kwonlyargs],
                    "defaults": defaults_map,
                    "has_vararg": node.args.vararg is not None,
                    "has_kwarg": node.args.kwarg is not None,
                }
                sigs[leaf] = sig_rec
                sigs[sym] = sig_rec
                break
    return sigs


def _scan_repo_warning_gates(repo_root: Path) -> dict[str, bool]:
    filterwarnings_error = False
    xfail_strict = False
    for cfg in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"):
        fp = repo_root / cfg
        if fp.is_file():
            try:
                txt = fp.read_text(encoding="utf-8", errors="ignore")
                if "filterwarnings" in txt and "error" in txt:
                    filterwarnings_error = True
                if "xfail_strict" in txt and "true" in txt.lower():
                    xfail_strict = True
            except OSError:
                pass
    return {
        "filterwarnings_error": filterwarnings_error,
        "xfail_strict": xfail_strict,
    }


def _parse_parametrize_rows(decs: list[ast.expr]) -> tuple[list[dict[str, Any]], bool, list[int]]:
    """Extract static `@parametrize` parameter rows (handling single or stacked literal tables)."""
    tables: list[list[dict[str, Any]]] = []
    has_dynamic = False
    dec_lines: list[int] = []

    for dec in decs:
        if not isinstance(dec, ast.Call):
            continue
        if dotted_expr(dec.func).rsplit(".", 1)[-1] != "parametrize":
            continue
        dec_lines.append(dec.lineno)
        if len(dec.args) < 2:
            has_dynamic = True
            continue
        names_arg, vals_arg = dec.args[0], dec.args[1]
        p_names: list[str] = []
        if isinstance(names_arg, ast.Constant) and isinstance(names_arg.value, str):
            p_names = [x.strip() for x in names_arg.value.split(",") if x.strip()]
        elif isinstance(names_arg, (ast.Tuple, ast.List)):
            for elt in names_arg.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    p_names.append(elt.value.strip())
        if not p_names:
            has_dynamic = True
            continue

        lit_vals = _eval_literal(vals_arg)
        if lit_vals is _SENTINEL_UNPARSED or not isinstance(lit_vals, (list, tuple)):
            has_dynamic = True
            continue

        rows_one: list[dict[str, Any]] = []
        for row_v in lit_vals:
            if len(p_names) == 1:
                v_use = row_v[0] if (isinstance(row_v, tuple) and len(row_v) == 1 and isinstance(vals_arg, (ast.List, ast.Tuple)) and any(isinstance(e, ast.Call) for e in vals_arg.elts)) else row_v
                rows_one.append({p_names[0]: v_use})
            elif isinstance(row_v, (tuple, list)) and len(row_v) == len(p_names):
                rows_one.append(dict(zip(p_names, row_v)))
            else:
                has_dynamic = True
        if rows_one:
            tables.append(rows_one)

    if not tables:
        return [], has_dynamic, dec_lines

    # Bounded Cartesian product up to 24 rows so stacked static decorators stay decidable
    combined = tables[0]
    for nxt in tables[1:]:
        if len(combined) * len(nxt) > 24:
            has_dynamic = True
            break
        combined = [{**a, **b} for a in combined for b in nxt]
    return combined, has_dynamic, dec_lines


def _bind_call_arguments(
    call_node: ast.Call,
    sig: dict[str, Any] | None,
    env_bindings: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Bind call arguments against `sig` and current `env_bindings` (e.g. parametrize row)."""
    bound: dict[str, dict[str, Any]] = {}
    has_star_unpack = False

    def _resolve_val(expr: ast.AST) -> tuple[bool, Any]:
        if isinstance(expr, ast.Name) and expr.id in env_bindings:
            return True, env_bindings[expr.id]
        lit = _eval_literal(expr)
        if lit is not _SENTINEL_UNPARSED:
            return True, lit
        return False, None

    pos_params = list((sig or {}).get("positional_params") or [])
    for idx, arg in enumerate(call_node.args):
        if isinstance(arg, ast.Starred):
            has_star_unpack = True
            continue
        p_name = pos_params[idx] if idx < len(pos_params) else f"__pos_{idx}"
        ok_v, val = _resolve_val(arg)
        bound[p_name] = {
            "mode": "explicit_literal" if ok_v else "explicit_expr",
            "value": val,
        }

    for kw in call_node.keywords:
        if kw.arg is None:
            has_star_unpack = True
            continue
        ok_v, val = _resolve_val(kw.value)
        bound[kw.arg] = {
            "mode": "explicit_literal" if ok_v else "explicit_expr",
            "value": val,
        }

    if sig is not None and not has_star_unpack:
        all_named = [*pos_params, *(sig.get("kwonly_params") or [])]
        defs = sig.get("defaults") or {}
        for p_name in all_named:
            if p_name not in bound and p_name in defs:
                bound[p_name] = {
                    "mode": "omitted_default",
                    "value": defs[p_name]["value"],
                    "default_is_literal": bool(defs[p_name]["is_literal"]),
                }

    return bound, has_star_unpack


def _parse_assertion_predicate(
    stmt: ast.AST,
    origin_vars: dict[str, dict[str, Any]],
    env_bindings: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract structured assertion predicate(s) + verified call-origin links from `assert` or `self.assert*`."""
    out: list[dict[str, Any]] = []

    def _val_of(node: ast.AST) -> tuple[bool, Any]:
        if isinstance(node, ast.Name) and node.id in env_bindings:
            return True, env_bindings[node.id]
        v = _eval_literal(node)
        return (v is not _SENTINEL_UNPARSED), (None if v is _SENTINEL_UNPARSED else v)

    def _origin_of(node: ast.AST) -> tuple[dict[str, Any] | None, str, Any]:
        """Return `(origin_info, projection_kind, projection_arg)` if `node` derives from a tracked target call."""
        if isinstance(node, ast.Name) and node.id in origin_vars:
            return origin_vars[node.id], "direct", None
        if isinstance(node, ast.Call):
            fn_d = dotted_expr(node.func)
            leaf = fn_d.rsplit(".", 1)[-1] if fn_d else ""
            if leaf == "len" and len(node.args) == 1 and isinstance(node.args[0], ast.Name) and node.args[0].id in origin_vars:
                return origin_vars[node.args[0].id], "len", None
            if leaf == "str" and len(node.args) == 1 and isinstance(node.args[0], ast.Name) and node.args[0].id in origin_vars:
                return origin_vars[node.args[0].id], "str", None
            if leaf == "count" and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                vname = node.func.value.id
                if vname in origin_vars and len(node.args) == 1:
                    ok_s, sub_v = _val_of(node.args[0])
                    if ok_s and isinstance(sub_v, str):
                        return origin_vars[vname], "str_count", sub_v
            # Direct inline target call inside assert: `assert target(...) == exp`
            if f"__inline_call_{id(node)}" in origin_vars:
                return origin_vars[f"__inline_call_{id(node)}"], "direct", None
            if leaf == "len" and len(node.args) == 1 and f"__inline_call_{id(node.args[0])}" in origin_vars:
                return origin_vars[f"__inline_call_{id(node.args[0])}"], "len", None
        return None, "unlinked", None

    # 1. Python `assert <expr>`
    if isinstance(stmt, ast.Assert):
        t = stmt.test
        # `assert x.startswith("...")` / `assert not x.endswith("...")`
        negated = False
        inner = t
        if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
            negated = True
            inner = t.operand

        if isinstance(inner, ast.Call):
            f_leaf = dotted_expr(inner.func).rsplit(".", 1)[-1]
            if f_leaf in {"startswith", "endswith"} and isinstance(inner.func, ast.Attribute) and len(inner.args) == 1:
                orig, _, _ = _origin_of(inner.func.value)
                ok_v, val = _val_of(inner.args[0])
                if ok_v and isinstance(val, str):
                    p_kind = f"str_{'not_' if negated else ''}{f_leaf}"
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": p_kind, "value": val},
                        "verified_origin": orig,
                    })
                    return out

        if isinstance(t, ast.Compare) and len(t.ops) == 1 and len(t.comparators) == 1:
            lhs, op, rhs = t.left, t.ops[0], t.comparators[0]
            orig_l, proj_l, parg_l = _origin_of(lhs)
            orig_r, proj_r, parg_r = _origin_of(rhs)

            if isinstance(op, (ast.In, ast.NotIn)):
                # Case A: `sub in actual_out`
                ok_sub, sub_v = _val_of(lhs)
                if orig_r is not None and ok_sub and isinstance(sub_v, str):
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": "str_contains" if isinstance(op, ast.In) else "str_not_contains", "value": sub_v},
                        "verified_origin": orig_r,
                    })
                    return out
                # Case B: `actual_out in allowed_set`
                ok_set, set_v = _val_of(rhs)
                if orig_l is not None and ok_set and isinstance(set_v, (list, tuple)):
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": "enum_in", "values": list(set_v)},
                        "verified_origin": orig_l,
                    })
                    return out

            op_map = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
            if type(op) in op_map:
                op_s = op_map[type(op)]
                # Normalize so origin side is on left
                orig, proj, parg, other_node = (
                    (orig_l, proj_l, parg_l, rhs) if orig_l is not None else (orig_r, proj_r, parg_r, lhs)
                )
                if orig is None and orig_r is None:
                    # Still record unlinked literal comparison if RHS is literal
                    orig, proj, parg, other_node = None, proj_l, parg_l, rhs
                ok_c, c_val = _val_of(other_node)
                if ok_c:
                    if proj == "len" and isinstance(c_val, int) and not isinstance(c_val, bool):
                        pred = {"kind": "len_cmp", "op": op_s, "value": c_val}
                    elif proj == "str_count" and isinstance(c_val, int) and not isinstance(c_val, bool):
                        pred = {"kind": "count_cmp", "op": op_s, "value": c_val, "substring": parg}
                    elif isinstance(c_val, str) and op_s in {"==", "!="}:
                        pred = {"kind": "str_eq" if op_s == "==" else "str_ne", "value": c_val}
                    elif isinstance(c_val, bool) and op_s == "==":
                        pred = {"kind": "bool_eq", "value": c_val}
                    elif c_val is None and op_s in {"==", "!="}:
                        pred = {"kind": "none_check", "is_none": op_s == "=="}
                    elif isinstance(c_val, int) and not isinstance(c_val, bool):
                        pred = {"kind": "int_cmp", "op": op_s, "value": c_val}
                    else:
                        pred = {"kind": "enum_in", "values": [c_val]} if op_s == "==" else {"kind": "unmodeled"}
                    out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": orig})
                    return out

            if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(rhs, ast.Constant) and rhs.value is None:
                out.append({
                    "lineno": stmt.lineno,
                    "predicate": {"kind": "none_check", "is_none": isinstance(op, ast.Is)},
                    "verified_origin": orig_l,
                })
                return out

        out.append({"lineno": stmt.lineno, "predicate": {"kind": "unmodeled"}, "verified_origin": None})
        return out

    # 2. `unittest` style `self.assertEqual / assertIn / assertNotIn / assertIsNone`
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        c = stmt.value
        leaf = dotted_expr(c.func).rsplit(".", 1)[-1]
        if leaf in {"assertEqual", "assertNotEqual"} and len(c.args) >= 2:
            o0, p0, pa0 = _origin_of(c.args[0])
            o1, p1, pa1 = _origin_of(c.args[1])
            orig, proj, parg, other = (o0, p0, pa0, c.args[1]) if o0 is not None else (o1, p1, pa1, c.args[0])
            ok_v, val = _val_of(other)
            if ok_v:
                eq = leaf == "assertEqual"
                if proj == "len" and isinstance(val, int) and not isinstance(val, bool):
                    pred = {"kind": "len_cmp", "op": "==" if eq else "!=", "value": val}
                elif proj == "str_count" and isinstance(val, int) and not isinstance(val, bool):
                    pred = {"kind": "count_cmp", "op": "==" if eq else "!=", "value": val, "substring": parg}
                elif isinstance(val, str):
                    pred = {"kind": "str_eq" if eq else "str_ne", "value": val}
                elif isinstance(val, int) and not isinstance(val, bool):
                    pred = {"kind": "int_cmp", "op": "==" if eq else "!=", "value": val}
                elif isinstance(val, bool) and eq:
                    pred = {"kind": "bool_eq", "value": val}
                else:
                    pred = {"kind": "unmodeled"}
                out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": orig})
        elif leaf in {"assertIn", "assertNotIn"} and len(c.args) >= 2:
            ok_sub, sub_v = _val_of(c.args[0])
            orig, _, _ = _origin_of(c.args[1])
            if ok_sub and isinstance(sub_v, str):
                out.append({
                    "lineno": c.lineno,
                    "predicate": {"kind": "str_contains" if leaf == "assertIn" else "str_not_contains", "value": sub_v},
                    "verified_origin": orig,
                })
    return out


def _find_class_and_method_nodes(
    tree: ast.Module,
    qual_symbol: str,
) -> tuple[ast.ClassDef | None, ast.FunctionDef | ast.AsyncFunctionDef | None, dict[str, ast.FunctionDef | ast.AsyncFunctionDef]]:
    """Locate `(cls_node, fn_node, helper_nodes_in_scope)` for `qual_symbol`."""
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and not top.name.startswith("test"):
            helpers[top.name] = top

    parts = qual_symbol.split(".")
    if len(parts) == 1:
        for top in tree.body:
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == parts[0]:
                return None, top, helpers
        return None, None, helpers

    cur_body: list[ast.stmt] = list(tree.body)
    cls_node: ast.ClassDef | None = None
    for c_name in parts[:-1]:
        found_cls: ast.ClassDef | None = None
        for n in cur_body:
            if isinstance(n, ast.ClassDef) and n.name == c_name:
                found_cls = n
                break
        if found_cls is None:
            return None, None, helpers
        cls_node = found_cls
        for item in cls_node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and not item.name.startswith("test"):
                helpers[item.name] = item
                helpers[f"self.{item.name}"] = item
        cur_body = list(cls_node.body)

    leaf_fn = parts[-1]
    for item in cur_body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == leaf_fn:
            return cls_node, item, helpers
    return cls_node, None, helpers


def _analyze_one_test_execution_env(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef],
    target_leaves: set[str],
    prod_sigs: dict[str, dict[str, Any]],
    env_bindings: dict[str, Any],
    row_index: int | None,
) -> dict[str, Any]:
    """Analyze callsites, SSA-lite call-origin dataflow, 1-hop helpers, context managers, and assertions."""
    origin_vars: dict[str, dict[str, Any]] = {}
    cur_env: dict[str, Any] = dict(env_bindings)
    target_callsites: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    helper_pair_refs: list[dict[str, Any]] = []
    uncertainty_flags: set[str] = set()

    if isinstance(fn_node, ast.AsyncFunctionDef):
        uncertainty_flags.add("p2_async_function")

    def _match_target_call(call_n: ast.Call) -> str | None:
        d = dotted_expr(call_n.func)
        leaf = d.rsplit(".", 1)[-1] if d else ""
        if leaf in target_leaves:
            return leaf
        if d in target_leaves:
            return d
        return None

    def _register_inline_calls(root_stmt: ast.AST) -> None:
        for sub in ast.walk(root_stmt):
            if isinstance(sub, ast.Call):
                cname = dotted_expr(sub.func)
                leaf = cname.rsplit(".", 1)[-1] if cname else ""
                if leaf in {"patch", "MagicMock", "Mock", "AsyncMock"} or "monkeypatch" in cname:
                    uncertainty_flags.add("p2_mock_interception")
                if any((k.arg in {"callback", "errback", "cb", "handler"}) for k in sub.keywords if k.arg):
                    uncertainty_flags.add("p2_callback_indirection")

                t_match = _match_target_call(sub)
                if t_match is not None:
                    sig = prod_sigs.get(t_match)
                    b_args, star = _bind_call_arguments(sub, sig, cur_env)
                    if star:
                        uncertainty_flags.add("dynamic_arg_unpack")
                    orig_rec = {
                        "target_symbol": t_match,
                        "callsite_line": sub.lineno,
                        "via_helper": None,
                        "bound_args": b_args,
                        "has_star_unpack": star,
                        "row_index": row_index,
                    }
                    target_callsites.append(orig_rec)
                    origin_vars[f"__inline_call_{id(sub)}"] = orig_rec

    def _walk_stmts(stmts: list[ast.stmt], active_ctx_pred: dict[str, Any] | None = None) -> None:
        for st in stmts:
            # Handle `with pytest.raises(...)` / `with pytest.warns(...)` / `with self.assertWarnsMessage(...)`
            if isinstance(st, ast.With):
                ctx_pred: dict[str, Any] | None = active_ctx_pred
                for item in st.items:
                    if isinstance(item.context_expr, ast.Call):
                        c_exp = item.context_expr
                        c_leaf = dotted_expr(c_exp.func).rsplit(".", 1)[-1]
                        if c_leaf in {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage"} and c_exp.args:
                            exc_name = dotted_expr(c_exp.args[0]).rsplit(".", 1)[-1] or "Exception"
                            msg_p = None
                            for kw in c_exp.keywords:
                                if kw.arg == "match":
                                    lit = _eval_literal(kw.value)
                                    if isinstance(lit, str):
                                        msg_p = {"kind": "str_contains", "value": lit}
                            if len(c_exp.args) >= 2:
                                lit = _eval_literal(c_exp.args[1])
                                if isinstance(lit, str):
                                    msg_p = {"kind": "str_contains", "value": lit}
                            ctx_pred = {"lineno": st.lineno, "kind": "raises", "exc_type": exc_name, "msg_pred": msg_p}
                        elif c_leaf in {"warns", "assertWarns", "assertWarnsRegex", "assertWarnsMessage", "deprecated_call"}:
                            w_name = dotted_expr(c_exp.args[0]).rsplit(".", 1)[-1] if c_exp.args else "Warning"
                            msg_p = None
                            for kw in c_exp.keywords:
                                if kw.arg == "match":
                                    lit = _eval_literal(kw.value)
                                    if isinstance(lit, str):
                                        msg_p = {"kind": "str_contains", "value": lit}
                            if c_leaf == "assertWarnsMessage" and len(c_exp.args) >= 2:
                                lit = _eval_literal(c_exp.args[1])
                                if isinstance(lit, str):
                                    msg_p = {"kind": "str_contains", "value": lit}
                            ctx_pred = {"lineno": st.lineno, "kind": "warns", "warn_type": w_name, "msg_pred": msg_p}

                pre_calls = len(target_callsites)
                _walk_stmts(st.body, active_ctx_pred=ctx_pred)
                if ctx_pred is not None:
                    linked_orig = target_callsites[pre_calls] if len(target_callsites) > pre_calls else None
                    p_obj: dict[str, Any] = (
                        {"kind": "raises", "exc_type": ctx_pred["exc_type"], "msg_pred": ctx_pred["msg_pred"]}
                        if ctx_pred["kind"] == "raises"
                        else {"kind": "warns", "warn_type": ctx_pred["warn_type"], "msg_pred": ctx_pred["msg_pred"]}
                    )
                    assertions.append({
                        "lineno": ctx_pred["lineno"],
                        "predicate": p_obj,
                        "verified_origin": linked_orig,
                    })
                continue

            _register_inline_calls(st)

            # Assignment `x = target(...)` or `x = self._helper(...)`
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                var_name = st.targets[0].id
                if isinstance(st.value, ast.Call):
                    inline_key = f"__inline_call_{id(st.value)}"
                    if inline_key in origin_vars:
                        origin_vars[var_name] = origin_vars[inline_key]
                    else:
                        h_name = dotted_expr(st.value.func)
                        h_node = helpers.get(h_name) or helpers.get(h_name.rsplit(".", 1)[-1])
                        if h_node is not None:
                            # 1-hop helper returning target result
                            for h_sub in ast.walk(h_node):
                                if isinstance(h_sub, ast.Call):
                                    tm = _match_target_call(h_sub)
                                    if tm is not None:
                                        b_args, star = _bind_call_arguments(h_sub, prod_sigs.get(tm), cur_env)
                                        orig_rec = {
                                            "target_symbol": tm,
                                            "callsite_line": st.lineno,
                                            "helper_def_line": h_node.lineno,
                                            "via_helper": h_node.name,
                                            "bound_args": b_args,
                                            "has_star_unpack": star,
                                            "row_index": row_index,
                                        }
                                        target_callsites.append(orig_rec)
                                        origin_vars[var_name] = orig_rec
                                        helper_pair_refs.append({
                                            "helper_name": h_node.name,
                                            "callsite_line": st.lineno,
                                            "definition_start_line": h_node.lineno,
                                            "definition_end_line": getattr(h_node, "end_lineno", h_node.lineno),
                                            "role": "returns_target",
                                        })
                                        break
                elif isinstance(st.value, ast.Constant):
                    cur_env[var_name] = st.value.value

            # 1-hop assertion helper call `self._assert_ok(res)` or `_check(...)`
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                h_expr = dotted_expr(st.value.func)
                h_node = helpers.get(h_expr) or helpers.get(h_expr.rsplit(".", 1)[-1])
                if h_node is not None:
                    h_params = [a.arg for a in h_node.args.args if a.arg not in {"self", "cls"}]
                    h_origin_vars: dict[str, dict[str, Any]] = {}
                    h_env = dict(cur_env)
                    for p_n, c_arg in zip(h_params, st.value.args):
                        if isinstance(c_arg, ast.Name) and c_arg.id in origin_vars:
                            h_origin_vars[p_n] = origin_vars[c_arg.id]
                        else:
                            lit = _eval_literal(c_arg)
                            if lit is not _SENTINEL_UNPARSED:
                                h_env[p_n] = lit
                    h_asserts_added = 0
                    for h_st in h_node.body:
                        # Also check if helper calls target directly
                        for h_sub in ast.walk(h_st):
                            if isinstance(h_sub, ast.Call):
                                tm = _match_target_call(h_sub)
                                if tm is not None:
                                    b_args, star = _bind_call_arguments(h_sub, prod_sigs.get(tm), h_env)
                                    orig_rec = {
                                        "target_symbol": tm,
                                        "callsite_line": st.lineno,
                                        "helper_def_line": h_sub.lineno,
                                        "via_helper": h_node.name,
                                        "bound_args": b_args,
                                        "has_star_unpack": star,
                                        "row_index": row_index,
                                    }
                                    target_callsites.append(orig_rec)
                                    h_origin_vars[f"__inline_call_{id(h_sub)}"] = orig_rec
                                    if isinstance(h_st, ast.Assign) and len(h_st.targets) == 1 and isinstance(h_st.targets[0], ast.Name):
                                        h_origin_vars[h_st.targets[0].id] = orig_rec
                        extracted = _parse_assertion_predicate(h_st, h_origin_vars, h_env)
                        for ea in extracted:
                            ea["via_helper"] = h_node.name
                            ea["helper_callsite_line"] = st.lineno
                            assertions.append(ea)
                            h_asserts_added += 1
                    if h_asserts_added > 0:
                        helper_pair_refs.append({
                            "helper_name": h_node.name,
                            "callsite_line": st.lineno,
                            "definition_start_line": h_node.lineno,
                            "definition_end_line": getattr(h_node, "end_lineno", h_node.lineno),
                            "role": "asserting_helper",
                        })
                    continue

            if isinstance(st, (ast.If, ast.For, ast.While)):
                if isinstance(st, ast.For):
                    # Check explicit literal loop `for x in ["a", "b"]:`
                    iter_lit = _eval_literal(st.iter)
                    if iter_lit is _SENTINEL_UNPARSED:
                        uncertainty_flags.add("dynamic_loop_input")
                _walk_stmts(st.body, active_ctx_pred=active_ctx_pred)
                if getattr(st, "orelse", None):
                    _walk_stmts(st.orelse, active_ctx_pred=active_ctx_pred)
                continue

            assertions.extend(_parse_assertion_predicate(st, origin_vars, cur_env))

    _walk_stmts(list(fn_node.body))
    return {
        "row_index": row_index,
        "env_bindings": cur_env,
        "target_callsites": target_callsites,
        "assertions": assertions,
        "helper_pair_refs": helper_pair_refs,
        "uncertainty_flags": sorted(uncertainty_flags),
    }


def _infer_extension_role_hint(
    *,
    test_id: str,
    has_static_param_table: bool,
    param_row_count: int,
    has_explicit_list: bool,
    target_callsites: list[dict[str, Any]],
    target_leaves: set[str],
    ownership_mode: str,
) -> str:
    """Classify structural 2D `Extension(t, C)` role hint (`CLEAR_OWNER`, `CLEAR_NON_OWNER`, `UNKNOWN`)."""
    if not target_callsites:
        return "CLEAR_NON_OWNER" if ownership_mode == "local_only" else "UNKNOWN"

    # Dedicated static parameter table or multi-case list directly exercising target symbol
    if (has_static_param_table and param_row_count >= 2) or has_explicit_list:
        any_varied = any(
            any(b.get("mode") == "explicit_literal" for b in (cs.get("bound_args") or {}).values())
            for cs in target_callsites
        )
        if any_varied:
            return "CLEAR_OWNER"

    # Dedicated canonical unit test named directly after target leaf (e.g. `test_parse` for `parse`)
    method_leaf = test_id.split("::", 1)[-1].rsplit(".", 1)[-1].lower()
    for t_leaf in target_leaves:
        tl = t_leaf.lower()
        if tl and method_leaf in {f"test_{tl}", f"test_{tl}_basic", f"test_{tl}_default"}:
            return "CLEAR_OWNER"

    # Downstream caller passing ONLY omitted default arguments while testing another component
    all_omitted = all(
        all(b.get("mode") == "omitted_default" for b in (cs.get("bound_args") or {}).values())
        and bool(cs.get("bound_args"))
        for cs in target_callsites
    )
    if all_omitted and not any(tl.lower() in method_leaf for tl in target_leaves if tl):
        return "CLEAR_NON_OWNER"

    return "UNKNOWN"


def model_tests_for_contract(
    *,
    repo_root: Path,
    raw_test_ids: list[str],
    contract_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build restricted semantic models `M_t` for `raw_test_ids` against `contract_doc`."""
    repo_root = repo_root.resolve()
    clauses = list((contract_doc or {}).get("normalized_clauses") or (contract_doc or {}).get("clauses") or [])
    prod_sigs = _extract_production_signatures(repo_root, clauses)
    target_leaves: set[str] = set()
    for c in clauses:
        sym = str(((c.get("target_anchor") or {}).get("symbol")) or "").strip()
        if sym:
            target_leaves.add(sym)
            target_leaves.add(sym.rsplit(".", 1)[-1].rsplit("::", 1)[-1])

    repo_gates = _scan_repo_warning_gates(repo_root)
    id_res = resolve_test_identities(repo_root, raw_test_ids)
    canonical_ids = list(id_res["canonical_ids"])

    file_ast_cache: dict[str, ast.Module] = {}
    test_models: list[dict[str, Any]] = []
    origin_bound_methods = 0

    for cid in canonical_ids:
        rel_file, qual_sym = cid.split("::", 1)
        if rel_file not in file_ast_cache:
            try:
                with tokenize.open(repo_root / rel_file) as stream:
                    file_ast_cache[rel_file] = ast.parse(stream.read())
            except (OSError, UnicodeError, SyntaxError):
                continue
        tree = file_ast_cache[rel_file]
        cls_node, fn_node, helpers = _find_class_and_method_nodes(tree, qual_sym)
        if fn_node is None:
            continue

        all_decs = [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
        dec_names = decorator_leaf_names(all_decs)
        param_rows, param_dynamic, param_lines = _parse_parametrize_rows(all_decs)

        has_explicit_list = any(
            isinstance(n, ast.For) and _eval_literal(n.iter) is not _SENTINEL_UNPARSED
            for n in ast.walk(fn_node)
        )

        # Fixture parameter detection (parameters not bound by `@parametrize` or `self`)
        fn_params = [a.arg for a in fn_node.args.args if a.arg not in {"self", "cls"}]
        param_bound_names = set(param_rows[0].keys()) if param_rows else set()
        unbound_fixture_params = [p for p in fn_params if p not in param_bound_names]

        exec_instances: list[dict[str, Any]] = []
        if param_rows:
            for r_idx, row_env in enumerate(param_rows):
                exec_instances.append(
                    _analyze_one_test_execution_env(fn_node, helpers, target_leaves, prod_sigs, row_env, r_idx)
                )
        else:
            exec_instances.append(
                _analyze_one_test_execution_env(fn_node, helpers, target_leaves, prod_sigs, {}, None)
            )

        all_callsites = [cs for inst in exec_instances for cs in inst["target_callsites"]]
        all_assertions = [a for inst in exec_instances for a in inst["assertions"]]
        all_helpers = [h for inst in exec_instances for h in inst["helper_pair_refs"]]
        u_flags: set[str] = {fl for inst in exec_instances for fl in inst["uncertainty_flags"]}
        if param_dynamic:
            u_flags.add("dynamic_parametrize")
        if unbound_fixture_params:
            if any(p in {"monkeypatch", "mocker"} for p in unbound_fixture_params):
                u_flags.add("p2_mock_interception")
            else:
                u_flags.add("fixture_injected_params")

        has_local_assert = any(not a.get("via_helper") for a in all_assertions)
        has_helper_assert = any(bool(a.get("via_helper")) for a in all_assertions)
        if has_local_assert and has_helper_assert:
            ownership_mode = "local_and_shared_helper"
        elif has_helper_assert:
            ownership_mode = "shared_helper_only"
        elif has_local_assert:
            ownership_mode = "local_only"
        else:
            ownership_mode = "no_modeled_assertion"

        has_verified_origin = any(a.get("verified_origin") is not None for a in all_assertions)
        if has_verified_origin:
            origin_bound_methods += 1

        ext_hint = _infer_extension_role_hint(
            test_id=cid,
            has_static_param_table=bool(param_rows),
            param_row_count=len(param_rows),
            has_explicit_list=has_explicit_list,
            target_callsites=all_callsites,
            target_leaves=target_leaves,
            ownership_mode=ownership_mode,
        )

        test_models.append({
            "test_id": cid,
            "file_path": rel_file,
            "symbol": qual_sym,
            "start_line": fn_node.lineno,
            "end_line": getattr(fn_node, "end_lineno", fn_node.lineno),
            "decorators": dec_names,
            "has_xfail_marker": "xfail" in dec_names,
            "has_skip_marker": any(d in {"skip", "skipif"} for d in dec_names),
            "repo_gates": repo_gates,
            "input_organization": {
                "has_static_parametrize": bool(param_rows),
                "parametrize_row_count": len(param_rows),
                "parametrize_lines": param_lines,
                "parametrize_dynamic": param_dynamic,
                "has_explicit_list_loop": has_explicit_list,
                "fixture_params": unbound_fixture_params,
            },
            "ownership_mode": ownership_mode,
            "extension_role_hint": ext_hint,
            "has_verified_call_origin": has_verified_origin,
            "uncertainty_flags": sorted(u_flags),
            "execution_instances": exec_instances,
        })

    n_mod = len(test_models)
    return {
        "schema": TEST_MODEL_SCHEMA_VERSION,
        "identity_resolution": id_res,
        "production_signatures_found": sorted(prod_sigs.keys()),
        "repo_gates": repo_gates,
        "test_models": test_models,
        "modeling_metrics": {
            "requested_raw_count": len(raw_test_ids),
            "modeled_method_count": n_mod,
            "origin_bound_method_count": origin_bound_methods,
            "origin_resolution_rate": round(origin_bound_methods / n_mod, 4) if n_mod else 0.0,
        },
    }
