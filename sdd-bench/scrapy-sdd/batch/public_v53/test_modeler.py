"""Restricted Python test semantic modeler + intra-test call-origin dataflow (`public_v53/test_modeler.py`).

Shared identically across `F0`, `F0+`, `F1`, and `F1+` (`/run/v53-spec`).
Phase 2.1 Hardening:
1. Fix A — Constructor vs Callable Instance vs Method Binding & Zero-Callsite Neutrality:
   - Strictly separates `Class(...)` (`Class.__init__`, `Class.__new__`, or class constructor) from
     `instance(...)` (`Class.__call__` ONLY when `instance` is locally bound via `instance = Class(...)`;
     untracked callable variables emit `binding_status="AMBIGUOUS"` -> `UNKNOWN`).
   - Class-aware production signature extraction (`ClassDef` -> method/inherited method in module).
   - Never returns `CLEAR_NON_OWNER` when `target_callsites` is empty (`UNKNOWN`).
2. Fix B — Domain Assertion Wrappers & Origin-Binding vs Predicate-Semantics Separation:
   - Supports `pandas` (`assert_equal`, `assert_series_equal`, `assert_frame_equal`),
     `NumPy` (`assert_array_equal`, `assert_allclose`),
     `sklearn` (`assert_almost_equal`, `assert_allclose`), and
     `Django/unittest` (`assertSequenceEqual`, `assertQuerySetEqual`).
   - Tracks tuple-unpacking (`a, b = target(...)`) and derived expressions (`y = expr(res)`) as
     verified origin links (`origin_bound = True`) while keeping approximate/tolerance/structural/derived
     assertion predicates explicitly unmodeled (`predicate.kind = "unmodeled_*"` -> `UNKNOWN` in verifier),
     never conflating `assert_allclose(actual, expected, rtol=1e-5)` with `actual == expected`.
"""
from __future__ import annotations

import ast
from pathlib import Path
import tokenize
from typing import Any

from .identity import decorator_leaf_names, dotted_expr, resolve_test_identities

TEST_MODEL_SCHEMA_VERSION = "v53-test-semantic-model-v2.1"
MODELER_ENGINE_VERSION = "public-v53-spec-v2.1"

_SENTINEL_UNPARSED = object()

# Builtin/non-target callables that should never be mistaken for an ambiguous `Class.__call__` variable
_BUILTIN_CALLABLE_NAMES: frozenset[str] = frozenset({
    "abs", "all", "any", "bool", "bytes", "callable", "chr", "dict", "dir", "divmod",
    "enumerate", "filter", "float", "format", "frozenset", "getattr", "hasattr", "hash",
    "hex", "id", "int", "isinstance", "issubclass", "iter", "len", "list", "map", "max",
    "min", "next", "object", "oct", "open", "ord", "pow", "print", " property", "range",
    "repr", "reversed", "round", "set", "setattr", "slice", "sorted", "str", "sum",
    "super", "tuple", "type", "vars", "zip",
})

# Assertion wrappers whose tolerance, NaN, dtype, index, ordering, or transform semantics MUST NOT
# be reduced to exact scalar `actual == expected`, while still preserving `verified_origin`!
_APPROX_OR_STRUCTURAL_ASSERT_WRAPPERS: frozenset[str] = frozenset({
    "assert_allclose",
    "assert_almost_equal",
    "assert_array_almost_equal",
    "assert_approx_equal",
    "assert_array_equal",
    "assert_numpy_array_equal",
    "assert_extension_array_equal",
    "assert_series_equal",
    "assert_frame_equal",
    "assert_index_equal",
    "assertQuerySetEqual",
    "assertQuerysetEqual",
})

_EXACT_OR_STRUCTURAL_ASSERT_WRAPPERS: frozenset[str] = frozenset({
    "assert_equal",
    "assertSequenceEqual",
})

_ALL_RECOGNIZED_ASSERT_LEAVES: frozenset[str] = (
    _APPROX_OR_STRUCTURAL_ASSERT_WRAPPERS
    | _EXACT_OR_STRUCTURAL_ASSERT_WRAPPERS
    | frozenset({
        "assertEqual", "assertNotEqual", "assertIn", "assertNotIn",
        "assertIsNone", "assertIsNotNone", "assertTrue", "assertFalse",
    })
)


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
    if isinstance(node, ast.Call) and dotted_expr(node.func).rsplit(".", 1)[-1] == "param":
        items = [_eval_literal(a) for a in node.args]
        if any(x is _SENTINEL_UNPARSED for x in items):
            return _SENTINEL_UNPARSED
        return items[0] if len(items) == 1 else tuple(items)
    return _SENTINEL_UNPARSED


def _build_fn_sig_record(
    node: ast.FunctionDef | ast.AsyncFunctionDef,
    *,
    sym: str,
    fpath: str,
    force_strip_first: bool = False,
) -> dict[str, Any]:
    pos_args = [a.arg for a in node.args.posonlyargs] + [a.arg for a in node.args.args]
    strip_self = force_strip_first or bool(pos_args and pos_args[0] in {"self", "cls"})
    eff_pos = pos_args[1:] if (strip_self and pos_args) else pos_args
    defaults_map: dict[str, Any] = {}
    n_def = len(node.args.defaults)
    if n_def:
        for p_name, d_node in zip(pos_args[-n_def:], node.args.defaults):
            if p_name in {"self", "cls"} and strip_self:
                continue
            val = _eval_literal(d_node)
            defaults_map[p_name] = {
                "is_literal": val is not _SENTINEL_UNPARSED,
                "value": None if val is _SENTINEL_UNPARSED else val,
            }
    for kw_a, kw_d in zip(node.args.kwonlyargs, node.args.kw_defaults):
        if kw_d is not None:
            val = _eval_literal(kw_d)
            defaults_map[kw_a.arg] = {
                "is_literal": val is not _SENTINEL_UNPARSED,
                "value": None if val is _SENTINEL_UNPARSED else val,
            }
    return {
        "symbol": sym,
        "leaf": node.name,
        "file_path": fpath,
        "lineno": node.lineno,
        "positional_params": eff_pos,
        "kwonly_params": [a.arg for a in node.args.kwonlyargs],
        "defaults": defaults_map,
        "has_vararg": node.args.vararg is not None,
        "has_kwarg": node.args.kwarg is not None,
    }


def _find_method_in_same_file_mro(
    classes_by_name: dict[str, ast.ClassDef],
    cls_name: str,
    method_name: str,
) -> ast.FunctionDef | ast.AsyncFunctionDef | None:
    visited: set[str] = set()
    queue = [cls_name]
    while queue:
        cur = queue.pop(0)
        if cur in visited or cur not in classes_by_name:
            continue
        visited.add(cur)
        c_node = classes_by_name[cur]
        for item in c_node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method_name:
                return item
        for b in c_node.bases:
            b_leaf = dotted_expr(b).rsplit(".", 1)[-1]
            if b_leaf and b_leaf in classes_by_name and b_leaf not in visited:
                queue.append(b_leaf)
    return None


def _compile_target_descriptors_and_signatures(
    repo_root: Path,
    clauses: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Compile distinct clause target descriptors and class-aware production parameter signatures."""
    sigs: dict[str, dict[str, Any]] = {}
    descriptors_by_sym: dict[str, dict[str, Any]] = {}
    ast_cache: dict[str, ast.Module | None] = {}

    def _load_tree(fpath: str) -> ast.Module | None:
        if not fpath or not fpath.endswith(".py"):
            return None
        if fpath not in ast_cache:
            full = repo_root / fpath
            if not full.is_file():
                ast_cache[fpath] = None
            else:
                try:
                    with tokenize.open(full) as stream:
                        ast_cache[fpath] = ast.parse(stream.read())
                except (OSError, UnicodeError, SyntaxError):
                    ast_cache[fpath] = None
        return ast_cache[fpath]

    for c in clauses:
        anc = c.get("target_anchor") or {}
        raw_sym = str(anc.get("symbol") or "").strip()
        fpath = str(anc.get("file_path") or "").strip()
        if not raw_sym:
            continue
        norm_sym = raw_sym.replace("::", ".").strip(".")
        parts = [p for p in norm_sym.split(".") if p]
        if not parts:
            continue

        tree = _load_tree(fpath)
        classes_by_name: dict[str, ast.ClassDef] = {}
        if tree is not None:
            for n in ast.walk(tree):
                if isinstance(n, ast.ClassDef) and n.name not in classes_by_name:
                    classes_by_name[n.name] = n

        leaf = parts[-1]
        parent = parts[-2] if len(parts) >= 2 else ""
        parent_is_class = bool(parent and (parent in classes_by_name or parent[0].isupper()))
        leaf_is_class = bool(leaf in classes_by_name or (len(parts) == 1 and leaf[0].isupper()) or (not parent_is_class and leaf[0].isupper()))

        if len(parts) >= 2 and leaf in {"__init__", "__new__"}:
            kind = "dunder_ctor"
            class_name = parent
            method_name = leaf
        elif len(parts) >= 2 and leaf == "__call__":
            kind = "dunder_call"
            class_name = parent
            method_name = "__call__"
        elif leaf_is_class and leaf not in {"__init__", "__new__", "__call__"}:
            kind = "class_ctor"
            class_name = leaf
            method_name = "__init__"
        elif parent_is_class:
            kind = "class_method"
            class_name = parent
            method_name = leaf
        else:
            kind = "function"
            class_name = ""
            method_name = leaf

        desc = descriptors_by_sym.get(raw_sym)
        if desc is None:
            desc = {
                "raw_symbol": raw_sym,
                "norm_symbol": norm_sym,
                "kind": kind,
                "class_name": class_name,
                "method_name": method_name,
                "module_parts": parts[:-2] if class_name and len(parts) >= 2 else parts[:-1],
                "clause_ids": [],
                "owner_name_tokens": {
                    t.lower()
                    for t in (class_name, method_name if not method_name.startswith("__") else "")
                    if t
                },
            }
            descriptors_by_sym[raw_sym] = desc
        cid = str(c.get("clause_id") or "")
        if cid and cid not in desc["clause_ids"]:
            desc["clause_ids"].append(cid)

        # Extract accurate production signature if Python file is available
        if tree is not None and raw_sym not in sigs:
            fn_target: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            is_cls_member = False
            if class_name and class_name in classes_by_name:
                is_cls_member = True
                lookup_m = "__init__" if kind == "class_ctor" else method_name
                fn_target = _find_method_in_same_file_mro(classes_by_name, class_name, lookup_m)
                if fn_target is None and kind in {"class_ctor", "dunder_ctor"}:
                    fn_target = _find_method_in_same_file_mro(classes_by_name, class_name, "__new__")
            elif kind == "function":
                for top in tree.body:
                    if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == method_name:
                        fn_target = top
                        break
                if fn_target is None:
                    for n in ast.walk(tree):
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == method_name:
                            fn_target = n
                            break

            if fn_target is not None:
                fn_decs = decorator_leaf_names(list(fn_target.decorator_list))
                is_static = "staticmethod" in fn_decs
                sig_rec = _build_fn_sig_record(
                    fn_target,
                    sym=raw_sym,
                    fpath=fpath,
                    force_strip_first=(is_cls_member and not is_static),
                )
                sigs[raw_sym] = sig_rec

    return list(descriptors_by_sym.values()), sigs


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
                v_use = (
                    row_v[0]
                    if (
                        isinstance(row_v, tuple)
                        and len(row_v) == 1
                        and isinstance(vals_arg, (ast.List, ast.Tuple))
                        and any(isinstance(e, ast.Call) for e in vals_arg.elts)
                    )
                    else row_v
                )
                rows_one.append({p_names[0]: v_use})
            elif isinstance(row_v, (tuple, list)) and len(row_v) == len(p_names):
                rows_one.append(dict(zip(p_names, row_v)))
            else:
                has_dynamic = True
        if rows_one:
            tables.append(rows_one)

    if not tables:
        return [], has_dynamic, dec_lines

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
    *,
    drop_explicit_receiver_arg: bool = False,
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

    raw_pos_args = list(call_node.args[1:] if (drop_explicit_receiver_arg and call_node.args) else call_node.args)
    pos_params = list((sig or {}).get("positional_params") or [])
    for idx, arg in enumerate(raw_pos_args):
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


def _constructed_class_leaf(call_node: ast.Call) -> str | None:
    """If `call_node` is `ClassName(...)` or `mod.ClassName(...)`, return `'ClassName'`, else `None`."""
    fn = call_node.func
    if isinstance(fn, ast.Name) and fn.id and fn.id[0].isupper():
        return fn.id
    if isinstance(fn, ast.Attribute) and fn.attr and fn.attr[0].isupper():
        # Ensure base is a module/name chain rather than an arbitrary call expression unless class attr
        d = dotted_expr(fn)
        if d:
            return fn.attr
    return None


def _match_call_to_descriptors(
    call_node: ast.Call,
    descriptors: list[dict[str, Any]],
    instance_class_vars: dict[str, str],
    local_callable_vars: set[str],
) -> list[tuple[dict[str, Any], str, str | None, bool]]:
    """Match `call_node` against compiled target descriptors.

    Returns list of `(descriptor, binding_status, ambiguous_reason, drop_explicit_receiver_arg)`
    where `binding_status` is `"RESOLVED"` or `"AMBIGUOUS"`.
    Strictly distinguishes:
      - `Class(...)` <-> `Class.__init__` / `Class.__new__` / `Class` (NEVER `Class.__call__`)
      - `instance(...)` <-> `Class.__call__` (RESOLVED iff `instance` tracked as `Class(...)`,
        AMBIGUOUS if `instance` is an untracked local/fixture callable variable)
      - `instance.method(...)` <-> `Class.method` (RESOLVED iff `instance` tracked as `Class(...)`
        or explicit `Class.method(...)`; AMBIGUOUS if called on an untracked receiver).
    """
    matches: list[tuple[dict[str, Any], str, str | None, bool]] = []
    fn = call_node.func
    ctor_cls = _constructed_class_leaf(call_node)

    for desc in descriptors:
        kind = desc["kind"]
        cls_name = desc["class_name"]
        m_name = desc["method_name"]

        if kind in {"dunder_ctor", "class_ctor"}:
            # 1. Standard constructor call `Class(...)` or `mod.Class(...)`
            if ctor_cls == cls_name:
                matches.append((desc, "RESOLVED", None, False))
                continue
            # 2. Explicit `Class.__init__(self_obj, ...)` / `Class.__new__(cls_obj, ...)`
            if isinstance(fn, ast.Attribute) and fn.attr == m_name:
                recv_d = dotted_expr(fn.value)
                recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                if recv_leaf == cls_name:
                    matches.append((desc, "RESOLVED", None, True))
                elif recv_d in instance_class_vars and instance_class_vars[recv_d] == cls_name:
                    matches.append((desc, "RESOLVED", None, False))
            continue

        if kind == "dunder_call":
            # Constructor `Class(...)` MUST NOT match `Class.__call__`!
            if ctor_cls is not None:
                continue
            # 1. Chained `Class(...)(...)`
            if isinstance(fn, ast.Call) and _constructed_class_leaf(fn) == cls_name:
                matches.append((desc, "RESOLVED", None, False))
                continue
            # 2. Direct callable invocation `inst(...)` or `self.inst(...)`
            d_fn = dotted_expr(fn)
            if isinstance(fn, ast.Name) or (isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id == "self"):
                if d_fn in instance_class_vars:
                    if instance_class_vars[d_fn] == cls_name:
                        matches.append((desc, "RESOLVED", None, False))
                    # Known different class -> definitely not `cls_name.__call__`
                    continue
                if isinstance(fn, ast.Name) and fn.id in local_callable_vars and fn.id not in _BUILTIN_CALLABLE_NAMES:
                    matches.append((desc, "AMBIGUOUS", f"untracked_callable_variable:{fn.id}", False))
                    continue
            # 3. Explicit `inst.__call__(...)` or `Class.__call__(inst, ...)`
            if isinstance(fn, ast.Attribute) and fn.attr == "__call__":
                if isinstance(fn.value, ast.Call) and _constructed_class_leaf(fn.value) == cls_name:
                    matches.append((desc, "RESOLVED", None, False))
                else:
                    recv_d = dotted_expr(fn.value)
                    recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                    if recv_leaf == cls_name:
                        matches.append((desc, "RESOLVED", None, True))
                    elif recv_d in instance_class_vars:
                        if instance_class_vars[recv_d] == cls_name:
                            matches.append((desc, "RESOLVED", None, False))
                    else:
                        matches.append((desc, "AMBIGUOUS", f"unverified_dunder_call_receiver:{recv_d or '<expr>'}", False))
            continue

        if kind == "class_method":
            if isinstance(fn, ast.Attribute) and fn.attr == m_name:
                # Chained `Class(...).method(...)`
                if isinstance(fn.value, ast.Call):
                    c_leaf = _constructed_class_leaf(fn.value)
                    if c_leaf == cls_name:
                        matches.append((desc, "RESOLVED", None, False))
                    elif c_leaf is None:
                        matches.append((desc, "AMBIGUOUS", "chained_call_unverified_receiver", False))
                    continue
                recv_d = dotted_expr(fn.value)
                recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                if recv_leaf == cls_name:
                    # Could be `Class.unbound_method(inst, ...)` or `@classmethod/@staticmethod Class.method(...)`
                    matches.append((desc, "RESOLVED", None, False))
                elif recv_d in instance_class_vars:
                    if instance_class_vars[recv_d] == cls_name:
                        matches.append((desc, "RESOLVED", None, False))
                    # Known distinct class -> skip cleanly
                else:
                    matches.append((desc, "AMBIGUOUS", f"unverified_method_receiver:{recv_d or '<expr>'}", False))
            elif isinstance(fn, ast.Name) and fn.id == m_name:
                matches.append((desc, "AMBIGUOUS", f"bare_call_for_class_method:{cls_name}.{m_name}", False))
            continue

        # `kind == "function"` (bare or module-qualified function)
        if isinstance(fn, ast.Name) and fn.id == m_name:
            matches.append((desc, "RESOLVED", None, False))
        elif isinstance(fn, ast.Attribute) and fn.attr == m_name:
            if isinstance(fn.value, ast.Call):
                matches.append((desc, "AMBIGUOUS", "chained_call_receiver_for_function_anchor", False))
                continue
            recv_d = dotted_expr(fn.value)
            if not recv_d:
                matches.append((desc, "AMBIGUOUS", "complex_receiver_for_function_anchor", False))
            elif recv_d in instance_class_vars or recv_d == "self":
                matches.append((desc, "AMBIGUOUS", f"instance_receiver_for_function_anchor:{recv_d}", False))
            else:
                matches.append((desc, "RESOLVED", None, False))

    return matches


def _find_any_origin_in_expr(
    node: ast.AST,
    origin_vars: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str, Any]:
    """Resolve `(origin_info, projection_kind, projection_arg)` from `node`, including derived expressions."""
    if isinstance(node, ast.Name) and node.id in origin_vars:
        oinfo = origin_vars[node.id]
        return oinfo, str(oinfo.get("projection") or "direct"), None

    if isinstance(node, ast.Call):
        inline_k = f"__inline_call_{id(node)}"
        if inline_k in origin_vars:
            oinfo = origin_vars[inline_k]
            return oinfo, str(oinfo.get("projection") or "direct"), None

        fn_d = dotted_expr(node.func)
        leaf = fn_d.rsplit(".", 1)[-1] if fn_d else ""
        if leaf == "len" and len(node.args) == 1:
            sub_o, sub_p, _ = _find_any_origin_in_expr(node.args[0], origin_vars)
            if sub_o is not None:
                return sub_o, ("len" if sub_p == "direct" else "derived_expr"), None
        if leaf == "str" and len(node.args) == 1:
            sub_o, sub_p, _ = _find_any_origin_in_expr(node.args[0], origin_vars)
            if sub_o is not None:
                return sub_o, ("str" if sub_p == "direct" else "derived_expr"), None
        if leaf == "count" and isinstance(node.func, ast.Attribute) and len(node.args) == 1:
            sub_o, sub_p, _ = _find_any_origin_in_expr(node.func.value, origin_vars)
            sub_lit = _eval_literal(node.args[0])
            if sub_o is not None and isinstance(sub_lit, str):
                return sub_o, ("str_count" if sub_p == "direct" else "derived_expr"), sub_lit

    # Fallback: scan subnodes for any derived dataflow dependency (e.g. `res[0]`, `res.values`, `np.asarray(res)`)
    for sub in ast.walk(node):
        if sub is node:
            continue
        if isinstance(sub, ast.Call) and f"__inline_call_{id(sub)}" in origin_vars:
            return origin_vars[f"__inline_call_{id(sub)}"], "derived_expr", None
        if isinstance(sub, ast.Name) and sub.id in origin_vars:
            return origin_vars[sub.id], "derived_expr", None

    return None, "unlinked", None


def _attach_projection_to_origin(orig: dict[str, Any] | None, proj: str) -> dict[str, Any] | None:
    if orig is None:
        return None
    if orig.get("projection") in {"tuple_element", "derived_expr"}:
        return orig
    return {**orig, "projection": proj}


def _parse_assertion_predicate(
    stmt: ast.AST,
    origin_vars: dict[str, dict[str, Any]],
    env_bindings: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract structured assertion predicate(s) + verified call-origin links (Fix B)."""
    out: list[dict[str, Any]] = []

    def _val_of(node: ast.AST) -> tuple[bool, Any]:
        if isinstance(node, ast.Name) and node.id in env_bindings:
            return True, env_bindings[node.id]
        v = _eval_literal(node)
        return (v is not _SENTINEL_UNPARSED), (None if v is _SENTINEL_UNPARSED else v)

    # 1. Python `assert <expr>`
    if isinstance(stmt, ast.Assert):
        t = stmt.test
        negated = False
        inner = t
        if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
            negated = True
            inner = t.operand

        if isinstance(inner, ast.Call):
            f_leaf = dotted_expr(inner.func).rsplit(".", 1)[-1]
            if f_leaf in {"startswith", "endswith"} and isinstance(inner.func, ast.Attribute) and len(inner.args) == 1:
                orig, proj, _ = _find_any_origin_in_expr(inner.func.value, origin_vars)
                ok_v, val = _val_of(inner.args[0])
                v_orig = _attach_projection_to_origin(orig, proj)
                if ok_v and isinstance(val, str) and proj == "direct":
                    p_kind = f"str_{'not_' if negated else ''}{f_leaf}"
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": p_kind, "value": val},
                        "verified_origin": v_orig,
                    })
                    return out
                if v_orig is not None:
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": "unmodeled_derived_origin", "projection": proj},
                        "verified_origin": v_orig,
                    })
                    return out

        if isinstance(t, ast.Compare) and len(t.ops) == 1 and len(t.comparators) == 1:
            lhs, op, rhs = t.left, t.ops[0], t.comparators[0]
            orig_l, proj_l, parg_l = _find_any_origin_in_expr(lhs, origin_vars)
            orig_r, proj_r, parg_r = _find_any_origin_in_expr(rhs, origin_vars)

            if isinstance(op, (ast.In, ast.NotIn)):
                ok_sub, sub_v = _val_of(lhs)
                if orig_r is not None and ok_sub and isinstance(sub_v, str):
                    v_orig = _attach_projection_to_origin(orig_r, proj_r)
                    pred = (
                        {"kind": "str_contains" if isinstance(op, ast.In) else "str_not_contains", "value": sub_v}
                        if proj_r in {"direct", "str"}
                        else {"kind": "unmodeled_derived_origin", "projection": proj_r}
                    )
                    out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out
                ok_set, set_v = _val_of(rhs)
                if orig_l is not None and ok_set and isinstance(set_v, (list, tuple)):
                    v_orig = _attach_projection_to_origin(orig_l, proj_l)
                    pred = (
                        {"kind": "enum_in", "values": list(set_v)}
                        if proj_l == "direct"
                        else {"kind": "unmodeled_derived_origin", "projection": proj_l}
                    )
                    out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out

            op_map = {ast.Eq: "==", ast.NotEq: "!=", ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">="}
            if type(op) in op_map:
                op_s = op_map[type(op)]
                orig, proj, parg, other_node = (
                    (orig_l, proj_l, parg_l, rhs) if orig_l is not None else (orig_r, proj_r, parg_r, lhs)
                )
                if orig is None and orig_r is None:
                    orig, proj, parg, other_node = None, proj_l, parg_l, rhs
                v_orig = _attach_projection_to_origin(orig, proj)
                if proj in {"tuple_element", "derived_expr"} and v_orig is not None:
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": "unmodeled_derived_origin", "projection": proj},
                        "verified_origin": v_orig,
                    })
                    return out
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
                    elif isinstance(c_val, float):
                        pred = {"kind": "unmodeled_float_comparison"}
                    else:
                        pred = {"kind": "enum_in", "values": [c_val]} if (op_s == "==" and isinstance(c_val, (str, int, bool))) else {"kind": "unmodeled"}
                    out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out

            if isinstance(op, (ast.Is, ast.IsNot)) and isinstance(rhs, ast.Constant) and rhs.value is None:
                v_orig = _attach_projection_to_origin(orig_l, proj_l)
                pred = (
                    {"kind": "none_check", "is_none": isinstance(op, ast.Is)}
                    if proj_l == "direct"
                    else {"kind": "unmodeled_derived_origin", "projection": proj_l}
                )
                out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": v_orig})
                return out

        any_orig, any_proj, _ = _find_any_origin_in_expr(t, origin_vars)
        out.append({
            "lineno": stmt.lineno,
            "predicate": {"kind": "unmodeled"},
            "verified_origin": _attach_projection_to_origin(any_orig, any_proj),
        })
        return out

    # 2. `unittest` & `pandas / NumPy / sklearn / Django` assertion calls
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        c = stmt.value
        leaf = dotted_expr(c.func).rsplit(".", 1)[-1]

        # 2a. Approximate / tolerance / array / Series / DataFrame / QuerySet wrappers (Fix B):
        # Preserve verified call-origin while keeping assertion semantics explicitly unmodeled (`UNKNOWN`)!
        if leaf in _APPROX_OR_STRUCTURAL_ASSERT_WRAPPERS:
            cand_exprs: list[ast.AST] = list(c.args[:2])
            for kw in c.keywords:
                if kw.arg in {"actual", "desired", "left", "right", "x", "y", "a", "b", "qs", "values", "first", "second"}:
                    cand_exprs.append(kw.value)
            bound_orig: dict[str, Any] | None = None
            bound_proj = "unlinked"
            for ce in cand_exprs:
                o_c, p_c, _ = _find_any_origin_in_expr(ce, origin_vars)
                if o_c is not None:
                    bound_orig = _attach_projection_to_origin(o_c, p_c)
                    bound_proj = p_c
                    break
            out.append({
                "lineno": c.lineno,
                "predicate": {
                    "kind": "unmodeled_wrapper_semantics",
                    "wrapper": leaf,
                    "projection": bound_proj,
                    "reason": "tolerance_or_structural_semantics_unmodeled",
                },
                "verified_origin": bound_orig,
            })
            return out

        # 2b. `assert_equal` (pandas/numpy) and `assertSequenceEqual` (Django/unittest)
        if leaf in _EXACT_OR_STRUCTURAL_ASSERT_WRAPPERS:
            cand_args: list[ast.AST] = list(c.args[:2])
            for kw in c.keywords:
                if kw.arg in {"actual", "desired", "left", "right", "seq1", "seq2", "first", "second"} and len(cand_args) < 2:
                    cand_args.append(kw.value)
            o0, p0, _ = _find_any_origin_in_expr(cand_args[0], origin_vars) if len(cand_args) >= 1 else (None, "unlinked", None)
            o1, p1, _ = _find_any_origin_in_expr(cand_args[1], origin_vars) if len(cand_args) >= 2 else (None, "unlinked", None)
            orig, proj, other = (o0, p0, cand_args[1] if len(cand_args) >= 2 else None) if o0 is not None else (o1, p1, cand_args[0] if len(cand_args) >= 1 else None)
            v_orig = _attach_projection_to_origin(orig, proj)

            # Only allow exact scalar equality on `assert_equal(actual, prim_literal)` with zero extra kwargs/flags and `direct` projection
            if (
                leaf == "assert_equal"
                and len(c.args) == 2
                and len(c.keywords) == 0
                and proj == "direct"
                and other is not None
            ):
                ok_v, val = _val_of(other)
                if ok_v and (isinstance(val, (str, bool)) or (isinstance(val, int) and not isinstance(val, bool))):
                    if isinstance(val, str):
                        pred = {"kind": "str_eq", "value": val}
                    elif isinstance(val, bool):
                        pred = {"kind": "bool_eq", "value": val}
                    else:
                        pred = {"kind": "int_cmp", "op": "==", "value": val}
                    out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out

            out.append({
                "lineno": c.lineno,
                "predicate": {
                    "kind": "unmodeled_wrapper_semantics",
                    "wrapper": leaf,
                    "projection": proj,
                    "reason": "sequence_or_container_equality_semantics_unmodeled",
                },
                "verified_origin": v_orig,
            })
            return out

        # 2c. Standard `unittest` scalar/substring/None assertions
        if leaf in {"assertEqual", "assertNotEqual"} and len(c.args) >= 2:
            o0, p0, pa0 = _find_any_origin_in_expr(c.args[0], origin_vars)
            o1, p1, pa1 = _find_any_origin_in_expr(c.args[1], origin_vars)
            orig, proj, parg, other = (o0, p0, pa0, c.args[1]) if o0 is not None else (o1, p1, pa1, c.args[0])
            v_orig = _attach_projection_to_origin(orig, proj)
            if proj in {"tuple_element", "derived_expr"} and v_orig is not None:
                out.append({
                    "lineno": c.lineno,
                    "predicate": {"kind": "unmodeled_derived_origin", "projection": proj},
                    "verified_origin": v_orig,
                })
                return out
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
                out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": v_orig})
            elif v_orig is not None:
                out.append({"lineno": c.lineno, "predicate": {"kind": "unmodeled"}, "verified_origin": v_orig})
        elif leaf in {"assertIn", "assertNotIn"} and len(c.args) >= 2:
            ok_sub, sub_v = _val_of(c.args[0])
            orig, proj, _ = _find_any_origin_in_expr(c.args[1], origin_vars)
            v_orig = _attach_projection_to_origin(orig, proj)
            if ok_sub and isinstance(sub_v, str) and proj in {"direct", "str"}:
                out.append({
                    "lineno": c.lineno,
                    "predicate": {"kind": "str_contains" if leaf == "assertIn" else "str_not_contains", "value": sub_v},
                    "verified_origin": v_orig,
                })
            elif v_orig is not None:
                out.append({"lineno": c.lineno, "predicate": {"kind": "unmodeled"}, "verified_origin": v_orig})
        elif leaf in {"assertIsNone", "assertIsNotNone", "assertTrue", "assertFalse"} and len(c.args) >= 1:
            orig, proj, _ = _find_any_origin_in_expr(c.args[0], origin_vars)
            v_orig = _attach_projection_to_origin(orig, proj)
            if proj == "direct":
                if leaf in {"assertIsNone", "assertIsNotNone"}:
                    pred = {"kind": "none_check", "is_none": leaf == "assertIsNone"}
                else:
                    pred = {"kind": "bool_eq", "value": leaf == "assertTrue"}
            else:
                pred = {"kind": "unmodeled_derived_origin", "projection": proj}
            out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": v_orig})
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
    descriptors: list[dict[str, Any]],
    prod_sigs: dict[str, dict[str, Any]],
    env_bindings: dict[str, Any],
    row_index: int | None,
    initial_callable_params: set[str],
) -> dict[str, Any]:
    """Analyze callsites, SSA-lite call-origin dataflow, 1-hop helpers, context managers, and assertions."""
    origin_vars: dict[str, dict[str, Any]] = {}
    instance_class_vars: dict[str, str] = {}
    local_callable_vars: set[str] = set(initial_callable_params)
    cur_env: dict[str, Any] = dict(env_bindings)
    target_callsites: list[dict[str, Any]] = []
    assertions: list[dict[str, Any]] = []
    helper_pair_refs: list[dict[str, Any]] = []
    uncertainty_flags: set[str] = set()

    if isinstance(fn_node, ast.AsyncFunctionDef):
        uncertainty_flags.add("p2_async_function")

    def _build_callsite_records_for_call(
        call_n: ast.Call,
        *,
        callsite_line: int,
        via_helper: str | None,
        helper_def_line: int | None,
        env_use: dict[str, Any],
        inst_vars_use: dict[str, str],
        local_callables_use: set[str],
    ) -> list[dict[str, Any]]:
        matches = _match_call_to_descriptors(call_n, descriptors, inst_vars_use, local_callables_use)
        created: list[dict[str, Any]] = []
        for desc, b_status, amb_reason, drop_recv in matches:
            raw_sym = desc["raw_symbol"]
            sig = prod_sigs.get(raw_sym)
            b_args, star = _bind_call_arguments(call_n, sig, env_use, drop_explicit_receiver_arg=drop_recv)
            if star:
                uncertainty_flags.add("dynamic_arg_unpack")
            rec: dict[str, Any] = {
                "target_symbol": raw_sym,
                "matched_clause_symbols": [raw_sym],
                "matched_clause_ids": list(desc["clause_ids"]),
                "anchor_kind": desc["kind"],
                "binding_status": b_status,
                "ambiguous_reason": amb_reason,
                "callsite_line": callsite_line,
                "via_helper": via_helper,
                "bound_args": b_args,
                "has_star_unpack": star,
                "row_index": row_index,
            }
            if helper_def_line is not None:
                rec["helper_def_line"] = helper_def_line
            target_callsites.append(rec)
            created.append(rec)
        return created

    def _merge_callsite_recs_for_origin(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
        resolved = [r for r in recs if r["binding_status"] == "RESOLVED"]
        if not resolved:
            return None
        primary = dict(resolved[0])
        primary["matched_clause_symbols"] = sorted({s for r in resolved for s in r["matched_clause_symbols"]})
        primary["matched_clause_ids"] = sorted({c for r in resolved for c in r["matched_clause_ids"]})
        primary["projection"] = "direct"
        return primary

    def _register_inline_calls(root_stmt: ast.AST) -> None:
        # Post-order walk so inner constructor `Class(...)` in `Class(...)(x)` registers before outer call
        def _postorder(node: ast.AST) -> None:
            for child in ast.iter_child_nodes(node):
                _postorder(child)
            if isinstance(node, ast.Call):
                cname = dotted_expr(node.func)
                leaf = cname.rsplit(".", 1)[-1] if cname else ""
                if leaf in {"patch", "MagicMock", "Mock", "AsyncMock"} or "monkeypatch" in cname:
                    uncertainty_flags.add("p2_mock_interception")
                if any((k.arg in {"callback", "errback", "cb", "handler"}) for k in node.keywords if k.arg):
                    uncertainty_flags.add("p2_callback_indirection")

                recs = _build_callsite_records_for_call(
                    node,
                    callsite_line=getattr(node, "lineno", getattr(root_stmt, "lineno", 0)),
                    via_helper=None,
                    helper_def_line=None,
                    env_use=cur_env,
                    inst_vars_use=instance_class_vars,
                    local_callables_use=local_callable_vars,
                )
                merged_orig = _merge_callsite_recs_for_origin(recs)
                if merged_orig is not None:
                    origin_vars[f"__inline_call_{id(node)}"] = merged_orig

        _postorder(root_stmt)

    def _extract_assign_var_keys(target_node: ast.AST) -> list[tuple[str, bool]]:
        """Return `[(var_key, is_tuple_unpack), ...]` for `x = ...`, `self.x = ...`, or `a, b = ...`."""
        if isinstance(target_node, ast.Name):
            return [(target_node.id, False)]
        if isinstance(target_node, ast.Attribute) and isinstance(target_node.value, ast.Name) and target_node.value.id == "self":
            return [(f"self.{target_node.attr}", False)]
        if isinstance(target_node, (ast.Tuple, ast.List)):
            names: list[tuple[str, bool]] = []
            for elt in target_node.elts:
                if isinstance(elt, ast.Name):
                    names.append((elt.id, True))
                elif isinstance(elt, ast.Starred) and isinstance(elt.value, ast.Name):
                    names.append((elt.value.id, True))
            return names
        return []

    def _walk_stmts(stmts: list[ast.stmt], active_ctx_pred: dict[str, Any] | None = None) -> None:
        for st in stmts:
            # Handle `with pytest.raises(...)` / `with pytest.warns(...)`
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
                    new_resolved = [
                        cs for cs in target_callsites[pre_calls:]
                        if cs.get("binding_status") == "RESOLVED"
                    ]
                    linked_orig = _merge_callsite_recs_for_origin(new_resolved)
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

            # Assignment `x = ...`, `self.x = ...`, or `a, b = ...`
            if isinstance(st, ast.Assign) and len(st.targets) == 1:
                var_entries = _extract_assign_var_keys(st.targets[0])
                if var_entries:
                    # Track local class construction `inst = ClassName(...)` for `Class.__call__` & `Class.method`
                    if len(var_entries) == 1 and not var_entries[0][1] and isinstance(st.value, ast.Call):
                        v_key = var_entries[0][0]
                        ctor_c = _constructed_class_leaf(st.value)
                        if ctor_c is not None:
                            instance_class_vars[v_key] = ctor_c
                            local_callable_vars.discard(v_key)
                        else:
                            instance_class_vars.pop(v_key, None)
                            local_callable_vars.add(v_key)

                    if isinstance(st.value, ast.Call):
                        inline_key = f"__inline_call_{id(st.value)}"
                        if inline_key in origin_vars:
                            base_orig = origin_vars[inline_key]
                            for v_key, is_tup in var_entries:
                                origin_vars[v_key] = {
                                    **base_orig,
                                    "projection": "tuple_element" if is_tup else "direct",
                                }
                        else:
                            # Check 1-hop helper returning target result, else derived expression
                            h_name = dotted_expr(st.value.func)
                            h_node = helpers.get(h_name) or helpers.get(h_name.rsplit(".", 1)[-1] if h_name else "")
                            matched_helper = False
                            if h_node is not None:
                                h_params = [a.arg for a in h_node.args.args if a.arg not in {"self", "cls"}]
                                h_env = dict(cur_env)
                                h_inst_vars: dict[str, str] = {}
                                for p_n, c_arg in zip(h_params, st.value.args):
                                    if isinstance(c_arg, ast.Name) and c_arg.id in instance_class_vars:
                                        h_inst_vars[p_n] = instance_class_vars[c_arg.id]
                                    lit = _eval_literal(c_arg)
                                    if lit is not _SENTINEL_UNPARSED:
                                        h_env[p_n] = lit
                                for h_sub in ast.walk(h_node):
                                    if isinstance(h_sub, ast.Call):
                                        recs = _build_callsite_records_for_call(
                                            h_sub,
                                            callsite_line=st.lineno,
                                            via_helper=h_node.name,
                                            helper_def_line=h_node.lineno,
                                            env_use=h_env,
                                            inst_vars_use=h_inst_vars,
                                            local_callables_use=set(h_params),
                                        )
                                        merged_h = _merge_callsite_recs_for_origin(recs)
                                        if merged_h is not None:
                                            matched_helper = True
                                            for v_key, is_tup in var_entries:
                                                origin_vars[v_key] = {
                                                    **merged_h,
                                                    "projection": "tuple_element" if is_tup else "direct",
                                                }
                                            helper_pair_refs.append({
                                                "helper_name": h_node.name,
                                                "callsite_line": st.lineno,
                                                "definition_start_line": h_node.lineno,
                                                "definition_end_line": getattr(h_node, "end_lineno", h_node.lineno),
                                                "role": "returns_target",
                                            })
                                            break
                            if not matched_helper:
                                d_orig, _, _ = _find_any_origin_in_expr(st.value, origin_vars)
                                if d_orig is not None:
                                    for v_key, _ in var_entries:
                                        origin_vars[v_key] = {**d_orig, "projection": "derived_expr"}
                                else:
                                    for v_key, _ in var_entries:
                                        origin_vars.pop(v_key, None)
                    else:
                        lit_v = _eval_literal(st.value)
                        if len(var_entries) == 1 and not var_entries[0][1] and lit_v is not _SENTINEL_UNPARSED:
                            cur_env[var_entries[0][0]] = lit_v
                        d_orig, d_proj, _ = _find_any_origin_in_expr(st.value, origin_vars)
                        if d_orig is not None:
                            for v_key, is_tup in var_entries:
                                origin_vars[v_key] = {
                                    **d_orig,
                                    "projection": "derived_expr" if (is_tup or d_proj != "direct") else "direct",
                                }
                        else:
                            for v_key, _ in var_entries:
                                origin_vars.pop(v_key, None)

            # 1-hop assertion helper call `self._assert_ok(res)` or `_check(...)` (skip recognized direct assertion wrappers!)
            if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                h_expr = dotted_expr(st.value.func)
                h_leaf = h_expr.rsplit(".", 1)[-1] if h_expr else ""
                if h_leaf not in _ALL_RECOGNIZED_ASSERT_LEAVES:
                    h_node = helpers.get(h_expr) or helpers.get(h_leaf)
                    if h_node is not None:
                        h_params = [a.arg for a in h_node.args.args if a.arg not in {"self", "cls"}]
                        h_origin_vars: dict[str, dict[str, Any]] = {}
                        h_inst_vars: dict[str, str] = {}
                        h_env = dict(cur_env)
                        for p_n, c_arg in zip(h_params, st.value.args):
                            c_orig, c_proj, _ = _find_any_origin_in_expr(c_arg, origin_vars)
                            if c_orig is not None:
                                h_origin_vars[p_n] = _attach_projection_to_origin(c_orig, c_proj)  # type: ignore[assignment]
                            if isinstance(c_arg, ast.Name) and c_arg.id in instance_class_vars:
                                h_inst_vars[p_n] = instance_class_vars[c_arg.id]
                            lit = _eval_literal(c_arg)
                            if lit is not _SENTINEL_UNPARSED:
                                h_env[p_n] = lit
                        h_asserts_added = 0
                        for h_st in h_node.body:
                            for h_sub in ast.walk(h_st):
                                if isinstance(h_sub, ast.Call):
                                    recs = _build_callsite_records_for_call(
                                        h_sub,
                                        callsite_line=st.lineno,
                                        via_helper=h_node.name,
                                        helper_def_line=h_sub.lineno,
                                        env_use=h_env,
                                        inst_vars_use=h_inst_vars,
                                        local_callables_use=set(h_params),
                                    )
                                    merged_h = _merge_callsite_recs_for_origin(recs)
                                    if merged_h is not None:
                                        h_origin_vars[f"__inline_call_{id(h_sub)}"] = merged_h
                                        if isinstance(h_st, ast.Assign) and len(h_st.targets) == 1 and isinstance(h_st.targets[0], ast.Name):
                                            h_origin_vars[h_st.targets[0].id] = merged_h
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
    owner_name_tokens: set[str],
    uncertainty_flags: set[str],
) -> str:
    """Classify structural 2D `Extension(t, C)` role hint (`CLEAR_OWNER`, `CLEAR_NON_OWNER`, `UNKNOWN`).

    Phase 2.1 Fix A: NEVER returns `CLEAR_NON_OWNER` merely because `target_callsites` is empty!
    """
    resolved_callsites = [cs for cs in target_callsites if cs.get("binding_status", "RESOLVED") == "RESOLVED"]
    if not resolved_callsites:
        return "UNKNOWN"

    # Dedicated static parameter table or multi-case list directly exercising target symbol
    if (has_static_param_table and param_row_count >= 2) or has_explicit_list:
        any_varied = any(
            any(b.get("mode") == "explicit_literal" for b in (cs.get("bound_args") or {}).values())
            for cs in resolved_callsites
        )
        if any_varied:
            return "CLEAR_OWNER"

    # Dedicated canonical unit test named directly after target/class token (e.g. `test_parse` for `parse`)
    qual_sym_lower = test_id.split("::", 1)[-1].lower()
    method_leaf = qual_sym_lower.rsplit(".", 1)[-1]
    for tok in owner_name_tokens:
        if tok and method_leaf in {f"test_{tok}", f"test_{tok}_basic", f"test_{tok}_default", f"test_{tok}_params"}:
            return "CLEAR_OWNER"

    # Downstream caller passing ONLY omitted default arguments while testing an unrelated component,
    # with zero ambiguous callsites and zero dynamic/fixture input uncertainty.
    has_ambiguous = any(cs.get("binding_status") == "AMBIGUOUS" for cs in target_callsites)
    blocking_uflags = uncertainty_flags & {"dynamic_parametrize", "dynamic_loop_input", "fixture_injected_params", "dynamic_arg_unpack"}
    all_omitted = (
        not has_ambiguous
        and not blocking_uflags
        and all(
            not cs.get("has_star_unpack")
            and bool(cs.get("bound_args"))
            and all(b.get("mode") == "omitted_default" for b in (cs.get("bound_args") or {}).values())
            for cs in resolved_callsites
        )
    )
    if all_omitted and not any(tok in qual_sym_lower for tok in owner_name_tokens if tok):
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
    descriptors, prod_sigs = _compile_target_descriptors_and_signatures(repo_root, clauses)
    owner_name_tokens: set[str] = {tok for d in descriptors for tok in d["owner_name_tokens"]}

    repo_gates = _scan_repo_warning_gates(repo_root)
    id_res = resolve_test_identities(repo_root, raw_test_ids)
    canonical_ids = list(id_res["canonical_ids"])

    file_ast_cache: dict[str, ast.Module] = {}
    test_models: list[dict[str, Any]] = []
    origin_bound_methods = 0
    origin_semantics_modeled_methods = 0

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

        fn_params = [a.arg for a in fn_node.args.args if a.arg not in {"self", "cls"}]
        param_bound_names = set(param_rows[0].keys()) if param_rows else set()
        unbound_fixture_params = [p for p in fn_params if p not in param_bound_names]
        initial_callable_params = set(fn_params)

        exec_instances: list[dict[str, Any]] = []
        if param_rows:
            for r_idx, row_env in enumerate(param_rows):
                exec_instances.append(
                    _analyze_one_test_execution_env(
                        fn_node, helpers, descriptors, prod_sigs, row_env, r_idx, initial_callable_params
                    )
                )
        else:
            exec_instances.append(
                _analyze_one_test_execution_env(
                    fn_node, helpers, descriptors, prod_sigs, {}, None, initial_callable_params
                )
            )

        all_callsites = [cs for inst in exec_instances for cs in inst["target_callsites"]]
        all_assertions = [a for inst in exec_instances for a in inst["assertions"]]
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
        has_modeled_origin_semantics = any(
            a.get("verified_origin") is not None
            and not str((a.get("predicate") or {}).get("kind") or "unmodeled").startswith("unmodeled")
            for a in all_assertions
        )
        if has_verified_origin:
            origin_bound_methods += 1
        if has_modeled_origin_semantics:
            origin_semantics_modeled_methods += 1

        ext_hint = _infer_extension_role_hint(
            test_id=cid,
            has_static_param_table=bool(param_rows),
            param_row_count=len(param_rows),
            has_explicit_list=has_explicit_list,
            target_callsites=all_callsites,
            owner_name_tokens=owner_name_tokens,
            uncertainty_flags=u_flags,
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
            "has_modeled_origin_semantics": has_modeled_origin_semantics,
            "uncertainty_flags": sorted(u_flags),
            "execution_instances": exec_instances,
        })

    n_mod = len(test_models)
    return {
        "schema": TEST_MODEL_SCHEMA_VERSION,
        "modeler_version": MODELER_ENGINE_VERSION,
        "identity_resolution": id_res,
        "production_signatures_found": sorted(prod_sigs.keys()),
        "repo_gates": repo_gates,
        "test_models": test_models,
        "modeling_metrics": {
            "requested_raw_count": len(raw_test_ids),
            "modeled_method_count": n_mod,
            "origin_bound_method_count": origin_bound_methods,
            "origin_semantics_modeled_method_count": origin_semantics_modeled_methods,
            "origin_resolution_rate": round(origin_bound_methods / n_mod, 4) if n_mod else 0.0,
            "origin_semantics_modeled_rate": round(origin_semantics_modeled_methods / n_mod, 4) if n_mod else 0.0,
        },
    }
