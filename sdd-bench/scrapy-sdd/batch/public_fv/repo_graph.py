"""Three-layer cross-file static test dependency graph and production AST slicer.

Repository-agnostic, read-only, stdlib-only (`ast`, `tokenize`, `tomllib`, `configparser`):
1. Layer 1 (Cross-File MRO & Base-Suite Penetration): Resolves cross-file test class inheritance
   so concrete subclass test files automatically surface physically defined `BaseFile::BaseClass.test_*`
   identities required by `testcase-v1`, and propagates subclass anchor hits upward to shared bases.
2. Layer 2 (Fixture & Monkeypatch/Mock Interception Hazard Index): Maps `@pytest.fixture` instantiation
   chains and `monkeypatch.setattr` / `mock.patch` intercepted targets back to valid `test_*` identities.
3. Layer 3 (Path-Stem & Dynamic Plugin Registry Alias Map): Connects dynamically loaded plugin modules
   and nested package stems to both unit and integration test suites without requiring explicit imports.
"""
from __future__ import annotations

import ast
from collections import defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
import tokenize
import tomllib
from typing import Any

_PORTABLE_TEST_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$", re.I)
_EXCLUDED_DIRS = frozenset({
    ".git", ".venv", "venv", "__pycache__", "node_modules",
    ".tox", "build", "dist", "test-intentions", "openspec",
})
_INTERCEPT_FUNCS = frozenset({"setattr", "delattr", "patch", "patch.object"})
_MOCK_CONSTRUCTORS = frozenset({"Mock", "MagicMock", "AsyncMock"})


def _dotted_expr(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return parts[-1] if parts else ""


def _path_to_module(rel_path: str) -> str:
    mod = rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[:-9]
    return mod


def _strip_source_root_module(rel_path: str) -> list[str]:
    full = _path_to_module(rel_path)
    out = [full]
    for prefix in ("lib.", "src."):
        if full.startswith(prefix) and len(full) > len(prefix):
            out.append(full[len(prefix):])
    return out


def _iter_repo_test_files(repo_root: Path) -> list[str]:
    found: list[str] = []
    for path in sorted(repo_root.rglob("*.py")):
        if path.is_symlink():
            continue
        rel_parts = path.relative_to(repo_root).parts
        if any(p in _EXCLUDED_DIRS for p in rel_parts):
            continue
        rel = path.relative_to(repo_root).as_posix()
        if rel_parts[0] in {"tests", "test", "testing"} or bool(_PORTABLE_TEST_RE.search(rel)):
            found.append(rel)
    return found


def _resolve_relative_module(cur_rel_path: str, level: int, mod_name: str | None) -> str:
    parts = list(Path(cur_rel_path).parts[:-1])
    up = max(0, level - 1)
    if up <= len(parts):
        base_parts = parts[: len(parts) - up]
    else:
        base_parts = []
    if mod_name:
        base_parts.extend(mod_name.split("."))
    return ".".join(base_parts)


def _extract_intercept_from_call(call: ast.Call) -> list[tuple[str, str]]:
    """Extract (target, leaf_attr) from monkeypatch.setattr / mock.patch / patch.object calls."""
    fn_dotted = _dotted_expr(call.func)
    if not fn_dotted:
        return []
    hits: list[tuple[str, str]] = []
    # Pattern 1: monkeypatch.setattr(os, "makedirs", ...) or monkeypatch.setattr("os.makedirs", ...)
    if fn_dotted.endswith((".setattr", ".delattr")) and ("monkeypatch" in fn_dotted or "mp." in fn_dotted):
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
            obj_name = _dotted_expr(call.args[0])
            attr_name = call.args[1].value
            full = f"{obj_name}.{attr_name}" if obj_name else attr_name
            hits.append((full, attr_name))
        elif len(call.args) >= 1 and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            raw = call.args[0].value
            leaf = raw.rsplit(".", 1)[-1]
            hits.append((raw, leaf))
    # Pattern 2: mock.patch("pkg.mod.attr", ...) or mocker.patch("pkg.mod.attr", ...)
    elif fn_dotted == "patch" or fn_dotted.endswith(".patch"):
        if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
            raw = call.args[0].value
            leaf = raw.rsplit(".", 1)[-1]
            hits.append((raw, leaf))
    # Pattern 3: mock.patch.object(TargetObj, "attr", ...)
    elif fn_dotted.endswith(".patch.object") and len(call.args) >= 2:
        obj_name = _dotted_expr(call.args[0])
        if isinstance(call.args[1], ast.Constant) and isinstance(call.args[1].value, str):
            attr_name = call.args[1].value
            full = f"{obj_name}.{attr_name}" if obj_name else attr_name
            hits.append((full, attr_name))
    return hits


def build_or_load_repo_test_graph(repo_root: Path, *, use_cache: bool = True) -> dict[str, Any]:
    """Build or load cached 3-layer static test dependency graph under /tmp."""
    repo_root = repo_root.resolve()
    test_files = _iter_repo_test_files(repo_root)
    fp_seed = f"v46-graph::{repo_root}::{len(test_files)}::{test_files[:5]}::{test_files[-5:]}"
    cache_key = hashlib.sha256(fp_seed.encode("utf-8")).hexdigest()[:16]
    cache_path = Path(tempfile.gettempdir()) / f"fv-repo-graph-{cache_key}.json"
    if use_cache and cache_path.is_file():
        try:
            return json.loads(cache_path.read_text(encoding="utf-8"))
        except Exception:
            pass

    t0 = time.monotonic()
    mod_to_file: dict[str, str] = {}
    for rel in test_files:
        for m in _strip_source_root_module(rel):
            mod_to_file[m] = rel
        # Also index suffix after first tests/ or test/ segment for relative test imports
        for marker in ("tests/", "test/"):
            idx = rel.find(marker)
            if idx >= 0:
                sub_mod = _path_to_module(rel[idx:])
                mod_to_file.setdefault(sub_mod, rel)
                inner_mod = _path_to_module(rel[idx + len(marker):])
                if inner_mod:
                    mod_to_file.setdefault(inner_mod, rel)

    # Layer 1 structures
    class_defs: dict[str, dict[str, Any]] = {}  # "rel::QualClass" -> meta
    simple_class_index: dict[str, list[str]] = defaultdict(list)  # "BaseName" -> ["rel::QualClass", ...]
    file_imports: dict[str, dict[str, str]] = {}  # rel -> {local_alias: "source_module.Symbol"}

    # Layer 2 structures
    fixtures: dict[str, list[dict[str, Any]]] = defaultdict(list)  # fixture_name -> [{file, autouse, calls}]
    fixture_consumers: dict[str, list[str]] = defaultdict(list)  # fixture_name -> [test_id]
    interceptions: list[dict[str, Any]] = []

    # Layer 3 structures
    stem_to_files: dict[str, list[str]] = defaultdict(list)

    for rel in test_files:
        p = Path(rel)
        stem_clean = re.sub(r"^test_|_test$", "", p.stem.lower())
        if len(stem_clean) >= 2:
            stem_to_files[stem_clean].append(rel)
        for part in p.parts[:-1]:
            pl = part.lower()
            if pl not in {"test", "tests", "testing", "units", "unit", "integration", "targets"} and len(pl) >= 3:
                stem_to_files[pl].append(rel)

        fpath = repo_root / rel
        try:
            src = fpath.read_text(encoding="utf-8", errors="ignore")
            if not any(k in src for k in ("class ", "fixture", "monkeypatch", "patch")):
                continue
            tree = ast.parse(src)
        except Exception:
            continue

        imp_map: dict[str, str] = {}
        for node in tree.body:
            if isinstance(node, ast.ImportFrom):
                base_mod = (
                    _resolve_relative_module(rel, node.level, node.module)
                    if node.level > 0
                    else (node.module or "")
                )
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    local = alias.asname or alias.name
                    imp_map[local] = f"{base_mod}.{alias.name}" if base_mod else alias.name
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    local = alias.asname or alias.name.split(".")[0]
                    imp_map[local] = alias.name
        file_imports[rel] = imp_map

        def visit_suite(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> list[str]:
            own_tests: list[str] = []
            for stmt in body:
                if isinstance(stmt, ast.ClassDef):
                    qual_cls = ".".join((*scope, stmt.name))
                    cls_key = f"{rel}::{qual_cls}"
                    raw_bases = []
                    for b in stmt.bases:
                        b_expr = _dotted_expr(b)
                        if b_expr and b_expr not in {"object", "TestCase", "ABC"}:
                            raw_bases.append(b_expr)
                    cls_tests = visit_suite(stmt.body, (*scope, stmt.name))
                    class_defs[cls_key] = {
                        "file": rel,
                        "qualname": qual_cls,
                        "simple_name": stmt.name,
                        "lineno": stmt.lineno,
                        "raw_bases": raw_bases,
                        "resolved_bases": [],
                        "direct_tests": cls_tests,
                    }
                    simple_class_index[stmt.name].append(cls_key)
                elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    dec_names = []
                    is_fixture = False
                    is_autouse = False
                    intercepts_here: list[tuple[str, str]] = []
                    for dec in stmt.decorator_list:
                        d_fn = _dotted_expr(dec.func if isinstance(dec, ast.Call) else dec)
                        leaf_d = d_fn.rsplit(".", 1)[-1]
                        dec_names.append(leaf_d)
                        if leaf_d in {"fixture", "fixturefunc"}:
                            is_fixture = True
                            if isinstance(dec, ast.Call):
                                for kw in dec.keywords:
                                    if kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                                        is_autouse = True
                        if isinstance(dec, ast.Call):
                            intercepts_here.extend(_extract_intercept_from_call(dec))

                    calls_in_fn: set[str] = set()
                    for sub in ast.walk(stmt):
                        if isinstance(sub, ast.Call):
                            c_expr = _dotted_expr(sub.func)
                            if c_expr:
                                calls_in_fn.add(c_expr.rsplit(".", 1)[-1])
                            intercepts_here.extend(_extract_intercept_from_call(sub))

                    if is_fixture:
                        fixtures[stmt.name].append({
                            "file": rel,
                            "autouse": is_autouse,
                            "calls": sorted(calls_in_fn)[:25],
                        })
                        continue

                    if not stmt.name.startswith("test"):
                        continue

                    qual_fn = ".".join((*scope, stmt.name))
                    tid = f"{rel}::{qual_fn}"
                    own_tests.append(tid)

                    arg_names = [
                        a.arg for a in (list(stmt.args.posonlyargs) + list(stmt.args.args) + list(stmt.args.kwonlyargs))
                        if a.arg not in {"self", "cls"}
                    ]
                    for an in arg_names:
                        fixture_consumers[an].append(tid)

                    if intercepts_here:
                        seen_int: set[tuple[str, str]] = set()
                        for tgt, leaf in intercepts_here:
                            if (tgt, leaf) in seen_int:
                                continue
                            seen_int.add((tgt, leaf))
                            interceptions.append({
                                "test_id": tid,
                                "file": rel,
                                "lineno": stmt.lineno,
                                "target": tgt,
                                "leaf_attr": leaf,
                                "arg_fixtures": arg_names[:6],
                                "calls": sorted(calls_in_fn)[:20],
                            })
            return own_tests

        visit_suite(tree.body)

    # Resolve cross-file base class pointers
    subclasses_of: dict[str, list[str]] = defaultdict(list)
    for cls_key, meta in class_defs.items():
        rel = meta["file"]
        imp_map = file_imports.get(rel, {})
        resolved: list[str] = []
        for rb in meta["raw_bases"]:
            parts = rb.split(".")
            head = parts[0]
            simple = parts[-1]
            target_cls_key = None
            # 1. Same-file class check
            same_file_key = f"{rel}::{simple}"
            if same_file_key in class_defs and same_file_key != cls_key:
                target_cls_key = same_file_key
            # 2. Imported symbol or module.Class check
            elif head in imp_map:
                mapped = imp_map[head]
                if len(parts) > 1:
                    mod_cand = f"{mapped}.{'.'.join(parts[1:-1])}".rstrip(".")
                else:
                    mod_cand = mapped.rsplit(".", 1)[0] if "." in mapped else ""
                if mod_cand in mod_to_file:
                    cand_file = mod_to_file[mod_cand]
                    cand_key = f"{cand_file}::{simple}"
                    if cand_key in class_defs:
                        target_cls_key = cand_key
            # 3. Fallback unique simple class name across test suite
            if target_cls_key is None:
                cands = [ck for ck in simple_class_index.get(simple, []) if ck != cls_key]
                if len(cands) == 1:
                    target_cls_key = cands[0]
                elif cands:
                    # Prefer base classes that actually define test_* methods
                    with_tests = [ck for ck in cands if class_defs[ck]["direct_tests"]]
                    if len(with_tests) == 1:
                        target_cls_key = with_tests[0]
            if target_cls_key and target_cls_key not in resolved:
                resolved.append(target_cls_key)
                subclasses_of[target_cls_key].append(cls_key)
        meta["resolved_bases"] = resolved

    graph = {
        "schema": "repo-test-graph-v4",
        "test_file_count": len(test_files),
        "class_defs": class_defs,
        "subclasses_of": dict(subclasses_of),
        "fixtures": dict(fixtures),
        "fixture_consumers": dict(fixture_consumers),
        "interceptions": interceptions,
        "stem_to_files": {k: sorted(set(v)) for k, v in stem_to_files.items()},
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    if use_cache:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_cache = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
            tmp_cache.write_text(json.dumps(graph, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_cache, cache_path)
        except OSError:
            pass
    return graph


def resolve_cross_file_inherited_tests(
    graph: dict[str, Any],
    candidate_files: list[str],
    anchors_low: list[str],
    *,
    max_hops: int = 3,
) -> list[dict[str, Any]]:
    """Given candidate test files, traverse parent Base* classes up to `max_hops` across files
    and return valid `BaseFile::BaseClass.test_*` identities defined in ancestor classes."""
    class_defs = graph["class_defs"]
    cand_set = set(candidate_files)
    seed_classes = [ck for ck, m in class_defs.items() if m["file"] in cand_set]

    visited: set[str] = set(seed_classes)
    frontier = list(seed_classes)
    inherited_hits: list[dict[str, Any]] = []

    for hop in range(1, max_hops + 1):
        next_frontier: list[str] = []
        for ck in frontier:
            child_meta = class_defs.get(ck)
            if not child_meta:
                continue
            for base_ck in child_meta.get("resolved_bases", []):
                base_meta = class_defs.get(base_ck)
                if not base_meta:
                    continue
                if base_meta["file"] != child_meta["file"] and base_meta["direct_tests"]:
                    ranked_tests = sorted(
                        base_meta["direct_tests"],
                        key=lambda tid: sum(1 for a in anchors_low if a and a in tid.lower()),
                        reverse=True,
                    )
                    inherited_hits.append({
                        "child_class": ck,
                        "base_class": base_ck,
                        "base_file": base_meta["file"],
                        "hop": hop,
                        "inherited_test_count": len(base_meta["direct_tests"]),
                        "top_valid_base_test_ids": ranked_tests[:8],
                    })
                if base_ck not in visited:
                    visited.add(base_ck)
                    next_frontier.append(base_ck)
        frontier = next_frontier
        if not frontier:
            break

    # Rank discovered cross-file Base* suites by anchor relevance of their test methods
    inherited_hits.sort(
        key=lambda item: (
            -sum(
                1
                for tid in class_defs[item["base_class"]]["direct_tests"]
                for a in anchors_low
                if a and a in tid.lower()
            ),
            item["hop"],
            item["base_class"],
        )
    )
    return inherited_hits


def resolve_inherited_test_identity(
    graph: dict[str, Any],
    test_id: str,
    *,
    max_hops: int = 5,
) -> tuple[str | None, str | None]:
    """Deterministically resolve an un-overridden inherited `ChildFile::ChildClass.test_*`
    identity to its physical ancestor definition `BaseFile::BaseClass.test_*` via MRO."""
    if "::" not in test_id:
        return None, None
    rel_path, qual_sym = test_id.split("::", 1)
    if "." not in qual_sym:
        return None, None
    cls_qual, method_name = qual_sym.rsplit(".", 1)
    if not method_name.startswith("test"):
        return None, None

    class_defs = graph.get("class_defs", {})
    cls_key = f"{rel_path}::{cls_qual}"
    if cls_key not in class_defs:
        return None, None
    if test_id in set(class_defs[cls_key].get("direct_tests", [])):
        return test_id, None

    visited: set[str] = {cls_key}
    frontier: list[str] = [cls_key]
    for _hop in range(max_hops):
        next_frontier: list[str] = []
        for ck in frontier:
            c_meta = class_defs.get(ck)
            if not c_meta:
                continue
            for base_ck in c_meta.get("resolved_bases", []):
                b_meta = class_defs.get(base_ck)
                if not b_meta:
                    continue
                cand_tid = f"{b_meta['file']}::{b_meta['qualname']}.{method_name}"
                if cand_tid in set(b_meta.get("direct_tests", [])):
                    kind = (
                        "CROSS_FILE_BASE_MRO"
                        if b_meta["file"] != rel_path
                        else "SAME_FILE_BASE_MRO"
                    )
                    return cand_tid, kind
                if base_ck not in visited:
                    visited.add(base_ck)
                    next_frontier.append(base_ck)
        frontier = next_frontier
        if not frontier:
            break
    return None, None


def slice_production_anchors(repo_root: Path, prod_anchors: list[str]) -> dict[str, Any]:
    """Deterministically slice Base production AST for declared `path::symbol` or `path` anchors,
    following 1-hop intra-file helper calls to extract signatures, defaults, raised exceptions,
    warnings, external calls, dotted module paths, and plugin identifiers."""
    repo_root = repo_root.resolve()
    parameters: list[dict[str, Any]] = []
    full_signatures: list[dict[str, Any]] = []
    leaf_def_owners: dict[str, set[str]] = defaultdict(set)
    raised_exceptions: list[dict[str, Any]] = []
    emitted_warnings: list[dict[str, Any]] = []
    called_leaf_symbols: set[str] = set()
    called_dotted_symbols: set[str] = set()
    dotted_modules: set[str] = set()
    plugin_aliases: set[str] = set()
    prod_stems: set[str] = set()
    anchor_symbol_names: set[str] = set()

    for raw in prod_anchors:
        raw = raw.strip()
        if not raw:
            continue
        if "::" in raw:
            rel_path, sym_spec = raw.split("::", 1)
            anchor_symbol_names.add(sym_spec.split(".")[-1])
            anchor_symbol_names.add(sym_spec.split(".")[0])
        else:
            rel_path, sym_spec = raw, ""
        rel_path = rel_path.strip().lstrip("/")
        fpath = repo_root / rel_path
        if not fpath.is_file():
            if sym_spec:
                anchor_symbol_names.add(sym_spec.split(".")[-1])
            elif "." not in rel_path and "/" not in rel_path:
                anchor_symbol_names.add(rel_path)
            continue

        p_obj = Path(rel_path)
        if p_obj.stem != "__init__":
            prod_stems.add(p_obj.stem.lower())
        elif len(p_obj.parts) >= 2:
            prod_stems.add(p_obj.parts[-2].lower())

        for dm in _strip_source_root_module(rel_path):
            dotted_modules.add(dm)

        try:
            with tokenize.open(fpath) as stream:
                src = stream.read()
            tree = ast.parse(src)
        except Exception:
            continue

        # Index all functions/methods and class string attributes in this production file
        defs_by_qual: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        defs_by_leaf: dict[str, list[ast.FunctionDef | ast.AsyncFunctionDef]] = defaultdict(list)

        def index_prod(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    for sub in node.body:
                        if isinstance(sub, ast.Assign):
                            for t in sub.targets:
                                if isinstance(t, ast.Name) and t.id in {"name", "plugin_name", "_load_name"}:
                                    if isinstance(sub.value, ast.Constant) and isinstance(sub.value.value, str):
                                        plugin_aliases.add(sub.value.value)
                    index_prod(node.body, (*scope, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    q = ".".join((*scope, node.name))
                    defs_by_qual[q] = node
                    defs_by_leaf[node.name].append(node)
                    leaf_def_owners[node.name].add(f"{rel_path}::{q}")

        index_prod(tree.body)

        target_nodes: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = []
        if sym_spec:
            if sym_spec in defs_by_qual:
                target_nodes.append((sym_spec, defs_by_qual[sym_spec]))
            else:
                # Match class prefix (all methods of ClassName) or leaf function name
                cls_matches = [(q, n) for q, n in defs_by_qual.items() if q.startswith(sym_spec + ".")]
                if cls_matches:
                    target_nodes.extend(cls_matches)
                elif sym_spec.split(".")[-1] in defs_by_leaf:
                    for n in defs_by_leaf[sym_spec.split(".")[-1]]:
                        target_nodes.append((n.name, n))
        else:
            # Bare file path without ::symbol -> skip generic Python dunders (except __init__) to prevent 5,000-method noise
            for q, n in defs_by_qual.items():
                leaf_n = q.rsplit(".", 1)[-1]
                if leaf_n.startswith("__") and leaf_n.endswith("__") and leaf_n != "__init__":
                    continue
                target_nodes.append((q, n))

        # Expand 1-hop intra-file helper calls so delegated raises/syscalls/warnings are captured
        expanded_nodes: list[tuple[str, ast.FunctionDef | ast.AsyncFunctionDef]] = list(target_nodes)
        seen_nodes = {id(n) for _, n in expanded_nodes}
        for _q, fn_node in target_nodes:
            for sub in ast.walk(fn_node):
                if isinstance(sub, ast.Call):
                    c_leaf = _dotted_expr(sub.func).rsplit(".", 1)[-1]
                    for helper_node in defs_by_leaf.get(c_leaf, [])[:2]:
                        if id(helper_node) not in seen_nodes:
                            seen_nodes.add(id(helper_node))
                            expanded_nodes.append((helper_node.name, helper_node))

        # Extract complete signatures from all target_nodes (posonly, pos_or_kw, *vararg, kwonly, **kwarg)
        for q, fn_node in target_nodes:
            dec_leaves = {
                _dotted_expr(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1]
                for d in fn_node.decorator_list
            }
            is_staticmethod = "staticmethod" in dec_leaves
            is_classmethod = "classmethod" in dec_leaves
            in_class_scope = "." in q
            has_bound_receiver = in_class_scope and not is_staticmethod

            n_posonly = len(fn_node.args.posonlyargs)
            pos_args = list(fn_node.args.posonlyargs) + list(fn_node.args.args)
            n_def = len(fn_node.args.defaults)
            def_offset = len(pos_args) - n_def
            sig_params: list[dict[str, Any]] = []
            for idx, arg in enumerate(pos_args):
                if idx == 0 and has_bound_receiver:
                    continue
                kind = "posonly" if idx < n_posonly else "pos_or_kw"
                p_entry: dict[str, Any] = {"name": arg.arg, "kind": kind}
                if idx >= def_offset:
                    d_node = fn_node.args.defaults[idx - def_offset]
                    p_entry["default"] = ast.unparse(d_node)[:60]
                sig_params.append(p_entry)
            for kw_arg, kw_def in zip(fn_node.args.kwonlyargs, fn_node.args.kw_defaults):
                p_entry = {"name": kw_arg.arg, "kind": "kwonly"}
                if kw_def is not None:
                    p_entry["default"] = ast.unparse(kw_def)[:60]
                sig_params.append(p_entry)
            vararg_name = fn_node.args.vararg.arg if fn_node.args.vararg is not None else None
            kwarg_name = fn_node.args.kwarg.arg if fn_node.args.kwarg is not None else None
            sig_rec = {
                "symbol": f"{rel_path}::{q}",
                "qualname": q,
                "leaf": q.rsplit(".", 1)[-1],
                "owner_class": q.rsplit(".", 1)[0] if in_class_scope else None,
                "is_method": in_class_scope,
                "is_staticmethod": is_staticmethod,
                "is_classmethod": is_classmethod,
                "params": sig_params,
                "vararg": vararg_name,
                "kwarg": kwarg_name,
            }
            full_signatures.append(sig_rec)
            parameters.append({
                "symbol": f"{rel_path}::{q}",
                "params": [
                    ({k: v for k, v in p.items() if k in ("name", "default")})
                    for p in sig_params
                ],
                "vararg": vararg_name,
                "kwarg": kwarg_name,
            })

        # Extract raises, warnings, and external calls across primary + 1-hop helpers
        for _q, fn_node in expanded_nodes:
            for sub in ast.walk(fn_node):
                if isinstance(sub, ast.Raise) and sub.exc is not None:
                    if isinstance(sub.exc, ast.Call):
                        exc_name = _dotted_expr(sub.exc.func).rsplit(".", 1)[-1]
                        msgs = [
                            c.value[:80]
                            for c in ast.walk(sub.exc)
                            if isinstance(c, ast.Constant) and isinstance(c.value, str) and len(c.value.strip()) >= 4
                        ]
                        if exc_name:
                            raised_exceptions.append({"exception": exc_name, "messages": msgs[:2]})
                    elif isinstance(sub.exc, ast.Name):
                        raised_exceptions.append({"exception": sub.exc.id, "messages": []})
                elif isinstance(sub, ast.Call):
                    c_dotted = _dotted_expr(sub.func)
                    if not c_dotted:
                        continue
                    c_leaf = c_dotted.rsplit(".", 1)[-1]
                    called_leaf_symbols.add(c_leaf)
                    if "." in c_dotted and not c_dotted.startswith("self."):
                        called_dotted_symbols.add(c_dotted)
                    if c_leaf == "warn" or "warn" in c_leaf.lower():
                        w_msgs = [
                            a.value[:80]
                            for a in sub.args
                            if isinstance(a, ast.Constant) and isinstance(a.value, str)
                        ]
                        w_cats = [
                            _dotted_expr(a).rsplit(".", 1)[-1]
                            for a in sub.args[1:]
                            if isinstance(a, (ast.Name, ast.Attribute))
                        ]
                        emitted_warnings.append({"categories": w_cats[:2], "messages": w_msgs[:1]})

    # Scan pyproject.toml / setup.cfg entrypoints matching prod_stems
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            p_doc = tomllib.loads(pyproject.read_text(encoding="utf-8"))
            ep_groups = p_doc.get("project", {}).get("entry-points", {})
            for _grp, eps in ep_groups.items():
                if isinstance(eps, dict):
                    for ep_name, ep_target in eps.items():
                        if any(dm in str(ep_target) for dm in dotted_modules):
                            plugin_aliases.add(ep_name)
        except Exception:
            pass

    return {
        "anchor_symbols": sorted(anchor_symbol_names),
        "prod_stems": sorted(prod_stems),
        "dotted_modules": sorted(dotted_modules),
        "plugin_aliases": sorted(plugin_aliases),
        "signatures": parameters[:16],
        "full_signatures": full_signatures,
        "leaf_def_owners": {k: sorted(v) for k, v in leaf_def_owners.items()},
        "raised_exceptions": raised_exceptions[:12],
        "emitted_warnings": emitted_warnings[:8],
        "called_leaf_symbols": sorted(called_leaf_symbols),
        "called_dotted_symbols": sorted(called_dotted_symbols)[:40],
    }


def detect_interception_hazards(
    graph: dict[str, Any],
    prod_slice: dict[str, Any],
    candidate_files: set[str],
    priority_calls: set[str] | None = None,
    anchors_low: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Find existing tests that monkeypatch/mock a collaborator called by the modified production symbol
    while directly or via fixture exercising the modified symbol/module."""
    prod_calls_leaf = set(prod_slice.get("called_leaf_symbols", []))
    prod_calls_dotted = set(prod_slice.get("called_dotted_symbols", []))
    prio_set = {c.lower() for c in (priority_calls or set())}
    anc_list = [a.lower() for a in (anchors_low or []) if len(a) >= 3]
    prod_Syms = {s.lower() for s in prod_slice.get("anchor_symbols", []) if len(s) >= 3}
    prod_stems = {s.lower() for s in prod_slice.get("prod_stems", []) if len(s) >= 3}
    dotted_mods = set(prod_slice.get("dotted_modules", []))

    fixture_map = graph.get("fixtures", {})
    hazards: list[dict[str, Any]] = []
    seen_ids: set[tuple[str, str]] = set()

    # Ignore ultra-generic builtins from interception collision triggers
    ignored_leaves = {"get", "set", "pop", "append", "len", "str", "int", "list", "dict", "isinstance", "getattr"}

    for rec in graph.get("interceptions", []):
        leaf = rec["leaf_attr"]
        tgt = rec["target"]
        if leaf in ignored_leaves:
            continue
        intercepts_prod_call = (
            leaf in prod_calls_leaf
            or tgt in prod_calls_dotted
            or any(tgt.startswith(dm + ".") for dm in dotted_mods)
        )
        if not intercepts_prod_call:
            continue

        # Check coupling between this test (or its fixtures / path) and the modified production symbol/module
        test_calls_low = {c.lower() for c in rec.get("calls", [])}
        for fx_name in rec.get("arg_fixtures", []):
            for fx_def in fixture_map.get(fx_name, []):
                test_calls_low.update(c.lower() for c in fx_def.get("calls", []))

        in_cand_file = rec["file"] in candidate_files
        sym_coupled = bool(prod_Syms & test_calls_low) or any(st in rec["file"].lower() for st in prod_stems)
        direct_mod_patch = any(tgt.startswith(dm) for dm in dotted_mods)

        if in_cand_file or sym_coupled or direct_mod_patch:
            key = (rec["test_id"], tgt)
            if key in seen_ids:
                continue
            seen_ids.add(key)
            is_prio = int(leaf.lower() in prio_set or tgt.lower() in prio_set)
            anc_score = sum(1 for a in anc_list if a in rec["test_id"].lower() or a in tgt.lower())
            hazards.append({
                "test_id": rec["test_id"],
                "line": rec["lineno"],
                "intercepted_target": tgt,
                "hazard": "MODIFIED_PROD_CALLS_INTERCEPTED_TARGET",
                "_rank": (-is_prio, -anc_score, rec["file"] not in candidate_files, rec["test_id"]),
            })

    hazards.sort(key=lambda h: h["_rank"])
    return [{k: v for k, v in h.items() if k != "_rank"} for h in hazards[:12]]
