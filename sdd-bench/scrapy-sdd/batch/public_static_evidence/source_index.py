"""Content-addressed repository source & test dependency index for v5.1.

Strictly binds cache keys to actual file SHA-256 contents, analyzer version, and
Python runtime version. Never executes or imports repository code.
"""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

from . import ANALYZER_VERSION

PORTABLE_TEST_RE = re.compile(
    r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$",
    re.IGNORECASE,
)
SKIP_DIRS = {
    ".git", "__pycache__", ".tox", ".nox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", "build", "dist", "node_modules", ".eggs", ".venv", "venv",
}

# Content-addressed in-memory per-file AST summary cache:
# key = (ANALYZER_VERSION, file_role, rel_path, file_sha256)
_PER_FILE_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}


def dotted_expr(node: ast.AST | None) -> str:
    if node is None:
        return ""
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return parts[-1] if parts else ""


def safe_unparse(node: ast.AST | None, max_len: int = 160) -> str:
    if node is None:
        return ""
    try:
        txt = ast.unparse(node)
    except Exception:
        txt = ""
    txt = " ".join(txt.split())
    return txt[:max_len] + ("..." if len(txt) > max_len else "")


def _resolve_relative_module(rel_path: str, level: int, mod: str | None) -> str:
    parts = list(Path(rel_path).parts[:-1])
    up = max(0, level - 1)
    base_parts = parts[: max(0, len(parts) - up)]
    if mod:
        base_parts.extend(mod.split("."))
    return ".".join(p for p in base_parts if p)


def _extract_signature_meta(fn: ast.FunctionDef | ast.AsyncFunctionDef, drop_self: bool = False) -> dict[str, Any]:
    posonly = [a.arg for a in fn.args.posonlyargs]
    regular = [a.arg for a in fn.args.args]
    all_pos = posonly + regular
    if drop_self and all_pos and all_pos[0] in {"self", "cls"}:
        all_pos = all_pos[1:]
    kwonly = [a.arg for a in fn.args.kwonlyargs]

    defaults_map: dict[str, str] = {}
    if fn.args.defaults:
        n_def = len(fn.args.defaults)
        raw_pos = [a.arg for a in (fn.args.posonlyargs + fn.args.args)]
        for arg_name, d_node in zip(raw_pos[-n_def:], fn.args.defaults):
            if not (drop_self and arg_name in {"self", "cls"}):
                defaults_map[arg_name] = safe_unparse(d_node, 60)
    for kw_arg, kw_def in zip(fn.args.kwonlyargs, fn.args.kw_defaults):
        if kw_def is not None:
            defaults_map[kw_arg.arg] = safe_unparse(kw_def, 60)

    return {
        "pos_params": all_pos[:24],
        "kwonly_params": kwonly[:24],
        "defaults": defaults_map,
        "has_vararg": fn.args.vararg is not None,
        "has_kwarg": fn.args.kwarg is not None,
    }


def _extract_fixture_guards(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, Any]:
    """Extract skip/xfail guard conditions and dynamic getfixturevalue dependencies inside a fixture."""
    guards: list[dict[str, Any]] = []
    req_fixtures: list[str] = [a.arg for a in fn.args.args if a.arg not in {"self", "cls", "request"}]
    local_fixture_aliases: dict[str, str] = {}

    def walk_stmts(stmts: list[ast.stmt], cond_stack: list[str]) -> None:
        for st in stmts:
            # Track `parser = request.getfixturevalue("all_parsers")`
            if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                if isinstance(st.value, ast.Call):
                    cd = dotted_expr(st.value.func)
                    if cd.endswith("getfixturevalue") and st.value.args:
                        a0 = st.value.args[0]
                        if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                            fx = a0.value
                            if fx not in req_fixtures:
                                req_fixtures.append(fx)
                            local_fixture_aliases[st.targets[0].id] = fx
            if isinstance(st, ast.If):
                c_str = safe_unparse(st.test, 120)
                walk_stmts(st.body, [*cond_stack, c_str])
                if st.orelse:
                    walk_stmts(st.orelse, [*cond_stack, f"not ({c_str})"])
                continue
            for sub in ast.walk(st) if not isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If)) else []:
                if isinstance(sub, ast.Call):
                    cd = dotted_expr(sub.func)
                    leaf = cd.rsplit(".", 1)[-1]
                    if leaf in {"skip", "xfail", "importorskip"}:
                        reason = ""
                        if sub.args:
                            reason = safe_unparse(sub.args[0], 100)
                        for kw in sub.keywords:
                            if kw.arg == "reason":
                                reason = safe_unparse(kw.value, 100)
                        guards.append({
                            "guard_kind": leaf,
                            "condition": " and ".join(cond_stack) if cond_stack else "unconditional",
                            "reason": reason,
                            "lineno": sub.lineno,
                            "fixture_var_map": dict(local_fixture_aliases),
                        })

    walk_stmts(fn.body, [])
    return {
        "requested_fixtures": req_fixtures[:12],
        "guards": guards[:8],
    }


def _extract_mark_alias_from_assign(target_name: str, val: ast.expr, lineno: int, end_lineno: int) -> dict[str, Any] | None:
    """Detect module-level decorator aliases such as `skip_pyarrow = pytest.mark.usefixtures('pyarrow_skip')`."""
    calls: list[ast.Call] = [n for n in ast.walk(val) if isinstance(n, ast.Call)]
    if not calls:
        d = dotted_expr(val)
        if any(k in d.lower() for k in ("skip", "xfail", "mark")):
            return {
                "name": target_name,
                "lineno": lineno,
                "end_lineno": end_lineno,
                "expr": safe_unparse(val, 140),
                "usefixtures": [],
                "guard_kind": "mark_alias",
                "condition": "",
            }
        return None

    usefixtures: list[str] = []
    guard_kind = ""
    cond = ""
    for c in calls:
        cd = dotted_expr(c.func)
        leaf = cd.rsplit(".", 1)[-1]
        if leaf == "usefixtures":
            guard_kind = guard_kind or "usefixtures"
            for a in c.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    usefixtures.append(a.value)
        elif leaf in {"skipif", "skip", "xfail", "skipUnless", "skipIf", "backend", "mpl_image_compare", "image_comparison"}:
            guard_kind = leaf
            if c.args:
                cond = safe_unparse(c.args[0], 120)
    if not guard_kind and not any(k in target_name.lower() for k in ("skip", "xfail", "needs_", "requires_", "image_comparison")):
        return None
    return {
        "name": target_name,
        "lineno": lineno,
        "end_lineno": end_lineno,
        "expr": safe_unparse(val, 140),
        "usefixtures": usefixtures,
        "guard_kind": guard_kind or "decorator_alias",
        "condition": cond,
    }


def _summarize_prod_file(rel_path: str, src: str, file_sha: str) -> dict[str, Any]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return {"ok": False, "symbols": [], "reexports": {}}

    symbols: list[dict[str, Any]] = []
    reexports: dict[str, str] = {}

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            mod = _resolve_relative_module(rel_path, node.level, node.module) if node.level > 0 else (node.module or "")
            for al in node.names:
                if al.name != "*":
                    reexports[al.asname or al.name] = f"{mod}.{al.name}".strip(".")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            dec_leaves = {dotted_expr(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1] for d in node.decorator_list}
            if "overload" in dec_leaves:
                continue
            sig = _extract_signature_meta(node, drop_self=False)
            symbols.append({
                "rel_path": rel_path,
                "file_sha256": file_sha,
                "qual_name": node.name,
                "leaf": node.name,
                "kind": "function",
                "lineno": node.lineno,
                "end_lineno": node.end_lineno or node.lineno,
                **sig,
            })
        elif isinstance(node, ast.ClassDef):
            init_sig: dict[str, Any] = {
                "pos_params": [], "kwonly_params": [], "defaults": {}, "has_vararg": False, "has_kwarg": False
            }
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    item_decs = {dotted_expr(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1] for d in item.decorator_list}
                    if "overload" in item_decs:
                        continue
                    if item.name == "__init__":
                        init_sig = _extract_signature_meta(item, drop_self=True)
                    elif not item.name.startswith("__") or item.name in {"__call__", "__getitem__", "__setitem__"}:
                        msig = _extract_signature_meta(item, drop_self=True)
                        symbols.append({
                            "rel_path": rel_path,
                            "file_sha256": file_sha,
                            "qual_name": f"{node.name}.{item.name}",
                            "leaf": item.name,
                            "kind": "method",
                            "lineno": item.lineno,
                            "end_lineno": item.end_lineno or item.lineno,
                            **msig,
                        })
            symbols.append({
                "rel_path": rel_path,
                "file_sha256": file_sha,
                "qual_name": node.name,
                "leaf": node.name,
                "kind": "class",
                "lineno": node.lineno,
                "end_lineno": node.end_lineno or node.lineno,
                **init_sig,
            })

    return {"ok": True, "symbols": symbols, "reexports": reexports}


def _summarize_test_or_conftest_file(rel_path: str, src: str, file_sha: str, is_conftest: bool) -> dict[str, Any]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return {"ok": False, "imports": {}, "mark_aliases": {}, "fixtures": [], "helpers": {}, "tests": [], "classes": {}}

    imports: dict[str, str] = {}
    mark_aliases: dict[str, dict[str, Any]] = {}
    module_globals: dict[str, dict[str, Any]] = {}
    fixtures: list[dict[str, Any]] = []
    helpers: dict[str, dict[str, Any]] = {}
    tests: list[dict[str, Any]] = []
    classes: dict[str, dict[str, Any]] = {}

    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            mod = _resolve_relative_module(rel_path, node.level, node.module) if node.level > 0 else (node.module or "")
            for al in node.names:
                if al.name != "*":
                    imports[al.asname or al.name] = f"{mod}.{al.name}".strip(".")
        elif isinstance(node, ast.Import):
            for al in node.names:
                imports[al.asname or al.name.split(".")[0]] = al.name
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    ma = _extract_mark_alias_from_assign(tgt.id, node.value, node.lineno, node.end_lineno or node.lineno)
                    if ma is not None:
                        mark_aliases[tgt.id] = ma
                    module_globals[tgt.id] = {
                        "lineno": node.lineno,
                        "end_lineno": node.end_lineno or node.lineno,
                        "expr": safe_unparse(node.value, 140),
                    }

    dir_prefix = str(Path(rel_path).parent)
    if dir_prefix == ".":
        dir_prefix = ""

    def summarize_helper(fn: ast.FunctionDef | ast.AsyncFunctionDef, q_name: str) -> dict[str, Any]:
        called_leaves: set[str] = set()
        kw_pairs: list[tuple[str, str, int]] = []
        has_assert = False
        ordered_list_assert = False
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Assert):
                has_assert = True
            elif isinstance(sub, ast.Call):
                cd = dotted_expr(sub.func)
                leaf = cd.rsplit(".", 1)[-1]
                if leaf:
                    called_leaves.add(leaf)
                if leaf.startswith("assert") or leaf in {"compare_figure", "check_figures_equal"}:
                    has_assert = True
                    if leaf in {"assertEqual", "assertListEqual", "assertSequenceEqual"}:
                        ordered_list_assert = True
                for kw in sub.keywords:
                    if kw.arg:
                        kw_pairs.append((kw.arg, safe_unparse(kw.value, 40), sub.lineno))
            elif isinstance(sub, ast.ListComp):
                ordered_list_assert = ordered_list_assert or has_assert
        return {
            "rel_path": rel_path,
            "file_sha256": file_sha,
            "qual_name": q_name,
            "leaf": fn.name,
            "lineno": fn.lineno,
            "end_lineno": fn.end_lineno or fn.lineno,
            "called_leaves": sorted(called_leaves)[:30],
            "kw_pairs": kw_pairs[:20],
            "has_assert": has_assert,
            "ordered_list_assert": ordered_list_assert,
        }

    def summarize_test(
        fn: ast.FunctionDef | ast.AsyncFunctionDef,
        q_name: str,
        cls_name: str | None,
        cls_bases: list[str],
        cls_decorators: list[str],
    ) -> dict[str, Any]:
        dec_start = min([fn.lineno] + [d.lineno for d in fn.decorator_list])
        dec_names: list[str] = list(cls_decorators)
        usefixtures: list[str] = []
        for d in fn.decorator_list:
            t = d.func if isinstance(d, ast.Call) else d
            dn = dotted_expr(t)
            if dn:
                dec_names.append(dn.rsplit(".", 1)[-1])
            if isinstance(d, ast.Call) and dn.rsplit(".", 1)[-1] == "usefixtures":
                for a in d.args:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        usefixtures.append(a.value)

        called_leaves: set[str] = set()
        kw_names: set[str] = set()
        str_samples: list[str] = []
        raises_warns: set[str] = set()
        has_namespace_dict = False
        has_single_line_no_nl_str = False
        has_dup_csv_or_mangled_key = False
        has_float_int_literal = False
        for d in fn.decorator_list:
            # Do not treat @parametrize("a, b", [...]) parameter-name header arg0 as a test input string literal
            d_is_param = isinstance(d, ast.Call) and dotted_expr(d.func).rsplit(".", 1)[-1] == "parametrize"
            d_nodes = list(d.args[1:]) + [kw.value for kw in d.keywords] if d_is_param else [d]
            for root_n in d_nodes:
                for sub in ast.walk(root_n):
                    if isinstance(sub, ast.Attribute) and sub.attr == "__dict__":
                        has_namespace_dict = True
                    elif isinstance(sub, ast.Constant) and isinstance(sub.value, str) and len(sub.value) <= 64:
                        if len(str_samples) < 20:
                            str_samples.append(sub.value)
                        if "\n" not in sub.value and "\r" not in sub.value and ("," in sub.value or ";" in sub.value or "\t" in sub.value):
                            has_single_line_no_nl_str = True
                    elif isinstance(sub, ast.Constant) and isinstance(sub.value, float) and sub.value.is_integer():
                        has_float_int_literal = True
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Call):
                cd = dotted_expr(sub.func)
                leaf = cd.rsplit(".", 1)[-1]
                if leaf:
                    called_leaves.add(leaf)
                    if leaf in {"vars", "dir", "getmembers"}:
                        has_namespace_dict = True
                if leaf in {"raises", "assertRaises", "assertRaisesRegex", "warns", "assertWarns", "deprecated_call"} and sub.args:
                    ed = dotted_expr(sub.args[0]).rsplit(".", 1)[-1]
                    if ed:
                        raises_warns.add(ed)
                for kw in sub.keywords:
                    if kw.arg:
                        kw_names.add(kw.arg)
            elif isinstance(sub, ast.Attribute) and sub.attr == "__dict__":
                has_namespace_dict = True
            elif isinstance(sub, ast.Constant):
                if isinstance(sub.value, str) and 1 <= len(sub.value) <= 80:
                    s_val = sub.value
                    if len(str_samples) < 24:
                        str_samples.append(s_val)
                    if "\n" not in s_val and "\r" not in s_val and ("," in s_val or ";" in s_val or "\t" in s_val):
                        has_single_line_no_nl_str = True
                        toks = [x.strip() for x in s_val.split(",")]
                        if len(toks) >= 2 and len(set(toks)) < len(toks):
                            has_dup_csv_or_mangled_key = True
                elif isinstance(sub.value, float) and sub.value.is_integer():
                    has_float_int_literal = True
            elif isinstance(sub, ast.Dict):
                d_keys = [k.value for k in sub.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
                if any("." in k and k.split(".", 1)[0] in d_keys for k in d_keys):
                    has_dup_csv_or_mangled_key = True

        args_list = [
            a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
            if a.arg not in {"self", "cls"}
        ]
        return {
            "test_id": f"{rel_path}::{q_name}",
            "rel_path": rel_path,
            "file_sha256": file_sha,
            "qual_name": q_name,
            "leaf": fn.name,
            "class_name": cls_name,
            "base_classes": cls_bases,
            "decorator_start_line": dec_start,
            "lineno": fn.lineno,
            "end_lineno": fn.end_lineno or fn.lineno,
            "is_async": isinstance(fn, ast.AsyncFunctionDef),
            "decorators": dec_names[:12],
            "direct_usefixtures": usefixtures[:8],
            "arg_names": args_list[:16],
            "called_leaves": sorted(called_leaves)[:60],
            "kw_names": sorted(kw_names)[:30],
            "raises_warns": sorted(raises_warns)[:10],
            "str_samples": str_samples[:24],
            "has_namespace_dict": has_namespace_dict,
            "has_single_line_no_nl_str": has_single_line_no_nl_str,
            "has_dup_csv_or_mangled_key": has_dup_csv_or_mangled_key,
            "has_float_int_literal": has_float_int_literal,
        }

    def walk_scope(
        body: list[ast.stmt],
        scope: tuple[str, ...] = (),
        cls_bases: list[str] | None = None,
        cls_decs: list[str] | None = None,
    ) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                q_cls = ".".join((*scope, node.name))
                bases = [dotted_expr(b) for b in node.bases if dotted_expr(b)]
                cdecs = []
                for d in node.decorator_list:
                    dn = dotted_expr(d.func if isinstance(d, ast.Call) else d)
                    if dn:
                        cdecs.append(dn.rsplit(".", 1)[-1])
                classes[q_cls] = {
                    "rel_path": rel_path,
                    "qual_name": q_cls,
                    "bases": bases,
                    "decorators": cdecs,
                    "lineno": node.lineno,
                    "end_lineno": node.end_lineno or node.lineno,
                }
                walk_scope(node.body, (*scope, node.name), bases, cdecs)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q_fn = ".".join((*scope, node.name))
                decs = [
                    dotted_expr(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1]
                    for d in node.decorator_list
                ]
                is_fix = any(d in {"fixture", "fixturefunc"} for d in decs)
                if is_fix:
                    fg = _extract_fixture_guards(node)
                    fixtures.append({
                        "name": node.name,
                        "qual_name": q_fn,
                        "rel_path": rel_path,
                        "dir_prefix": dir_prefix,
                        "file_sha256": file_sha,
                        "lineno": node.lineno,
                        "end_lineno": node.end_lineno or node.lineno,
                        **fg,
                    })
                elif not is_conftest and node.name.startswith("test"):
                    tests.append(
                        summarize_test(
                            node,
                            q_fn,
                            scope[-1] if scope else None,
                            cls_bases or [],
                            cls_decs or [],
                        )
                    )
                else:
                    helpers[q_fn] = summarize_helper(node, q_fn)

    walk_scope(tree.body)
    return {
        "ok": True,
        "imports": imports,
        "mark_aliases": mark_aliases,
        "module_globals": module_globals,
        "fixtures": fixtures,
        "helpers": helpers,
        "tests": tests,
        "classes": classes,
    }


@dataclass
class RepoSourceIndex:
    repo_root: Path
    tree_sha256: str
    analyzer_version: str
    file_hashes: dict[str, str] = field(default_factory=dict)
    prod_by_leaf_lower: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    prod_reexports: dict[str, dict[str, str]] = field(default_factory=dict)
    fixtures_by_name: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    test_files: dict[str, dict[str, Any]] = field(default_factory=dict)
    conftest_files: dict[str, dict[str, Any]] = field(default_factory=dict)
    all_tests: list[dict[str, Any]] = field(default_factory=list)
    tests_by_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    tests_by_called_leaf_lower: dict[str, list[str]] = field(default_factory=dict)
    cache_hit: bool = False

    def resolve_fixture_for_test_file(self, test_rel_path: str, fixture_name: str) -> tuple[str, list[dict[str, Any]]]:
        """Resolve pytest fixture definition respecting conftest.py directory shadowing.

        Priority:
        1. Same test file definition
        2. Nearest ancestor `conftest.py` whose `dir_prefix` is an ancestor of `test_rel_path`
        3. Unscoped / cross-plugin fixture definitions (marked `ambiguous` if >1)
        """
        defs = self.fixtures_by_name.get(fixture_name) or []
        if not defs:
            return "unresolved", []
        same_file = [d for d in defs if d["rel_path"] == test_rel_path]
        if len(same_file) == 1:
            return "resolved", same_file

        test_parts = Path(test_rel_path).parent.parts
        ancestor_matches: list[tuple[int, dict[str, Any]]] = []
        for d in defs:
            if not d["rel_path"].endswith("conftest.py"):
                continue
            c_parts = Path(d["dir_prefix"]).parts if d["dir_prefix"] else ()
            if len(c_parts) <= len(test_parts) and test_parts[: len(c_parts)] == c_parts:
                ancestor_matches.append((len(c_parts), d))

        if ancestor_matches:
            max_depth = max(depth for depth, _ in ancestor_matches)
            nearest = [d for depth, d in ancestor_matches if depth == max_depth]
            return ("resolved" if len(nearest) == 1 else "ambiguous"), nearest

        return ("resolved" if len(defs) == 1 else "ambiguous"), defs[:4]

    def resolve_mark_alias(self, test_rel_path: str, dec_name: str) -> tuple[str, list[dict[str, Any]]]:
        """Resolve module-level or imported decorator alias (e.g. `@skip_pyarrow`)."""
        tf = self.test_files.get(test_rel_path) or {}
        local_ma = (tf.get("mark_aliases") or {}).get(dec_name)
        if local_ma is not None:
            return "resolved", [{**local_ma, "rel_path": test_rel_path, "file_sha256": self.file_hashes.get(test_rel_path, "")}]

        # Check explicit import target in test file
        imp_target = (tf.get("imports") or {}).get(dec_name, "")
        matches: list[dict[str, Any]] = []
        if imp_target:
            mod_part = imp_target.rsplit(".", 1)[0].replace(".", "/")
            sym_part = imp_target.rsplit(".", 1)[-1]
            for cand_rel, meta in (*self.conftest_files.items(), *self.test_files.items()):
                if cand_rel.endswith(f"{mod_part}.py") or cand_rel.endswith(f"{mod_part}/__init__.py"):
                    ma = (meta.get("mark_aliases") or {}).get(sym_part)
                    if ma is not None:
                        matches.append({**ma, "rel_path": cand_rel, "file_sha256": self.file_hashes.get(cand_rel, "")})
            if matches:
                return ("resolved" if len(matches) == 1 else "ambiguous"), matches

        # Fallback search across ancestor conftest.py files
        test_parts = Path(test_rel_path).parent.parts
        for c_rel, meta in self.conftest_files.items():
            ma = (meta.get("mark_aliases") or {}).get(dec_name)
            if ma is not None:
                c_parts = Path(c_rel).parent.parts if str(Path(c_rel).parent) != "." else ()
                if len(c_parts) <= len(test_parts) and test_parts[: len(c_parts)] == c_parts:
                    matches.append({**ma, "rel_path": c_rel, "file_sha256": self.file_hashes.get(c_rel, "")})
        if matches:
            return ("resolved" if len(matches) == 1 else "ambiguous"), matches
        return "unresolved", []


def _build_tests_by_called_leaf_lower(
    all_tests: list[dict[str, Any]],
    test_files: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Build deterministic lowercase callee-leaf -> sorted unique test IDs (direct + 1-hop same-file helpers)."""
    by_leaf: dict[str, list[str]] = defaultdict(list)
    for t in all_tests:
        for lf in t["called_leaves"]:
            by_leaf[lf.lower()].append(t["test_id"])
        tf_helpers = (test_files.get(t["rel_path"]) or {}).get("helpers") or {}
        for lf in t["called_leaves"]:
            h_rec = tf_helpers.get(lf) or (tf_helpers.get(f"{t['class_name']}.{lf}") if t["class_name"] else None)
            if h_rec:
                for h_lf in h_rec.get("called_leaves") or []:
                    by_leaf[h_lf.lower()].append(t["test_id"])
    return {k: sorted(set(v)) for k, v in by_leaf.items()}


def build_or_load_source_index(
    repo_root: Path,
    *,
    cache_dir: Path | None = None,
    use_disk_cache: bool = True,
) -> RepoSourceIndex:
    """Build or load content-hashed `RepoSourceIndex` for `repo_root`."""
    repo_root = repo_root.resolve()
    file_entries: list[tuple[str, str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith("."))
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            full = Path(dirpath) / fname
            if full.is_symlink() and not full.is_file():
                continue
            rel = full.relative_to(repo_root).as_posix()
            try:
                raw = full.read_bytes()
            except OSError:
                continue
            fsha = hashlib.sha256(raw).hexdigest()
            file_entries.append((rel, fsha, full))

    tree_hasher = hashlib.sha256()
    tree_hasher.update(f"{ANALYZER_VERSION}::py{sys.version_info.major}.{sys.version_info.minor}\n".encode("utf-8"))
    for rel, fsha, _ in file_entries:
        tree_hasher.update(f"{rel}\t{fsha}\n".encode("utf-8"))
    tree_sha = tree_hasher.hexdigest()

    disk_file: Path | None = None
    if use_disk_cache and cache_dir is not None:
        cache_dir.mkdir(parents=True, exist_ok=True)
        disk_file = cache_dir / f"source-index-{tree_sha[:24]}.json"
        if disk_file.is_file():
            try:
                cached = json.loads(disk_file.read_text(encoding="utf-8"))
                if cached.get("tree_sha256") == tree_sha and cached.get("analyzer_version") == ANALYZER_VERSION:
                    idx = RepoSourceIndex(
                        repo_root=repo_root,
                        tree_sha256=tree_sha,
                        analyzer_version=ANALYZER_VERSION,
                        file_hashes=cached["file_hashes"],
                        prod_by_leaf_lower=cached["prod_by_leaf_lower"],
                        prod_reexports=cached["prod_reexports"],
                        fixtures_by_name=cached["fixtures_by_name"],
                        test_files=cached["test_files"],
                        conftest_files=cached["conftest_files"],
                        all_tests=cached["all_tests"],
                    )
                    idx.tests_by_id = {t["test_id"]: t for t in idx.all_tests}
                    idx.tests_by_called_leaf_lower = _build_tests_by_called_leaf_lower(idx.all_tests, idx.test_files)
                    idx.cache_hit = True
                    return idx
            except Exception:
                pass

    file_hashes: dict[str, str] = {}
    prod_by_leaf_lower: dict[str, list[dict[str, Any]]] = defaultdict(list)
    prod_reexports: dict[str, dict[str, str]] = {}
    fixtures_by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    test_files: dict[str, dict[str, Any]] = {}
    conftest_files: dict[str, dict[str, Any]] = {}
    all_tests: list[dict[str, Any]] = []

    for rel, fsha, full in file_entries:
        file_hashes[rel] = fsha
        is_conftest = Path(rel).name == "conftest.py"
        is_test = (not is_conftest) and bool(PORTABLE_TEST_RE.search(rel))
        role = "conftest" if is_conftest else ("test" if is_test else "prod")
        ckey = (ANALYZER_VERSION, role, rel, fsha)
        summary = _PER_FILE_CACHE.get(ckey)
        if summary is None:
            try:
                src = full.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if role == "prod":
                summary = _summarize_prod_file(rel, src, fsha)
            else:
                summary = _summarize_test_or_conftest_file(rel, src, fsha, is_conftest=is_conftest)
            if len(_PER_FILE_CACHE) < 120_000:
                _PER_FILE_CACHE[ckey] = summary

        if not summary.get("ok"):
            continue

        if role == "prod":
            for sym in summary["symbols"]:
                prod_by_leaf_lower[sym["leaf"].lower()].append(sym)
            if summary["reexports"]:
                prod_reexports[rel] = summary["reexports"]
        elif role == "conftest":
            conftest_files[rel] = summary
            for fx in summary["fixtures"]:
                fixtures_by_name[fx["name"]].append(fx)
        else:
            test_files[rel] = summary
            for fx in summary["fixtures"]:
                fixtures_by_name[fx["name"]].append(fx)
            all_tests.extend(summary["tests"])

    idx = RepoSourceIndex(
        repo_root=repo_root,
        tree_sha256=tree_sha,
        analyzer_version=ANALYZER_VERSION,
        file_hashes=file_hashes,
        prod_by_leaf_lower=dict(prod_by_leaf_lower),
        prod_reexports=prod_reexports,
        fixtures_by_name=dict(fixtures_by_name),
        test_files=test_files,
        conftest_files=conftest_files,
        all_tests=all_tests,
    )
    idx.tests_by_id = {t["test_id"]: t for t in all_tests}
    idx.tests_by_called_leaf_lower = _build_tests_by_called_leaf_lower(all_tests, test_files)
    idx.cache_hit = False

    if disk_file is not None:
        payload = {
            "tree_sha256": tree_sha,
            "analyzer_version": ANALYZER_VERSION,
            "file_hashes": idx.file_hashes,
            "prod_by_leaf_lower": idx.prod_by_leaf_lower,
            "prod_reexports": idx.prod_reexports,
            "fixtures_by_name": idx.fixtures_by_name,
            "test_files": idx.test_files,
            "conftest_files": idx.conftest_files,
            "all_tests": idx.all_tests,
        }
        tmp_f = disk_file.with_suffix(f".{os.getpid()}.tmp")
        tmp_f.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="replace"))
        tmp_f.replace(disk_file)

    return idx
