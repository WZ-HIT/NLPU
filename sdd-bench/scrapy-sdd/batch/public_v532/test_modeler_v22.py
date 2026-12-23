"""Enhanced cross-file Python test semantic modeler for v5.3.2 (`parser_profile == "v2.2"`).

Pure stdlib AST analysis (zero code execution). Implements Phase 3.3 P0 & P1 coverage upgrades:
- P0.1: `import mod as alias` / `from mod import sym as alias` & module-attribute symbol binding
  (degrades to `AMBIGUOUS` / `UNKNOWN_TARGET` on shadowing, reassignment, or conflicting module path).
- P0.2: Cross-file 1-hop helper call & return-value provenance (`test -> helper -> target -> var`)
  with argument mapping and explicit multi-edge provenance chains (single unambiguous return only).
- P0.3: `pytest` fixture `return` / `yield` object & target provenance following nearest-scope
  precedence (class -> file -> imported fixture modules -> nearest `conftest.py` to repo root).
- P1.1: Inherited test classes (cross-file depth <= 4), `setUp`/`setUpClass`/`setUpTestData`
  `self.<attr> = ClassName(...)` receiver tracking, & cross-file production signature MRO lookup.
- P1.2: Module-level & class-level immutable literal constant propagation into `@parametrize` and
  single-assignment local constants (reassigned vars excluded).
- P1.3: Derived assertion provenance (`result.attr`, `len(result)`, `result.count(sub)`) preserving
  `verified_origin` with explicit `projection="attr:<name>"` so `verifier_v22` never conflates
  `result.attr == 200` with `result == 200`.
- Clean Cartesian separation when `target_anchor.file_path` is itself a test file (`non_target_test_anchor_pair`).
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import tokenize
from typing import Any

_REGEX_META_RE = re.compile(r"[\\^$*+?|()\[\]{}]")

from public_v53.identity import decorator_leaf_names, dotted_expr, is_valid_test_relpath, resolve_test_identities  # type: ignore
from public_v53.test_modeler import (  # type: ignore
    _ALL_RECOGNIZED_ASSERT_LEAVES,
    _APPROX_OR_STRUCTURAL_ASSERT_WRAPPERS,
    _BUILTIN_CALLABLE_NAMES,
    _EXACT_OR_STRUCTURAL_ASSERT_WRAPPERS,
    _SENTINEL_UNPARSED,
    _attach_projection_to_origin,
    _bind_call_arguments,
    _build_fn_sig_record,
    _constructed_class_leaf,
    _eval_literal as _base_eval_literal,
    _scan_repo_warning_gates,
)

TEST_MODEL_V22_SCHEMA_VERSION = "v532-test-semantic-model-v2.2"
MODELER_V22_ENGINE_VERSION = "public-v532-spec-p_v2.2"

_MAX_MRO_DEPTH = 4
_NON_PY_EXTENSIONS = frozenset({".c", ".h", ".cc", ".cpp", ".pyx", ".pxd", ".so", ".rs", ".go", ".js", ".ts"})


class _RepoAstCache:
    """Lightweight read-only AST & module-resolution cache rooted at `/workspace`."""

    def __init__(self, repo_root: Path) -> None:
        self.repo_root = repo_root.resolve()
        self._trees: dict[str, ast.Module | None] = {}
        self._imports: dict[str, dict[str, Any]] = {}
        self._consts: dict[str, dict[str, Any]] = {}
        self._fixtures: dict[str, dict[str, list[dict[str, Any]]]] = {}
        self._classes: dict[str, dict[str, ast.ClassDef]] = {}

    def load_tree(self, rel_path: str) -> ast.Module | None:
        rel = rel_path.replace("\\", "/").lstrip("./")
        if not rel or not rel.endswith(".py") or ".." in Path(rel).parts:
            return None
        if rel not in self._trees:
            fp = self.repo_root / rel
            try:
                if not fp.is_file() or not fp.resolve().is_relative_to(self.repo_root):
                    self._trees[rel] = None
                    return None
                with tokenize.open(fp) as stream:
                    self._trees[rel] = ast.parse(stream.read())
            except (OSError, UnicodeError, SyntaxError):
                self._trees[rel] = None
        return self._trees[rel]

    def resolve_module_file(self, current_rel: str, module_name: str, level: int = 0) -> str | None:
        """Resolve an absolute or relative Python import to a workspace-relative `.py` file if unique."""
        cur_dir = Path(current_rel).parent
        if level > 0:
            base = cur_dir
            for _ in range(level - 1):
                if base == Path(".") or str(base) == "":
                    return None
                base = base.parent
            cand_root = base / module_name.replace(".", "/") if module_name else base
            candidates = [
                str(cand_root).rstrip("/") + ".py",
                str(cand_root / "__init__.py"),
            ]
        else:
            if not module_name:
                return None
            mod_rel = module_name.replace(".", "/")
            candidates = [
                f"{mod_rel}.py",
                f"{mod_rel}/__init__.py",
                f"src/{mod_rel}.py",
                f"src/{mod_rel}/__init__.py",
                f"lib/{mod_rel}.py",
                f"lib/{mod_rel}/__init__.py",
            ]
            # Also try relative to top-level package roots (e.g. `tests/helpers.py`)
            cur_parts = Path(current_rel).parts
            if cur_parts and cur_parts[0] in {"tests", "test"}:
                candidates.append(f"{cur_parts[0]}/{mod_rel}.py")
                candidates.append(f"{cur_parts[0]}/{mod_rel}/__init__.py")

        seen: list[str] = []
        for c in candidates:
            norm = c.replace("\\", "/").lstrip("./")
            if not norm or ".." in Path(norm).parts:
                continue
            fp = self.repo_root / norm
            try:
                if fp.is_file() and fp.resolve().is_relative_to(self.repo_root):
                    if norm not in seen:
                        seen.append(norm)
            except OSError:
                continue
        return seen[0] if len(seen) == 1 else None

    def get_imports(self, rel_path: str) -> dict[str, Any]:
        """Return `{modules: {local: rel_file}, symbols: {local: (rel_file, sym_name)}, shadowed: set[str]}`."""
        if rel_path in self._imports:
            return self._imports[rel_path]
        tree = self.load_tree(rel_path)
        modules: dict[str, str] = {}
        symbols: dict[str, tuple[str, str]] = {}
        raw_mods: dict[str, str] = {}
        shadowed: set[str] = set()
        if tree is not None:
            for node in tree.body:
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        local = alias.asname or alias.name.split(".")[0]
                        target_mod = alias.name if alias.asname else alias.name.split(".")[0]
                        resolved = self.resolve_module_file(rel_path, target_mod, level=0)
                        if local in modules or local in symbols:
                            shadowed.add(local)
                        elif resolved is not None:
                            modules[local] = resolved
                        raw_mods[local] = target_mod
                elif isinstance(node, ast.ImportFrom):
                    mod = node.module or ""
                    lvl = int(node.level or 0)
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        local = alias.asname or alias.name
                        if local in modules or local in symbols:
                            shadowed.add(local)
                            continue
                        # Could be `from pkg import submod` OR `from pkg.mod import sym`
                        submod_name = f"{mod}.{alias.name}" if mod else alias.name
                        sub_file = self.resolve_module_file(rel_path, submod_name, level=lvl)
                        mod_file = self.resolve_module_file(rel_path, mod, level=lvl) if mod or lvl else None
                        if mod_file is not None:
                            symbols[local] = (mod_file, alias.name)
                            if sub_file is not None and not Path(mod_file).name == "__init__.py":
                                # Wait — both unlikely unless package; prefer symbol unless module file is __init__.py
                                pass
                            if sub_file is not None and mod_file.endswith("__init__.py"):
                                # Keep in modules too only if submod is imported explicitly
                                modules[local] = sub_file
                        elif sub_file is not None:
                            modules[local] = sub_file
                        raw_mods[local] = submod_name if not mod_file else f"{mod}.{alias.name}"

        out = {"modules": modules, "symbols": symbols, "raw_mods": raw_mods, "shadowed": shadowed}
        self._imports[rel_path] = out
        return out

    def get_classes(self, rel_path: str) -> dict[str, ast.ClassDef]:
        if rel_path not in self._classes:
            tree = self.load_tree(rel_path)
            cmap: dict[str, ast.ClassDef] = {}
            leaf_counts: dict[str, int] = {}
            leaf_nodes: dict[str, ast.ClassDef] = {}

            def _index_cls(stmts: list[ast.stmt], prefix: str) -> None:
                for n in stmts:
                    if isinstance(n, ast.ClassDef):
                        qname = f"{prefix}.{n.name}" if prefix else n.name
                        if qname not in cmap:
                            cmap[qname] = n
                        leaf_counts[n.name] = leaf_counts.get(n.name, 0) + 1
                        leaf_nodes.setdefault(n.name, n)
                        _index_cls(n.body, qname)

            if tree is not None:
                _index_cls(tree.body, "")
                for ln, cnt in leaf_counts.items():
                    if cnt == 1 and ln not in cmap:
                        cmap[ln] = leaf_nodes[ln]
            self._classes[rel_path] = cmap
        return self._classes[rel_path]

    def get_single_assigned_constants(self, rel_path: str) -> dict[str, Any]:
        """Collect module-level single-assigned literal constants (excluding reassigned names)."""
        if rel_path in self._consts:
            return self._consts[rel_path]
        tree = self.load_tree(rel_path)
        assign_counts: dict[str, int] = {}
        raw_nodes: dict[str, ast.AST] = {}
        if tree is not None:
            for st in tree.body:
                if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
                    k = st.targets[0].id
                    assign_counts[k] = assign_counts.get(k, 0) + 1
                    raw_nodes[k] = st.value
                elif isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and st.value is not None:
                    k = st.target.id
                    assign_counts[k] = assign_counts.get(k, 0) + 1
                    raw_nodes[k] = st.value
        consts: dict[str, Any] = {}
        for k, cnt in assign_counts.items():
            if cnt == 1:
                v = _base_eval_literal(raw_nodes[k])
                if v is not _SENTINEL_UNPARSED:
                    consts[k] = v
        self._consts[rel_path] = consts
        return consts

    def get_fixtures_in_file(self, rel_path: str) -> dict[str, list[dict[str, Any]]]:
        """Index `@pytest.fixture` functions at module level in `rel_path`."""
        if rel_path in self._fixtures:
            return self._fixtures[rel_path]
        tree = self.load_tree(rel_path)
        out: dict[str, list[dict[str, Any]]] = {}
        if tree is not None:
            for st in tree.body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    decs = decorator_leaf_names(list(st.decorator_list))
                    if "fixture" in decs:
                        out.setdefault(st.name, []).append({"file": rel_path, "node": st, "scope": "file"})
        self._fixtures[rel_path] = out
        return out


def _eval_literal_with_env(node: ast.AST, env_bindings: dict[str, Any]) -> Any:
    """Evaluate literal AST or lookup single-assigned constant/parameter name from `env_bindings`."""
    if isinstance(node, ast.Name) and node.id in env_bindings:
        return env_bindings[node.id]
    v = _base_eval_literal(node)
    if v is not _SENTINEL_UNPARSED:
        return v
    if isinstance(node, (ast.Tuple, ast.List)):
        items = [_eval_literal_with_env(e, env_bindings) for e in node.elts]
        if any(x is _SENTINEL_UNPARSED for x in items):
            return _SENTINEL_UNPARSED
        return tuple(items) if isinstance(node, ast.Tuple) else items
    if isinstance(node, ast.Call) and dotted_expr(node.func).rsplit(".", 1)[-1] == "param":
        items = [_eval_literal_with_env(a, env_bindings) for a in node.args]
        if any(x is _SENTINEL_UNPARSED for x in items):
            return _SENTINEL_UNPARSED
        return items[0] if len(items) == 1 else tuple(items)
    return _SENTINEL_UNPARSED


def _parse_parametrize_rows_v22(
    decs: list[ast.expr],
    const_env: dict[str, Any],
) -> tuple[list[dict[str, Any]], bool, list[int], bool]:
    """Extract static `@parametrize` rows including single-assigned module/class constant tables."""
    tables: list[list[dict[str, Any]]] = []
    has_dynamic = False
    used_const_prop = False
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

        if isinstance(vals_arg, ast.Name) and vals_arg.id in const_env:
            used_const_prop = True
        lit_vals = _eval_literal_with_env(vals_arg, const_env)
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
        return [], has_dynamic, dec_lines, used_const_prop

    combined = tables[0]
    for nxt in tables[1:]:
        if len(combined) * len(nxt) > 24:
            has_dynamic = True
            break
        combined = [{**a, **b} for a in combined for b in nxt]
    return combined, has_dynamic, dec_lines, used_const_prop


def _find_method_in_crossfile_mro(
    cache: _RepoAstCache,
    start_rel: str,
    cls_name: str,
    method_name: str,
    max_depth: int = _MAX_MRO_DEPTH,
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, str | None, list[dict[str, Any]]]:
    """BFS across same-file and imported cross-file base classes up to `max_depth`."""
    queue: list[tuple[str, str, int, list[dict[str, Any]]]] = [(start_rel, cls_name, 0, [])]
    visited: set[tuple[str, str]] = set()
    while queue:
        cur_rel, cur_cls, depth, chain = queue.pop(0)
        if (cur_rel, cur_cls) in visited or depth > max_depth:
            continue
        visited.add((cur_rel, cur_cls))
        c_node = cache.get_classes(cur_rel).get(cur_cls)
        if c_node is None:
            continue
        for item in c_node.body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == method_name:
                return item, cur_rel, chain
        if depth >= max_depth:
            continue
        imps = cache.get_imports(cur_rel)
        for base in c_node.bases:
            b_d = dotted_expr(base)
            b_leaf = b_d.rsplit(".", 1)[-1] if b_d else ""
            if not b_leaf or b_leaf in {"object", "TestCase", "SimpleTestCase", "TransactionTestCase"}:
                continue
            if b_leaf in cache.get_classes(cur_rel):
                queue.append((cur_rel, b_leaf, depth + 1, [*chain, {"edge": "mro_same_file", "from": cur_cls, "to": b_leaf, "file": cur_rel}]))
            elif b_leaf in imps["symbols"] and b_leaf not in imps["shadowed"]:
                b_rel, b_orig = imps["symbols"][b_leaf]
                queue.append((b_rel, b_orig, depth + 1, [*chain, {"edge": "mro_cross_file", "from": cur_cls, "to": b_orig, "file": b_rel}]))
            elif "." in b_d:
                mod_alias = b_d.split(".", 1)[0]
                if mod_alias in imps["modules"] and mod_alias not in imps["shadowed"]:
                    b_rel = imps["modules"][mod_alias]
                    queue.append((b_rel, b_leaf, depth + 1, [*chain, {"edge": "mro_module_attr", "from": cur_cls, "to": b_leaf, "file": b_rel}]))
    return None, None, []


def _compile_target_descriptors_and_signatures_v22(
    cache: _RepoAstCache,
    clauses: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    sigs: dict[str, dict[str, Any]] = {}
    descriptors_by_sym: dict[str, dict[str, Any]] = {}

    for c in clauses:
        anc = c.get("target_anchor") or {}
        raw_sym = str(anc.get("symbol") or "").strip()
        fpath = str(anc.get("file_path") or "").strip().replace("\\", "/").lstrip("./")
        if not raw_sym:
            continue
        norm_sym = raw_sym.replace("::", ".").strip(".")
        parts = [p for p in norm_sym.split(".") if p]
        if not parts:
            continue

        is_non_py = bool(fpath and Path(fpath).suffix.lower() in _NON_PY_EXTENSIONS)
        is_test_anchor = bool(fpath and fpath.endswith(".py") and is_valid_test_relpath(cache.repo_root, fpath))
        tree = cache.load_tree(fpath) if (fpath and fpath.endswith(".py")) else None
        classes_by_name = cache.get_classes(fpath) if tree is not None else {}

        leaf = parts[-1]
        parent = parts[-2] if len(parts) >= 2 else ""
        parent_is_class = bool(parent and (parent in classes_by_name or parent[:1].isupper()))
        leaf_is_class = bool(
            leaf in classes_by_name
            or (len(parts) == 1 and leaf[:1].isupper())
            or (not parent_is_class and leaf[:1].isupper())
        )

        if len(parts) >= 2 and leaf in {"__init__", "__new__"}:
            kind, class_name, method_name = "dunder_ctor", parent, leaf
        elif len(parts) >= 2 and leaf == "__call__":
            kind, class_name, method_name = "dunder_call", parent, "__call__"
        elif leaf_is_class and leaf not in {"__init__", "__new__", "__call__"}:
            kind, class_name, method_name = "class_ctor", leaf, "__init__"
        elif parent_is_class:
            kind, class_name, method_name = "class_method", parent, leaf
        else:
            kind, class_name, method_name = "function", "", leaf

        # Unqualified single-class method anchor resolution (e.g. `getwithbase` in `scrapy/settings/__init__.py`)
        # and signature fallback when `start_line` pinpoints a class method.
        unqual_fn_target: ast.FunctionDef | ast.AsyncFunctionDef | None = None
        unqual_is_cls_member = False
        if len(parts) == 1 and kind == "function" and tree is not None:
            top_fns = [n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == leaf]
            if not top_fns:
                cls_matches: list[tuple[str, ast.ClassDef, ast.FunctionDef | ast.AsyncFunctionDef]] = []
                for cq, cnode in classes_by_name.items():
                    if "." in cq:
                        continue
                    for item in cnode.body:
                        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == leaf:
                            cls_matches.append((cq, cnode, item))
                anc_start = anc.get("start_line")
                if len(cls_matches) == 1:
                    cq, _, fn_m = cls_matches[0]
                    unqual_fn_target = fn_m
                    pos_names = [a.arg for a in fn_m.args.args]
                    decs_m = decorator_leaf_names(list(fn_m.decorator_list))
                    is_static_m = "staticmethod" in decs_m
                    if (pos_names and pos_names[0] in {"self", "cls"}) or "classmethod" in decs_m:
                        kind, class_name, method_name = "class_method", cq.rsplit(".", 1)[-1], leaf
                        unqual_is_cls_member = not is_static_m
                elif len(cls_matches) > 1 and isinstance(anc_start, int):
                    pinned = [m for m in cls_matches if m[2].lineno <= anc_start <= getattr(m[2], "end_lineno", m[2].lineno)]
                    if len(pinned) == 1:
                        _, _, fn_m = pinned[0]
                        unqual_fn_target = fn_m
                        pos_names = [a.arg for a in fn_m.args.args]
                        decs_m = decorator_leaf_names(list(fn_m.decorator_list))
                        is_static_m = "staticmethod" in decs_m
                        unqual_is_cls_member = bool((pos_names and pos_names[0] in {"self", "cls"}) or "classmethod" in decs_m) and not is_static_m

        desc = descriptors_by_sym.get(raw_sym)
        if desc is None:
            desc = {
                "raw_symbol": raw_sym,
                "norm_symbol": norm_sym,
                "file_path": fpath,
                "is_non_py_anchor": is_non_py,
                "is_test_file_anchor": is_test_anchor,
                "kind": kind,
                "class_name": class_name,
                "method_name": method_name,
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

        if tree is not None and raw_sym not in sigs:
            fn_target: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            def_rel: str | None = fpath
            is_cls_member = False
            if unqual_fn_target is not None:
                fn_target = unqual_fn_target
                is_cls_member = unqual_is_cls_member
            elif class_name and class_name in classes_by_name:
                is_cls_member = True
                lookup_m = "__init__" if kind == "class_ctor" else method_name
                fn_target, def_rel, _ = _find_method_in_crossfile_mro(cache, fpath, class_name, lookup_m)
                if fn_target is None and kind in {"class_ctor", "dunder_ctor"}:
                    fn_target, def_rel, _ = _find_method_in_crossfile_mro(cache, fpath, class_name, "__new__")
            elif kind == "function":
                for top in tree.body:
                    if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == method_name:
                        fn_target = top
                        break
            if fn_target is not None and def_rel is not None:
                is_static = "staticmethod" in decorator_leaf_names(list(fn_target.decorator_list))
                sigs[raw_sym] = _build_fn_sig_record(
                    fn_target,
                    sym=raw_sym,
                    fpath=def_rel,
                    force_strip_first=(is_cls_member and not is_static),
                )

    return list(descriptors_by_sym.values()), sigs


def _file_matches_anchor(resolved_rel: str | None, anchor_file: str) -> bool | None:
    """Return `True` if resolved file matches anchor file, `False` if clearly distinct, `None` if unknown."""
    if not resolved_rel or not anchor_file:
        return None
    r_norm = resolved_rel.replace("\\", "/").lstrip("./")
    a_norm = anchor_file.replace("\\", "/").lstrip("./")
    if r_norm == a_norm:
        return True
    # Allow package `__init__.py` re-export to remain compatible (not proven distinct)
    if r_norm.endswith("/__init__.py") or a_norm.endswith("/__init__.py"):
        if Path(r_norm).parent == Path(a_norm).parent:
            return True
        return None
    return False


def _match_call_to_descriptors_v22(
    call_node: ast.Call,
    descriptors: list[dict[str, Any]],
    *,
    cur_rel: str,
    imps: dict[str, Any],
    instance_class_vars: dict[str, str],
    local_callable_vars: set[str],
    shadowed_local_vars: set[str],
) -> list[tuple[dict[str, Any], str, str | None, bool, str]]:
    """Enhanced matcher with P0.1 import-alias & module-attribute binding.

    Returns `(descriptor, binding_status, ambiguous_reason, drop_explicit_receiver_arg, resolution_source)`.
    """
    matches: list[tuple[dict[str, Any], str, str | None, bool, str]] = []
    fn = call_node.func
    mods_map: dict[str, str] = imps["modules"]
    syms_map: dict[str, tuple[str, str]] = imps["symbols"]
    imp_shadowed: set[str] = imps["shadowed"]

    # Pre-resolve import alias if call is `alias(...)` or `mod_alias.sym(...)`
    fn_d = dotted_expr(fn)
    alias_sym_file: str | None = None
    alias_sym_orig: str | None = None
    alias_mod_file: str | None = None
    alias_attr_name: str | None = None
    alias_is_used = False

    if isinstance(fn, ast.Name):
        if fn.id in syms_map and fn.id not in imp_shadowed and fn.id not in shadowed_local_vars:
            alias_sym_file, alias_sym_orig = syms_map[fn.id]
            alias_is_used = (alias_sym_orig != fn.id)
    elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
        base_n = fn.value.id
        if base_n in mods_map and base_n not in imp_shadowed and base_n not in shadowed_local_vars:
            alias_mod_file = mods_map[base_n]
            alias_attr_name = fn.attr
            alias_is_used = True
        elif base_n in syms_map and base_n not in imp_shadowed and base_n not in shadowed_local_vars:
            s_file, s_orig = syms_map[base_n]
            alias_sym_file = s_file
            alias_sym_orig = f"{s_orig}.{fn.attr}"
            alias_is_used = True

    ctor_cls = _constructed_class_leaf(call_node)
    if ctor_cls is None and alias_sym_orig and "." not in alias_sym_orig and alias_sym_orig[:1].isupper():
        ctor_cls = alias_sym_orig

    for desc in descriptors:
        if desc["is_non_py_anchor"]:
            continue
        kind = desc["kind"]
        cls_name = desc["class_name"]
        m_name = desc["method_name"]
        anc_file = desc["file_path"]

        if kind in {"dunder_ctor", "class_ctor"}:
            if ctor_cls == cls_name:
                if alias_sym_file is not None:
                    f_ok = _file_matches_anchor(alias_sym_file, anc_file)
                    if f_ok is False:
                        continue
                    src = "import_alias" if alias_is_used else "direct"
                elif alias_mod_file is not None and alias_attr_name == cls_name:
                    f_ok = _file_matches_anchor(alias_mod_file, anc_file)
                    if f_ok is False:
                        continue
                    src = "import_alias"
                else:
                    src = "direct"
                if isinstance(fn, ast.Name) and fn.id in shadowed_local_vars:
                    matches.append((desc, "AMBIGUOUS", f"shadowed_or_reassigned_alias:{fn.id}", False, "import_alias"))
                elif isinstance(fn, ast.Name) and fn.id in imp_shadowed:
                    matches.append((desc, "AMBIGUOUS", f"conflicting_import_alias:{fn.id}", False, "import_alias"))
                else:
                    matches.append((desc, "RESOLVED", None, False, src))
                continue
            if isinstance(fn, ast.Attribute) and fn.attr == m_name:
                recv_d = dotted_expr(fn.value)
                recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                recv_cls_match = (recv_leaf == cls_name) or (
                    recv_d in syms_map and recv_d not in imp_shadowed and syms_map[recv_d][1] == cls_name
                )
                if recv_cls_match:
                    src = "import_alias" if recv_leaf != cls_name else "direct"
                    matches.append((desc, "RESOLVED", None, True, src))
                elif recv_d in instance_class_vars and instance_class_vars[recv_d] == cls_name:
                    matches.append((desc, "RESOLVED", None, False, "receiver_tracked"))
            continue

        if kind == "dunder_call":
            if ctor_cls is not None:
                continue
            if isinstance(fn, ast.Call) and _constructed_class_leaf(fn) == cls_name:
                matches.append((desc, "RESOLVED", None, False, "direct"))
                continue
            if isinstance(fn, ast.Name) or (
                isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id == "self"
            ):
                if fn_d in instance_class_vars:
                    if instance_class_vars[fn_d] == cls_name:
                        matches.append((desc, "RESOLVED", None, False, "receiver_tracked"))
                    continue
                if isinstance(fn, ast.Name) and fn.id in local_callable_vars and fn.id not in _BUILTIN_CALLABLE_NAMES:
                    matches.append((desc, "AMBIGUOUS", f"untracked_callable_variable:{fn.id}", False, "direct"))
                    continue
            if isinstance(fn, ast.Attribute) and fn.attr == "__call__":
                if isinstance(fn.value, ast.Call) and _constructed_class_leaf(fn.value) == cls_name:
                    matches.append((desc, "RESOLVED", None, False, "direct"))
                else:
                    recv_d = dotted_expr(fn.value)
                    recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                    if recv_leaf == cls_name:
                        matches.append((desc, "RESOLVED", None, True, "direct"))
                    elif recv_d in instance_class_vars:
                        if instance_class_vars[recv_d] == cls_name:
                            matches.append((desc, "RESOLVED", None, False, "receiver_tracked"))
                    else:
                        matches.append((desc, "AMBIGUOUS", f"unverified_dunder_call_receiver:{recv_d or '<expr>'}", False, "direct"))
            continue

        if kind == "class_method":
            # `from mod import Cls as Alias; Alias.method(...)`
            if isinstance(fn, ast.Attribute) and fn.attr == m_name:
                if isinstance(fn.value, ast.Call):
                    c_leaf = _constructed_class_leaf(fn.value)
                    if c_leaf == cls_name:
                        matches.append((desc, "RESOLVED", None, False, "direct"))
                    elif c_leaf is None:
                        matches.append((desc, "AMBIGUOUS", "chained_call_unverified_receiver", False, "direct"))
                    continue
                recv_d = dotted_expr(fn.value)
                recv_leaf = recv_d.rsplit(".", 1)[-1] if recv_d else ""
                if recv_d in syms_map and recv_d not in imp_shadowed and recv_d not in shadowed_local_vars:
                    s_file, s_orig = syms_map[recv_d]
                    if s_orig == cls_name and _file_matches_anchor(s_file, anc_file) is not False:
                        src = "import_alias" if recv_d != cls_name else "direct"
                        matches.append((desc, "RESOLVED", None, False, src))
                        continue
                if recv_leaf == cls_name:
                    matches.append((desc, "RESOLVED", None, False, "direct"))
                elif recv_d in instance_class_vars:
                    if instance_class_vars[recv_d] == cls_name:
                        matches.append((desc, "RESOLVED", None, False, "receiver_tracked"))
                else:
                    matches.append((desc, "AMBIGUOUS", f"unverified_method_receiver:{recv_d or '<expr>'}", False, "direct"))
            elif isinstance(fn, ast.Name) and fn.id == m_name:
                matches.append((desc, "AMBIGUOUS", f"bare_call_for_class_method:{cls_name}.{m_name}", False, "direct"))
            continue

        # `kind == "function"`
        if isinstance(fn, ast.Name):
            if fn.id == m_name and fn.id not in shadowed_local_vars:
                if fn.id in syms_map and fn.id not in imp_shadowed:
                    f_ok = _file_matches_anchor(syms_map[fn.id][0], anc_file)
                    if f_ok is False:
                        continue
                matches.append((desc, "RESOLVED", None, False, "direct"))
            elif alias_sym_orig == m_name and alias_sym_file is not None:
                f_ok = _file_matches_anchor(alias_sym_file, anc_file)
                if f_ok is False:
                    continue
                matches.append((desc, "RESOLVED", None, False, "import_alias"))
            elif fn.id in imp_shadowed and fn.id == m_name:
                matches.append((desc, "AMBIGUOUS", f"conflicting_import_alias:{fn.id}", False, "import_alias"))
        elif isinstance(fn, ast.Attribute) and fn.attr == m_name:
            if isinstance(fn.value, ast.Call):
                matches.append((desc, "AMBIGUOUS", "chained_call_receiver_for_function_anchor", False, "direct"))
                continue
            recv_d = dotted_expr(fn.value)
            if not recv_d:
                matches.append((desc, "AMBIGUOUS", "complex_receiver_for_function_anchor", False, "direct"))
            elif recv_d in instance_class_vars or recv_d == "self":
                matches.append((desc, "AMBIGUOUS", f"instance_receiver_for_function_anchor:{recv_d}", False, "direct"))
            elif alias_mod_file is not None and alias_attr_name == m_name:
                f_ok = _file_matches_anchor(alias_mod_file, anc_file)
                if f_ok is False:
                    continue
                matches.append((desc, "RESOLVED", None, False, "import_alias"))
            else:
                matches.append((desc, "RESOLVED", None, False, "direct"))

    return matches


def _resolve_pytest_fixture_def(
    cache: _RepoAstCache,
    test_rel: str,
    cls_chain: list[ast.ClassDef],
    fixture_name: str,
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, str | None, str | None]:
    """Resolve `@pytest.fixture def <fixture_name>` via nearest-scope pytest precedence.

    Returns `(fn_node, def_rel, status)` where status is `"UNIQUE"`, `"AMBIGUOUS"`, or `None`.
    """
    # 1. Enclosing test class & MRO
    for c_node in cls_chain:
        found = [
            item for item in c_node.body
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
            and item.name == fixture_name
            and "fixture" in decorator_leaf_names(list(item.decorator_list))
        ]
        if len(found) == 1:
            return found[0], test_rel, "UNIQUE"
        if len(found) > 1:
            return None, None, "AMBIGUOUS"

    # 2. Same test file
    f_defs = cache.get_fixtures_in_file(test_rel).get(fixture_name) or []
    if len(f_defs) == 1:
        return f_defs[0]["node"], test_rel, "UNIQUE"
    if len(f_defs) > 1:
        return None, None, "AMBIGUOUS"

    # 3. Imported fixture symbol from another file
    imps = cache.get_imports(test_rel)
    if fixture_name in imps["symbols"] and fixture_name not in imps["shadowed"]:
        sym_rel, sym_orig = imps["symbols"][fixture_name]
        imp_defs = cache.get_fixtures_in_file(sym_rel).get(sym_orig) or []
        if len(imp_defs) == 1:
            return imp_defs[0]["node"], sym_rel, "UNIQUE"
        if len(imp_defs) > 1:
            return None, None, "AMBIGUOUS"

    # 4. Nearest-to-test-file `conftest.py` walking ancestors up to repo root
    cur_dir = Path(test_rel).parent
    while True:
        conf_rel = str((cur_dir / "conftest.py") if str(cur_dir) != "." else Path("conftest.py")).replace("\\", "/")
        if (cache.repo_root / conf_rel).is_file():
            c_defs = cache.get_fixtures_in_file(conf_rel).get(fixture_name) or []
            if len(c_defs) == 1:
                return c_defs[0]["node"], conf_rel, "UNIQUE"
            if len(c_defs) > 1:
                return None, None, "AMBIGUOUS"
        if str(cur_dir) in {"", "."}:
            break
        cur_dir = cur_dir.parent

    return None, None, None


def _analyze_fixture_return_or_yield(
    cache: _RepoAstCache,
    fix_node: ast.FunctionDef | ast.AsyncFunctionDef,
    fix_rel: str,
    descriptors: list[dict[str, Any]],
    prod_sigs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Extract unambiguous `return`/`yield` class construction or target callsite from a pytest fixture."""
    imps = cache.get_imports(fix_rel)
    local_cls_vars: dict[str, str] = {}
    local_target_calls: dict[str, tuple[ast.Call, dict[str, Any], str, bool]] = {}
    local_env = dict(cache.get_single_assigned_constants(fix_rel))
    ret_exprs: list[tuple[str, ast.AST]] = []

    for st in fix_node.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            vn = st.targets[0].id
            if isinstance(st.value, ast.Call):
                c_cls = _constructed_class_leaf(st.value)
                if c_cls is None and isinstance(st.value.func, ast.Name) and st.value.func.id in imps["symbols"]:
                    _, orig_s = imps["symbols"][st.value.func.id]
                    if orig_s[:1].isupper():
                        c_cls = orig_s
                if c_cls is not None:
                    local_cls_vars[vn] = c_cls
                ms = _match_call_to_descriptors_v22(
                    st.value,
                    descriptors,
                    cur_rel=fix_rel,
                    imps=imps,
                    instance_class_vars=local_cls_vars,
                    local_callable_vars=set(),
                    shadowed_local_vars=set(),
                )
                res_ms = [m for m in ms if m[1] == "RESOLVED"]
                if len(res_ms) == 1:
                    d_m, _, _, drop_r, src = res_ms[0]
                    local_target_calls[vn] = (st.value, d_m, src, drop_r)
        elif isinstance(st, ast.Return) and st.value is not None:
            ret_exprs.append(("return", st.value))
        elif isinstance(st, ast.Expr) and isinstance(st.value, ast.Yield) and st.value.value is not None:
            ret_exprs.append(("yield", st.value.value))

    if len(ret_exprs) != 1:
        return {"kind": "ambiguous_multi_return" if len(ret_exprs) > 1 else "none"}

    kind_ry, expr = ret_exprs[0]
    if isinstance(expr, ast.Name):
        if expr.id in local_target_calls:
            c_n, desc, src, drop_r = local_target_calls[expr.id]
            b_args, star = _bind_call_arguments(c_n, prod_sigs.get(desc["raw_symbol"]), local_env, drop_explicit_receiver_arg=drop_r)
            return {
                "kind": "target_result",
                "ret_kind": kind_ry,
                "fixture_file": fix_rel,
                "fixture_line": fix_node.lineno,
                "target_line": c_n.lineno,
                "descriptor": desc,
                "bound_args": b_args,
                "has_star_unpack": star,
                "class_name": local_cls_vars.get(expr.id),
            }
        if expr.id in local_cls_vars:
            return {
                "kind": "class_instance",
                "ret_kind": kind_ry,
                "fixture_file": fix_rel,
                "fixture_line": fix_node.lineno,
                "class_name": local_cls_vars[expr.id],
            }
    elif isinstance(expr, ast.Call):
        c_cls = _constructed_class_leaf(expr)
        ms = _match_call_to_descriptors_v22(
            expr,
            descriptors,
            cur_rel=fix_rel,
            imps=imps,
            instance_class_vars=local_cls_vars,
            local_callable_vars=set(),
            shadowed_local_vars=set(),
        )
        res_ms = [m for m in ms if m[1] == "RESOLVED"]
        if len(res_ms) == 1:
            d_m, _, _, drop_r, src = res_ms[0]
            b_args, star = _bind_call_arguments(expr, prod_sigs.get(d_m["raw_symbol"]), local_env, drop_explicit_receiver_arg=drop_r)
            return {
                "kind": "target_result",
                "ret_kind": kind_ry,
                "fixture_file": fix_rel,
                "fixture_line": fix_node.lineno,
                "target_line": expr.lineno,
                "descriptor": d_m,
                "bound_args": b_args,
                "has_star_unpack": star,
                "class_name": c_cls,
            }
        if c_cls is not None:
            return {
                "kind": "class_instance",
                "ret_kind": kind_ry,
                "fixture_file": fix_rel,
                "fixture_line": fix_node.lineno,
                "class_name": c_cls,
            }

    return {"kind": "none"}


def _analyze_crossfile_helper_return(
    cache: _RepoAstCache,
    helper_node: ast.FunctionDef | ast.AsyncFunctionDef,
    helper_rel: str,
    caller_call: ast.Call,
    caller_env: dict[str, Any],
    caller_inst_vars: dict[str, str],
    descriptors: list[dict[str, Any]],
    prod_sigs: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Resolve unambiguous single target call returned by a 1-hop helper function (P0.2)."""
    h_params = [a.arg for a in helper_node.args.args if a.arg not in {"self", "cls"}]
    h_env = dict(cache.get_single_assigned_constants(helper_rel))
    h_inst_vars: dict[str, str] = {}
    arg_mapping: dict[str, Any] = {}

    for p_n, c_arg in zip(h_params, caller_call.args):
        if isinstance(c_arg, ast.Name) and c_arg.id in caller_inst_vars:
            h_inst_vars[p_n] = caller_inst_vars[c_arg.id]
            arg_mapping[p_n] = f"instance:{caller_inst_vars[c_arg.id]}"
        else:
            lit = _eval_literal_with_env(c_arg, caller_env)
            if lit is not _SENTINEL_UNPARSED:
                h_env[p_n] = lit
                arg_mapping[p_n] = lit
    for kw in caller_call.keywords:
        if kw.arg:
            if isinstance(kw.value, ast.Name) and kw.value.id in caller_inst_vars:
                h_inst_vars[kw.arg] = caller_inst_vars[kw.value.id]
                arg_mapping[kw.arg] = f"instance:{caller_inst_vars[kw.value.id]}"
            else:
                lit = _eval_literal_with_env(kw.value, caller_env)
                if lit is not _SENTINEL_UNPARSED:
                    h_env[kw.arg] = lit
                    arg_mapping[kw.arg] = lit

    h_imps = cache.get_imports(helper_rel)
    ret_stmts = [n for n in ast.walk(helper_node) if isinstance(n, ast.Return) and n.value is not None]
    if len(ret_stmts) != 1:
        # Multi-return helper -> conservative UNKNOWN_TARGET (no speculative branch choice)
        return None

    local_target_vars: dict[str, tuple[ast.Call, dict[str, Any], bool]] = {}
    local_cls_vars: dict[str, str] = dict(h_inst_vars)
    shadowed: set[str] = set()

    for st in helper_node.body:
        if isinstance(st, ast.Assign) and len(st.targets) == 1 and isinstance(st.targets[0], ast.Name):
            vn = st.targets[0].id
            if isinstance(st.value, ast.Call):
                c_cls = _constructed_class_leaf(st.value)
                if c_cls is not None:
                    local_cls_vars[vn] = c_cls
                ms = _match_call_to_descriptors_v22(
                    st.value,
                    descriptors,
                    cur_rel=helper_rel,
                    imps=h_imps,
                    instance_class_vars=local_cls_vars,
                    local_callable_vars=set(h_params),
                    shadowed_local_vars=shadowed,
                )
                res_ms = [m for m in ms if m[1] == "RESOLVED"]
                if len(res_ms) == 1:
                    local_target_vars[vn] = (st.value, res_ms[0][0], res_ms[0][3])
                else:
                    shadowed.add(vn)
            else:
                lv = _eval_literal_with_env(st.value, h_env)
                if lv is not _SENTINEL_UNPARSED:
                    h_env[vn] = lv
                shadowed.add(vn)

    ret_val = ret_stmts[0].value
    matched_call: ast.Call | None = None
    matched_desc: dict[str, Any] | None = None
    drop_recv = False

    if isinstance(ret_val, ast.Name) and ret_val.id in local_target_vars:
        matched_call, matched_desc, drop_recv = local_target_vars[ret_val.id]
    elif isinstance(ret_val, ast.Call):
        ms = _match_call_to_descriptors_v22(
            ret_val,
            descriptors,
            cur_rel=helper_rel,
            imps=h_imps,
            instance_class_vars=local_cls_vars,
            local_callable_vars=set(h_params),
            shadowed_local_vars=shadowed,
        )
        res_ms = [m for m in ms if m[1] == "RESOLVED"]
        if len(res_ms) == 1:
            matched_call, matched_desc, drop_recv = ret_val, res_ms[0][0], res_ms[0][3]

    if matched_call is None or matched_desc is None:
        return None

    b_args, star = _bind_call_arguments(
        matched_call,
        prod_sigs.get(matched_desc["raw_symbol"]),
        h_env,
        drop_explicit_receiver_arg=drop_recv,
    )
    return {
        "descriptor": matched_desc,
        "helper_file": helper_rel,
        "helper_name": helper_node.name,
        "helper_def_line": helper_node.lineno,
        "helper_target_line": matched_call.lineno,
        "arg_mapping": arg_mapping,
        "bound_args": b_args,
        "has_star_unpack": star,
    }


def _find_origin_with_attr_v22(
    node: ast.AST,
    origin_vars: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any] | None, str, Any]:
    """Resolve `(origin_info, projection_kind, projection_arg)` including `result.attr` (P1.3)."""
    if isinstance(node, ast.Name) and node.id in origin_vars:
        oinfo = origin_vars[node.id]
        return oinfo, str(oinfo.get("projection") or "direct"), None

    # Direct attribute read `result.status` or `target(...).status`
    if isinstance(node, ast.Attribute):
        sub_o, sub_p, _ = _find_origin_with_attr_v22(node.value, origin_vars)
        if sub_o is not None:
            proj = f"attr:{node.attr}" if sub_p == "direct" else "derived_expr"
            return sub_o, proj, node.attr

    if isinstance(node, ast.Call):
        inline_k = f"__inline_call_{id(node)}"
        if inline_k in origin_vars:
            oinfo = origin_vars[inline_k]
            return oinfo, str(oinfo.get("projection") or "direct"), None

        fn_d = dotted_expr(node.func)
        leaf = fn_d.rsplit(".", 1)[-1] if fn_d else ""
        if leaf == "len" and len(node.args) == 1:
            sub_o, sub_p, _ = _find_origin_with_attr_v22(node.args[0], origin_vars)
            if sub_o is not None:
                return sub_o, ("len" if sub_p == "direct" else "derived_expr"), None
        if leaf == "str" and len(node.args) == 1:
            sub_o, sub_p, _ = _find_origin_with_attr_v22(node.args[0], origin_vars)
            if sub_o is not None:
                return sub_o, ("str" if sub_p == "direct" else "derived_expr"), None
        if leaf == "count" and isinstance(node.func, ast.Attribute) and len(node.args) == 1:
            sub_o, sub_p, _ = _find_origin_with_attr_v22(node.func.value, origin_vars)
            sub_lit = _base_eval_literal(node.args[0])
            if sub_o is not None and isinstance(sub_lit, str):
                return sub_o, ("str_count" if sub_p == "direct" else "derived_expr"), sub_lit

    # Constant subscript `res[0]`
    if isinstance(node, ast.Subscript):
        sub_o, _, _ = _find_origin_with_attr_v22(node.value, origin_vars)
        if sub_o is not None:
            return sub_o, "derived_expr", None

    # Fallback nested derived scan
    for sub in ast.walk(node):
        if sub is node:
            continue
        if isinstance(sub, ast.Call) and f"__inline_call_{id(sub)}" in origin_vars:
            return origin_vars[f"__inline_call_{id(sub)}"], "derived_expr", None
        if isinstance(sub, ast.Name) and sub.id in origin_vars:
            return origin_vars[sub.id], "derived_expr", None

    return None, "unlinked", None


def _parse_assertion_predicate_v22(
    stmt: ast.AST,
    origin_vars: dict[str, dict[str, Any]],
    env_bindings: dict[str, Any],
) -> list[dict[str, Any]]:
    """Extract assertion predicates preserving `attr:<name>` & derived origins without conflation."""
    out: list[dict[str, Any]] = []

    def _val_of(node: ast.AST) -> tuple[bool, Any]:
        v = _eval_literal_with_env(node, env_bindings)
        return (v is not _SENTINEL_UNPARSED), (None if v is _SENTINEL_UNPARSED else v)

    def _make_attr_or_scalar_pred(proj: str, op_s: str, c_val: Any, parg: Any) -> dict[str, Any]:
        if proj == "len" and isinstance(c_val, int) and not isinstance(c_val, bool):
            return {"kind": "len_cmp", "op": op_s, "value": c_val}
        if proj == "str_count" and isinstance(c_val, int) and not isinstance(c_val, bool):
            return {"kind": "count_cmp", "op": op_s, "value": c_val, "substring": parg}
        if proj.startswith("attr:"):
            attr_name = proj.split(":", 1)[1]
            # Preserve exact attribute name so verifier ONLY checks it if clause explicitly models that attr!
            return {
                "kind": "unmodeled_derived_attr",
                "attr_name": attr_name,
                "op": op_s,
                "value": c_val if isinstance(c_val, (str, int, bool)) or c_val is None else None,
            }
        if isinstance(c_val, str) and op_s in {"==", "!="}:
            return {"kind": "str_eq" if op_s == "==" else "str_ne", "value": c_val}
        if isinstance(c_val, bool) and op_s == "==":
            return {"kind": "bool_eq", "value": c_val}
        if c_val is None and op_s in {"==", "!="}:
            return {"kind": "none_check", "is_none": op_s == "=="}
        if isinstance(c_val, int) and not isinstance(c_val, bool):
            return {"kind": "int_cmp", "op": op_s, "value": c_val}
        if isinstance(c_val, float):
            return {"kind": "unmodeled_float_comparison"}
        return {"kind": "unmodeled"}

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
                orig, proj, _ = _find_origin_with_attr_v22(inner.func.value, origin_vars)
                ok_v, val = _val_of(inner.args[0])
                v_orig = _attach_projection_to_origin(orig, proj)
                if ok_v and isinstance(val, str) and proj == "direct":
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": f"str_{'not_' if negated else ''}{f_leaf}", "value": val},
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
            orig_l, proj_l, parg_l = _find_origin_with_attr_v22(lhs, origin_vars)
            orig_r, proj_r, parg_r = _find_origin_with_attr_v22(rhs, origin_vars)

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
                    pred = _make_attr_or_scalar_pred(proj, op_s, c_val, parg)
                    out.append({"lineno": stmt.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out
                if v_orig is not None:
                    out.append({
                        "lineno": stmt.lineno,
                        "predicate": {"kind": "unmodeled_derived_origin", "projection": proj},
                        "verified_origin": v_orig,
                    })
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

        any_orig, any_proj, _ = _find_origin_with_attr_v22(t, origin_vars)
        out.append({
            "lineno": stmt.lineno,
            "predicate": {"kind": "unmodeled"},
            "verified_origin": _attach_projection_to_origin(any_orig, any_proj),
        })
        return out

    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        c = stmt.value
        leaf = dotted_expr(c.func).rsplit(".", 1)[-1]
        if leaf in _APPROX_OR_STRUCTURAL_ASSERT_WRAPPERS:
            cand_exprs = list(c.args[:2])
            for kw in c.keywords:
                if kw.arg in {"actual", "desired", "left", "right", "x", "y", "a", "b", "qs", "values", "first", "second"}:
                    cand_exprs.append(kw.value)
            bound_orig = None
            bound_proj = "unlinked"
            for ce in cand_exprs:
                o_c, p_c, _ = _find_origin_with_attr_v22(ce, origin_vars)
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

        if leaf in _EXACT_OR_STRUCTURAL_ASSERT_WRAPPERS:
            cand_args = list(c.args[:2])
            for kw in c.keywords:
                if kw.arg in {"actual", "desired", "left", "right", "seq1", "seq2", "first", "second"} and len(cand_args) < 2:
                    cand_args.append(kw.value)
            o0, p0, _ = _find_origin_with_attr_v22(cand_args[0], origin_vars) if len(cand_args) >= 1 else (None, "unlinked", None)
            o1, p1, _ = _find_origin_with_attr_v22(cand_args[1], origin_vars) if len(cand_args) >= 2 else (None, "unlinked", None)
            orig, proj, other = (o0, p0, cand_args[1] if len(cand_args) >= 2 else None) if o0 is not None else (o1, p1, cand_args[0] if len(cand_args) >= 1 else None)
            v_orig = _attach_projection_to_origin(orig, proj)
            if (
                leaf == "assert_equal"
                and len(c.args) == 2
                and len(c.keywords) == 0
                and proj == "direct"
                and other is not None
            ):
                ok_v, val = _val_of(other)
                if ok_v and (isinstance(val, (str, bool)) or (isinstance(val, int) and not isinstance(val, bool))):
                    pred = (
                        {"kind": "str_eq", "value": val}
                        if isinstance(val, str)
                        else ({"kind": "bool_eq", "value": val} if isinstance(val, bool) else {"kind": "int_cmp", "op": "==", "value": val})
                    )
                    out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": v_orig})
                    return out
            out.append({
                "lineno": c.lineno,
                "predicate": {"kind": "unmodeled_wrapper_semantics", "wrapper": leaf, "projection": proj, "reason": "container_semantics_unmodeled"},
                "verified_origin": v_orig,
            })
            return out

        if leaf in {"assertEqual", "assertNotEqual"} and len(c.args) >= 2:
            o0, p0, pa0 = _find_origin_with_attr_v22(c.args[0], origin_vars)
            o1, p1, pa1 = _find_origin_with_attr_v22(c.args[1], origin_vars)
            orig, proj, parg, other = (o0, p0, pa0, c.args[1]) if o0 is not None else (o1, p1, pa1, c.args[0])
            v_orig = _attach_projection_to_origin(orig, proj)
            if proj in {"tuple_element", "derived_expr"} and v_orig is not None:
                out.append({"lineno": c.lineno, "predicate": {"kind": "unmodeled_derived_origin", "projection": proj}, "verified_origin": v_orig})
                return out
            ok_v, val = _val_of(other)
            if ok_v:
                op_s = "==" if leaf == "assertEqual" else "!="
                out.append({"lineno": c.lineno, "predicate": _make_attr_or_scalar_pred(proj, op_s, val, parg), "verified_origin": v_orig})
            elif v_orig is not None:
                out.append({"lineno": c.lineno, "predicate": {"kind": "unmodeled"}, "verified_origin": v_orig})
        elif leaf in {"assertIn", "assertNotIn"} and len(c.args) >= 2:
            ok_sub, sub_v = _val_of(c.args[0])
            orig, proj, _ = _find_origin_with_attr_v22(c.args[1], origin_vars)
            v_orig = _attach_projection_to_origin(orig, proj)
            if ok_sub and isinstance(sub_v, str) and proj in {"direct", "str"}:
                out.append({"lineno": c.lineno, "predicate": {"kind": "str_contains" if leaf == "assertIn" else "str_not_contains", "value": sub_v}, "verified_origin": v_orig})
            elif v_orig is not None:
                out.append({"lineno": c.lineno, "predicate": {"kind": "unmodeled"}, "verified_origin": v_orig})
        elif leaf in {"assertIsNone", "assertIsNotNone", "assertTrue", "assertFalse"} and len(c.args) >= 1:
            orig, proj, _ = _find_origin_with_attr_v22(c.args[0], origin_vars)
            v_orig = _attach_projection_to_origin(orig, proj)
            if proj == "direct":
                pred = (
                    {"kind": "none_check", "is_none": leaf == "assertIsNone"}
                    if leaf in {"assertIsNone", "assertIsNotNone"}
                    else {"kind": "bool_eq", "value": leaf == "assertTrue"}
                )
            else:
                pred = {"kind": "unmodeled_derived_origin", "projection": proj}
            out.append({"lineno": c.lineno, "predicate": pred, "verified_origin": v_orig})
    return out


def _collect_cls_chain_and_setup(
    cache: _RepoAstCache,
    test_rel: str,
    qual_symbol: str,
) -> tuple[list[tuple[str, ast.ClassDef]], ast.FunctionDef | ast.AsyncFunctionDef | None, dict[str, tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]], dict[str, str], dict[str, Any]]:
    """Collect enclosing class MRO chain (cross-file), helpers, `setUp` `self.<attr>` types, and class constants."""
    helpers: dict[str, tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = {}
    tree = cache.load_tree(test_rel)
    if tree is None:
        return [], None, helpers, {}, {}
    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and not top.name.startswith("test"):
            helpers[top.name] = (test_rel, top)

    parts = qual_symbol.split(".")
    if len(parts) == 1:
        for top in tree.body:
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == parts[0]:
                return [], top, helpers, {}, {}
        return [], None, helpers, {}, {}

    cls_name = ".".join(parts[:-1])
    leaf_fn = parts[-1]
    all_classes_here = cache.get_classes(test_rel)
    if cls_name not in all_classes_here and parts[-2] in all_classes_here:
        cls_name = parts[-2]
    fn_node, _, _ = _find_method_in_crossfile_mro(cache, test_rel, cls_name, leaf_fn)

    # Walk MRO chain to gather helpers, setUp self.<attr> = ClassName(...), and class constants
    chain: list[tuple[str, ast.ClassDef]] = []
    queue: list[tuple[str, str, int]] = [(test_rel, cls_name, 0)]
    visited: set[tuple[str, str]] = set()
    while queue:
        cur_rel, cur_c, d = queue.pop(0)
        if (cur_rel, cur_c) in visited or d > _MAX_MRO_DEPTH:
            continue
        visited.add((cur_rel, cur_c))
        c_node = cache.get_classes(cur_rel).get(cur_c)
        if c_node is None:
            continue
        chain.append((cur_rel, c_node))
        if d >= _MAX_MRO_DEPTH:
            continue
        imps = cache.get_imports(cur_rel)
        for base in c_node.bases:
            b_d = dotted_expr(base)
            b_leaf = b_d.rsplit(".", 1)[-1] if b_d else ""
            if not b_leaf or b_leaf in {"object", "TestCase", "SimpleTestCase", "TransactionTestCase"}:
                continue
            if b_leaf in cache.get_classes(cur_rel):
                queue.append((cur_rel, b_leaf, d + 1))
            elif b_leaf in imps["symbols"] and b_leaf not in imps["shadowed"]:
                b_rel, b_orig = imps["symbols"][b_leaf]
                queue.append((b_rel, b_orig, d + 1))

    setup_inst_vars: dict[str, str] = {}
    cls_consts: dict[str, Any] = {}
    for c_rel, c_node in reversed(chain):
        imps_c = cache.get_imports(c_rel)
        for item in c_node.body:
            if isinstance(item, ast.Assign) and len(item.targets) == 1 and isinstance(item.targets[0], ast.Name):
                lv = _base_eval_literal(item.value)
                if lv is not _SENTINEL_UNPARSED:
                    cls_consts[item.targets[0].id] = lv
            elif isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not item.name.startswith("test"):
                    helpers[item.name] = (c_rel, item)
                    helpers[f"self.{item.name}"] = (c_rel, item)
                if item.name in {"setUp", "setUpClass", "setUpTestData"}:
                    for st in ast.walk(item):
                        if (
                            isinstance(st, ast.Assign)
                            and len(st.targets) == 1
                            and isinstance(st.targets[0], ast.Attribute)
                            and isinstance(st.targets[0].value, ast.Name)
                            and st.targets[0].value.id in {"self", "cls"}
                            and isinstance(st.value, ast.Call)
                        ):
                            c_cls = _constructed_class_leaf(st.value)
                            if c_cls is None and isinstance(st.value.func, ast.Name) and st.value.func.id in imps_c["symbols"]:
                                _, o_s = imps_c["symbols"][st.value.func.id]
                                if o_s[:1].isupper():
                                    c_cls = o_s
                            if c_cls is not None:
                                setup_inst_vars[f"self.{st.targets[0].attr}"] = c_cls
    return chain, fn_node, helpers, setup_inst_vars, cls_consts


def model_tests_for_contract_v22(
    *,
    repo_root: Path,
    raw_test_ids: list[str],
    contract_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build enhanced v2.2 restricted test semantic models with full multi-edge provenance."""
    repo_root = repo_root.resolve()
    cache = _RepoAstCache(repo_root)
    clauses = list((contract_doc or {}).get("normalized_clauses") or (contract_doc or {}).get("clauses") or [])
    descriptors, prod_sigs = _compile_target_descriptors_and_signatures_v22(cache, clauses)
    owner_name_tokens: set[str] = {tok for d in descriptors for tok in d["owner_name_tokens"]}

    repo_gates = _scan_repo_warning_gates(repo_root)
    id_res = resolve_test_identities(repo_root, raw_test_ids)
    canonical_ids = list(id_res["canonical_ids"])

    test_models: list[dict[str, Any]] = []
    origin_bound_methods = 0
    origin_semantics_modeled_methods = 0
    resolution_source_totals: dict[str, int] = {}

    for cid in canonical_ids:
        rel_file, qual_sym = cid.split("::", 1)
        tree = cache.load_tree(rel_file)
        if tree is None:
            continue
        imps = cache.get_imports(rel_file)
        file_consts = cache.get_single_assigned_constants(rel_file)
        cls_chain, fn_node, helpers, setup_inst_vars, cls_consts = _collect_cls_chain_and_setup(cache, rel_file, qual_sym)
        if fn_node is None:
            continue

        const_env = {**file_consts, **cls_consts}
        all_decs: list[ast.expr] = []
        for _, c_n in cls_chain:
            all_decs.extend(c_n.decorator_list)
        all_decs.extend(fn_node.decorator_list)
        dec_names = decorator_leaf_names(all_decs)
        param_rows, param_dynamic, param_lines, used_const_prop = _parse_parametrize_rows_v22(all_decs, const_env)

        has_explicit_list = any(
            isinstance(n, ast.For) and _eval_literal_with_env(n.iter, const_env) is not _SENTINEL_UNPARSED
            for n in ast.walk(fn_node)
        )

        fn_params = [a.arg for a in fn_node.args.args if a.arg not in {"self", "cls"}]
        param_bound_names = set(param_rows[0].keys()) if param_rows else set()
        unbound_fixture_params = [p for p in fn_params if p not in param_bound_names]

        # P0.3: Pre-resolve pytest fixtures for unbound parameters
        fixture_cls_vars: dict[str, str] = {}
        fixture_target_origins: dict[str, dict[str, Any]] = {}
        fixture_callsites_seed: list[dict[str, Any]] = []
        same_file_classes = [c_n for c_rel, c_n in cls_chain if c_rel == rel_file]

        for fp_name in unbound_fixture_params:
            if fp_name in {"monkeypatch", "mocker"}:
                continue
            fix_node, fix_rel, fix_status = _resolve_pytest_fixture_def(cache, rel_file, same_file_classes, fp_name)
            if fix_status == "UNIQUE" and fix_node is not None and fix_rel is not None:
                f_info = _analyze_fixture_return_or_yield(cache, fix_node, fix_rel, descriptors, prod_sigs)
                if f_info.get("kind") == "class_instance" and f_info.get("class_name"):
                    fixture_cls_vars[fp_name] = str(f_info["class_name"])
                elif f_info.get("kind") == "target_result":
                    desc = f_info["descriptor"]
                    if f_info.get("class_name"):
                        fixture_cls_vars[fp_name] = str(f_info["class_name"])
                    is_ctor_target = desc["kind"] in {"dunder_ctor", "class_ctor"}
                    has_dynamic_expr_arg = any(
                        isinstance(b, dict) and b.get("mode") == "explicit_expr"
                        for b in (f_info.get("bound_args") or {}).values()
                    )
                    if is_ctor_target and (fix_rel != rel_file or has_dynamic_expr_arg):
                        # Keep receiver class tracking ONLY for shared conftest/dynamic constructor fixtures
                        continue
                    cs_rec = {
                        "target_symbol": desc["raw_symbol"],
                        "matched_clause_symbols": [desc["raw_symbol"]],
                        "matched_clause_ids": list(desc["clause_ids"]),
                        "anchor_kind": desc["kind"],
                        "binding_status": "RESOLVED",
                        "ambiguous_reason": None,
                        "resolution_source": "pytest_fixture",
                        "callsite_line": fn_node.lineno,
                        "via_fixture": fp_name,
                        "bound_args": f_info["bound_args"],
                        "has_star_unpack": f_info["has_star_unpack"],
                        "row_index": None,
                        "provenance_chain": [
                            {"edge": "test_param_to_fixture", "test_file": rel_file, "param": fp_name, "fixture_file": fix_rel, "fixture_line": f_info["fixture_line"], "ret_kind": f_info["ret_kind"]},
                            {"edge": "fixture_to_target", "file": fix_rel, "call_line": f_info["target_line"], "target": desc["raw_symbol"]},
                        ],
                    }
                    fixture_callsites_seed.append(cs_rec)
                    fixture_target_origins[fp_name] = {**cs_rec, "projection": "direct"}

        rows_to_run = list(enumerate(param_rows)) if param_rows else [(None, {})]
        exec_instances: list[dict[str, Any]] = []

        for r_idx, row_env in rows_to_run:
            cur_env: dict[str, Any] = {**const_env, **row_env}
            origin_vars: dict[str, dict[str, Any]] = dict(fixture_target_origins)
            instance_class_vars: dict[str, str] = {**setup_inst_vars, **fixture_cls_vars}
            local_callable_vars: set[str] = set(unbound_fixture_params) - set(fixture_cls_vars.keys())
            shadowed_local_vars: set[str] = set()
            target_callsites: list[dict[str, Any]] = [
                {**fc, "row_index": r_idx} for fc in fixture_callsites_seed
            ]
            assertions: list[dict[str, Any]] = []
            helper_pair_refs: list[dict[str, Any]] = []
            u_flags_inst: set[str] = set()
            if isinstance(fn_node, ast.AsyncFunctionDef):
                u_flags_inst.add("p2_async_function")

            # Count local reassignments so P1.2 only propagates single-assignment local constants
            local_assign_counts: dict[str, int] = {}
            for st_c in ast.walk(fn_node):
                if isinstance(st_c, ast.Assign) and len(st_c.targets) == 1 and isinstance(st_c.targets[0], ast.Name):
                    local_assign_counts[st_c.targets[0].id] = local_assign_counts.get(st_c.targets[0].id, 0) + 1

            def _record_call(
                call_n: ast.Call,
                *,
                callsite_line: int,
                via_helper: str | None = None,
                helper_def_line: int | None = None,
            ) -> list[dict[str, Any]]:
                ms = _match_call_to_descriptors_v22(
                    call_n,
                    descriptors,
                    cur_rel=rel_file,
                    imps=imps,
                    instance_class_vars=instance_class_vars,
                    local_callable_vars=local_callable_vars,
                    shadowed_local_vars=shadowed_local_vars,
                )
                created: list[dict[str, Any]] = []
                for desc, b_st, amb_r, drop_r, src in ms:
                    if src == "direct" and (
                        any(k in instance_class_vars for k in setup_inst_vars)
                        or any(k in instance_class_vars for k in fixture_cls_vars)
                    ):
                        pass
                    if src == "receiver_tracked":
                        fn_v = dotted_expr(call_n.func.value) if isinstance(call_n.func, ast.Attribute) else dotted_expr(call_n.func)
                        if fn_v in fixture_cls_vars:
                            src = "pytest_fixture"
                        elif fn_v in setup_inst_vars:
                            src = "inherited_mro_or_setup"
                    b_args, star = _bind_call_arguments(
                        call_n,
                        prod_sigs.get(desc["raw_symbol"]),
                        cur_env,
                        drop_explicit_receiver_arg=drop_r,
                    )
                    if star:
                        u_flags_inst.add("dynamic_arg_unpack")
                    rec = {
                        "target_symbol": desc["raw_symbol"],
                        "matched_clause_symbols": [desc["raw_symbol"]],
                        "matched_clause_ids": list(desc["clause_ids"]),
                        "anchor_kind": desc["kind"],
                        "binding_status": b_st,
                        "ambiguous_reason": amb_r,
                        "resolution_source": src,
                        "callsite_line": callsite_line,
                        "via_helper": via_helper,
                        "bound_args": b_args,
                        "has_star_unpack": star,
                        "row_index": r_idx,
                        "provenance_chain": [
                            {"edge": "test_to_target", "file": rel_file, "call_line": callsite_line, "source": src}
                        ],
                    }
                    if helper_def_line is not None:
                        rec["helper_def_line"] = helper_def_line
                    target_callsites.append(rec)
                    created.append(rec)
                    if b_st == "RESOLVED":
                        resolution_source_totals[src] = resolution_source_totals.get(src, 0) + 1
                return created

            def _merge_recs(recs: list[dict[str, Any]]) -> dict[str, Any] | None:
                res = [r for r in recs if r["binding_status"] == "RESOLVED"]
                if not res:
                    return None
                p = dict(res[0])
                p["matched_clause_symbols"] = sorted({s for r in res for s in r["matched_clause_symbols"]})
                p["matched_clause_ids"] = sorted({c for r in res for c in r["matched_clause_ids"]})
                p["projection"] = "direct"
                return p

            def _register_inline(root_stmt: ast.AST) -> None:
                def _post(node: ast.AST) -> None:
                    for ch in ast.iter_child_nodes(node):
                        _post(ch)
                    if isinstance(node, ast.Call):
                        cname = dotted_expr(node.func)
                        leaf_c = cname.rsplit(".", 1)[-1] if cname else ""
                        if leaf_c in {"patch", "MagicMock", "Mock", "AsyncMock"} or "monkeypatch" in cname:
                            u_flags_inst.add("p2_mock_interception")
                        if any((k.arg in {"callback", "errback", "cb", "handler"}) for k in node.keywords if k.arg):
                            u_flags_inst.add("p2_callback_indirection")
                        recs = _record_call(node, callsite_line=getattr(node, "lineno", getattr(root_stmt, "lineno", 0)))
                        mo = _merge_recs(recs)
                        if mo is not None:
                            origin_vars[f"__inline_call_{id(node)}"] = mo

                _post(root_stmt)

            def _walk(stmts: list[ast.stmt]) -> None:
                for st in stmts:
                    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                        shadowed_local_vars.add(st.name)
                        local_callable_vars.add(st.name)
                        cur_env.pop(st.name, None)
                        origin_vars.pop(st.name, None)
                        continue
                    if isinstance(st, ast.With):
                        ctx_pred: dict[str, Any] | None = None
                        for item in st.items:
                            if isinstance(item.context_expr, ast.Call):
                                ce = item.context_expr
                                cl = dotted_expr(ce.func).rsplit(".", 1)[-1]
                                if cl in {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage"} and ce.args:
                                    en = dotted_expr(ce.args[0]).rsplit(".", 1)[-1] or "Exception"
                                    mp = None
                                    for kw in ce.keywords:
                                        if kw.arg == "match":
                                            lv = _eval_literal_with_env(kw.value, row_env)
                                            if isinstance(lv, str) and not _REGEX_META_RE.search(lv):
                                                mp = {"kind": "str_contains", "value": lv}
                                    if len(ce.args) >= 2:
                                        lv = _eval_literal_with_env(ce.args[1], row_env)
                                        if isinstance(lv, str) and not _REGEX_META_RE.search(lv):
                                            mp = {"kind": "str_contains", "value": lv}
                                    ctx_pred = {"lineno": st.lineno, "kind": "raises", "exc_type": en, "msg_pred": mp}
                                elif cl in {"warns", "assertWarns", "assertWarnsRegex", "assertWarnsMessage", "deprecated_call"}:
                                    wn = dotted_expr(ce.args[0]).rsplit(".", 1)[-1] if ce.args else "Warning"
                                    mp = None
                                    for kw in ce.keywords:
                                        if kw.arg == "match":
                                            lv = _eval_literal_with_env(kw.value, row_env)
                                            if isinstance(lv, str) and not _REGEX_META_RE.search(lv):
                                                mp = {"kind": "str_contains", "value": lv}
                                    if cl == "assertWarnsMessage" and len(ce.args) >= 2:
                                        lv = _eval_literal_with_env(ce.args[1], row_env)
                                        if isinstance(lv, str) and not _REGEX_META_RE.search(lv):
                                            mp = {"kind": "str_contains", "value": lv}
                                    ctx_pred = {"lineno": st.lineno, "kind": "warns", "warn_type": wn, "msg_pred": mp}
                        pre_c = len(target_callsites)
                        _walk(st.body)
                        if ctx_pred is not None:
                            mo = _merge_recs([cs for cs in target_callsites[pre_c:] if cs["binding_status"] == "RESOLVED"])
                            p_obj: dict[str, Any] = (
                                {"kind": "raises", "exc_type": ctx_pred["exc_type"], "msg_pred": ctx_pred["msg_pred"]}
                                if ctx_pred["kind"] == "raises"
                                else {"kind": "warns", "warn_type": ctx_pred["warn_type"], "msg_pred": ctx_pred["msg_pred"]}
                            )
                            assertions.append({"lineno": ctx_pred["lineno"], "predicate": p_obj, "verified_origin": mo})
                        continue

                    _register_inline(st)

                    if isinstance(st, ast.Assign) and len(st.targets) == 1:
                        tgt = st.targets[0]
                        var_entries: list[tuple[str, bool]] = []
                        if isinstance(tgt, ast.Name):
                            var_entries = [(tgt.id, False)]
                        elif isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                            var_entries = [(f"self.{tgt.attr}", False)]
                        elif isinstance(tgt, (ast.Tuple, ast.List)):
                            for elt in tgt.elts:
                                if isinstance(elt, ast.Name):
                                    var_entries.append((elt.id, True))

                        if var_entries:
                            if len(var_entries) == 1 and not var_entries[0][1]:
                                vk = var_entries[0][0]
                                if isinstance(st.value, ast.Call):
                                    cc = _constructed_class_leaf(st.value)
                                    if cc is None and isinstance(st.value.func, ast.Name) and st.value.func.id in imps["symbols"]:
                                        _, os_n = imps["symbols"][st.value.func.id]
                                        if os_n[:1].isupper():
                                            cc = os_n
                                    if cc is not None:
                                        instance_class_vars[vk] = cc
                                        local_callable_vars.discard(vk)
                                    else:
                                        instance_class_vars.pop(vk, None)
                                        local_callable_vars.add(vk)
                                    shadowed_local_vars.add(vk)
                                else:
                                    # Single-assignment local literal propagation (P1.2)
                                    if local_assign_counts.get(vk, 0) == 1:
                                        lv = _eval_literal_with_env(st.value, cur_env)
                                        if lv is not _SENTINEL_UNPARSED:
                                            cur_env[vk] = lv
                                    else:
                                        cur_env.pop(vk, None)
                                        shadowed_local_vars.add(vk)

                            if isinstance(st.value, ast.Call):
                                ik = f"__inline_call_{id(st.value)}"
                                if ik in origin_vars:
                                    bo = origin_vars[ik]
                                    for vk, is_tup in var_entries:
                                        origin_vars[vk] = {**bo, "projection": "tuple_element" if is_tup else "direct"}
                                else:
                                    # P0.2: Try same-file helper OR cross-file imported 1-hop helper!
                                    h_expr = dotted_expr(st.value.func)
                                    h_leaf = h_expr.rsplit(".", 1)[-1] if h_expr else ""
                                    h_pair: tuple[str, ast.FunctionDef | ast.AsyncFunctionDef] | None = (
                                        helpers.get(h_expr) or helpers.get(h_leaf)
                                    )
                                    if h_pair is None:
                                        if isinstance(st.value.func, ast.Name) and st.value.func.id in imps["symbols"] and st.value.func.id not in imps["shadowed"]:
                                            h_rel, h_orig = imps["symbols"][st.value.func.id]
                                            h_tree = cache.load_tree(h_rel)
                                            if h_tree is not None:
                                                cands = [
                                                    n for n in h_tree.body
                                                    if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == h_orig
                                                ]
                                                if len(cands) == 1:
                                                    h_pair = (h_rel, cands[0])
                                        elif isinstance(st.value.func, ast.Attribute) and isinstance(st.value.func.value, ast.Name):
                                            ma = st.value.func.value.id
                                            if ma in imps["modules"] and ma not in imps["shadowed"]:
                                                h_rel = imps["modules"][ma]
                                                h_tree = cache.load_tree(h_rel)
                                                if h_tree is not None:
                                                    cands = [
                                                        n for n in h_tree.body
                                                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == st.value.func.attr
                                                    ]
                                                    if len(cands) == 1:
                                                        h_pair = (h_rel, cands[0])

                                    if h_pair is not None:
                                        h_rel, h_node = h_pair
                                        h_res = _analyze_crossfile_helper_return(
                                            cache,
                                            h_node,
                                            h_rel,
                                            st.value,
                                            cur_env,
                                            instance_class_vars,
                                            descriptors,
                                            prod_sigs,
                                        )
                                        if h_res is not None:
                                            desc = h_res["descriptor"]
                                            src_tag = "same_file_helper" if h_rel == rel_file else "cross_file_helper"
                                            cs_rec = {
                                                "target_symbol": desc["raw_symbol"],
                                                "matched_clause_symbols": [desc["raw_symbol"]],
                                                "matched_clause_ids": list(desc["clause_ids"]),
                                                "anchor_kind": desc["kind"],
                                                "binding_status": "RESOLVED",
                                                "ambiguous_reason": None,
                                                "resolution_source": src_tag,
                                                "callsite_line": st.lineno,
                                                "via_helper": h_res["helper_name"],
                                                "helper_file": h_rel,
                                                "helper_def_line": h_res["helper_def_line"],
                                                "bound_args": h_res["bound_args"],
                                                "has_star_unpack": h_res["has_star_unpack"],
                                                "row_index": r_idx,
                                                "provenance_chain": [
                                                    {"edge": "test_to_helper", "file": rel_file, "call_line": st.lineno, "def_file": h_rel, "def_line": h_res["helper_def_line"]},
                                                    {"edge": "helper_to_target", "file": h_rel, "call_line": h_res["helper_target_line"], "arg_mapping": h_res["arg_mapping"]},
                                                ],
                                            }
                                            target_callsites.append(cs_rec)
                                            resolution_source_totals[src_tag] = resolution_source_totals.get(src_tag, 0) + 1
                                            for vk, is_tup in var_entries:
                                                origin_vars[vk] = {**cs_rec, "projection": "tuple_element" if is_tup else "direct"}
                                            helper_pair_refs.append({
                                                "helper_name": h_res["helper_name"],
                                                "helper_file": h_rel,
                                                "callsite_line": st.lineno,
                                                "definition_start_line": h_res["helper_def_line"],
                                                "role": "returns_target",
                                            })
                                            continue
                                    d_orig, _, _ = _find_origin_with_attr_v22(st.value, origin_vars)
                                    if d_orig is not None:
                                        for vk, _ in var_entries:
                                            origin_vars[vk] = {**d_orig, "projection": "derived_expr"}
                                    else:
                                        for vk, _ in var_entries:
                                            origin_vars.pop(vk, None)
                            else:
                                # P1.3: Preserve `val = res.attr` projection cleanly!
                                d_orig, d_proj, _ = _find_origin_with_attr_v22(st.value, origin_vars)
                                if d_orig is not None:
                                    for vk, is_tup in var_entries:
                                        origin_vars[vk] = {
                                            **d_orig,
                                            "projection": "derived_expr" if is_tup else d_proj,
                                        }
                                else:
                                    for vk, _ in var_entries:
                                        origin_vars.pop(vk, None)

                    # 1-hop assertion helper call
                    if isinstance(st, ast.Expr) and isinstance(st.value, ast.Call):
                        h_expr = dotted_expr(st.value.func)
                        h_leaf = h_expr.rsplit(".", 1)[-1] if h_expr else ""
                        if h_leaf not in _ALL_RECOGNIZED_ASSERT_LEAVES:
                            hp = helpers.get(h_expr) or helpers.get(h_leaf)
                            if hp is not None:
                                _, hn = hp
                                h_params = [a.arg for a in hn.args.args if a.arg not in {"self", "cls"}]
                                h_origs: dict[str, dict[str, Any]] = {}
                                h_env = dict(cur_env)
                                for pn, ca in zip(h_params, st.value.args):
                                    co, cp, _ = _find_origin_with_attr_v22(ca, origin_vars)
                                    if co is not None:
                                        h_origs[pn] = _attach_projection_to_origin(co, cp)  # type: ignore[assignment]
                                    lv = _eval_literal_with_env(ca, cur_env)
                                    if lv is not _SENTINEL_UNPARSED:
                                        h_env[pn] = lv
                                added = 0
                                for h_st in hn.body:
                                    for h_sub in ast.walk(h_st):
                                        if isinstance(h_sub, ast.Call):
                                            rcs = _record_call(h_sub, callsite_line=st.lineno, via_helper=hn.name, helper_def_line=h_sub.lineno)
                                            mo = _merge_recs(rcs)
                                            if mo is not None:
                                                h_origs[f"__inline_call_{id(h_sub)}"] = mo
                                    for ea in _parse_assertion_predicate_v22(h_st, h_origs, h_env):
                                        ea["via_helper"] = hn.name
                                        ea["helper_callsite_line"] = st.lineno
                                        assertions.append(ea)
                                        added += 1
                                if added:
                                    helper_pair_refs.append({
                                        "helper_name": hn.name,
                                        "callsite_line": st.lineno,
                                        "definition_start_line": hn.lineno,
                                        "role": "asserting_helper",
                                    })
                                continue

                    if isinstance(st, (ast.If, ast.For, ast.While)):
                        if isinstance(st, ast.For) and _eval_literal_with_env(st.iter, cur_env) is _SENTINEL_UNPARSED:
                            u_flags_inst.add("dynamic_loop_input")
                        _walk(st.body)
                        if getattr(st, "orelse", None):
                            _walk(st.orelse)
                        continue

                    assertions.extend(_parse_assertion_predicate_v22(st, origin_vars, cur_env))

            _walk(list(fn_node.body))
            exec_instances.append({
                "row_index": r_idx,
                "env_bindings": {k: v for k, v in cur_env.items() if k not in file_consts},
                "target_callsites": target_callsites,
                "assertions": assertions,
                "helper_pair_refs": helper_pair_refs,
                "uncertainty_flags": sorted(u_flags_inst),
            })

        all_callsites = [cs for inst in exec_instances for cs in inst["target_callsites"]]
        all_assertions = [a for inst in exec_instances for a in inst["assertions"]]
        u_flags: set[str] = {fl for inst in exec_instances for fl in inst["uncertainty_flags"]}
        if param_dynamic:
            u_flags.add("dynamic_parametrize")
        if unbound_fixture_params:
            if any(p in {"monkeypatch", "mocker"} for p in unbound_fixture_params):
                u_flags.add("p2_mock_interception")
            elif not all(p in fixture_cls_vars or p in fixture_target_origins for p in unbound_fixture_params):
                u_flags.add("fixture_injected_params")

        has_local = any(not a.get("via_helper") for a in all_assertions)
        has_helper = any(bool(a.get("via_helper")) for a in all_assertions)
        ownership_mode = (
            "local_and_shared_helper"
            if (has_local and has_helper)
            else ("shared_helper_only" if has_helper else ("local_only" if has_local else "no_modeled_assertion"))
        )
        has_orig = any(a.get("verified_origin") is not None for a in all_assertions)
        has_orig_sem = any(
            a.get("verified_origin") is not None
            and not str((a.get("predicate") or {}).get("kind") or "unmodeled").startswith("unmodeled")
            for a in all_assertions
        )
        if has_orig:
            origin_bound_methods += 1
        if has_orig_sem:
            origin_semantics_modeled_methods += 1

        # Reuse strict Fix A rule: zero resolved callsites ALWAYS yields `UNKNOWN` (never `CLEAR_NON_OWNER`)
        resolved_cs = [cs for cs in all_callsites if cs.get("binding_status", "RESOLVED") == "RESOLVED"]
        if not resolved_cs:
            ext_hint = "UNKNOWN"
        elif (bool(param_rows) and len(param_rows) >= 2) or has_explicit_list:
            any_var = any(
                any(b.get("mode") == "explicit_literal" for b in (cs.get("bound_args") or {}).values())
                for cs in resolved_cs
            )
            ext_hint = "CLEAR_OWNER" if any_var else "UNKNOWN"
        else:
            qs_low = cid.split("::", 1)[-1].lower()
            ml = qs_low.rsplit(".", 1)[-1]
            if any(tok and ml in {f"test_{tok}", f"test_{tok}_basic", f"test_{tok}_default", f"test_{tok}_params"} for tok in owner_name_tokens):
                ext_hint = "CLEAR_OWNER"
            elif (
                not any(cs.get("binding_status") == "AMBIGUOUS" for cs in all_callsites)
                and not (u_flags & {"dynamic_parametrize", "dynamic_loop_input", "fixture_injected_params", "dynamic_arg_unpack"})
                and all(
                    not cs.get("has_star_unpack")
                    and bool(cs.get("bound_args"))
                    and all(b.get("mode") == "omitted_default" for b in (cs.get("bound_args") or {}).values())
                    for cs in resolved_cs
                )
                and not any(tok in qs_low for tok in owner_name_tokens if tok)
            ):
                ext_hint = "CLEAR_NON_OWNER"
            else:
                ext_hint = "UNKNOWN"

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
                "used_constant_propagation": used_const_prop,
                "has_explicit_list_loop": has_explicit_list,
                "fixture_params": unbound_fixture_params,
                "resolved_fixture_params": sorted(set(fixture_cls_vars) | set(fixture_target_origins)),
            },
            "ownership_mode": ownership_mode,
            "extension_role_hint": ext_hint,
            "has_verified_call_origin": has_orig,
            "has_modeled_origin_semantics": has_orig_sem,
            "uncertainty_flags": sorted(u_flags),
            "execution_instances": exec_instances,
        })

    n_mod = len(test_models)
    return {
        "schema": TEST_MODEL_V22_SCHEMA_VERSION,
        "parser_profile": "v2.2",
        "modeler_version": MODELER_V22_ENGINE_VERSION,
        "identity_resolution": id_res,
        "production_signatures_found": sorted(prod_sigs.keys()),
        "repo_gates": repo_gates,
        "target_anchor_meta": [
            {
                "raw_symbol": d["raw_symbol"],
                "file_path": d["file_path"],
                "is_non_py_anchor": d["is_non_py_anchor"],
                "is_test_file_anchor": d["is_test_file_anchor"],
            }
            for d in descriptors
        ],
        "test_models": test_models,
        "modeling_metrics": {
            "requested_raw_count": len(raw_test_ids),
            "modeled_method_count": n_mod,
            "origin_bound_method_count": origin_bound_methods,
            "origin_semantics_modeled_method_count": origin_semantics_modeled_methods,
            "origin_resolution_rate": round(origin_bound_methods / n_mod, 4) if n_mod else 0.0,
            "origin_semantics_modeled_rate": round(origin_semantics_modeled_methods / n_mod, 4) if n_mod else 0.0,
            "resolution_source_totals": dict(sorted(resolution_source_totals.items())),
        },
    }
