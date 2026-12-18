"""Deterministic read-only base AST call-resolution supplement for v5.1.5 T7c.2a.

Strictly public, zero-oracle, repository-agnostic:
- Inspects ONLY displayed test methods, public `task.md` clues (`extract_task_clues`), and
  pre-task `base` repository source files (`RepoSourceIndex`).
- Resolves three deterministic call patterns that simple direct-name matching can miss:
  1. `import_alias`: `from pkg.mod import target_fn as alias` / `import pkg.mod as m; m.target_fn(...)`
  2. `qualified_name`: `pkg.mod.target_fn(...)` or `mod.Cls.method(...)` where `mod` is imported
  3. `same_file_1hop_wrapper`: local helper/method in the same file calling an imported/aliased/qualified target
- Accepts a path ONLY when ALL THREE verifiable AST artifacts exist:
  (a) verified `callsite_ref` in the test (or 1-hop wrapper + test callsite),
  (b) UNIQUE `definition_ref` in the base repository production source,
  (c) associated input/result/assertion `check_ref` in the test or wrapper.
- Marks dynamic dispatch (`getattr`), ambiguous definitions (>1 production defs), reassigned
  aliases, and unresolved imports explicitly as `unknown` with exact `miss_reason`.
- NEVER modifies `D`, `B0`, `locations`, or T8 `structural-facts.jsonl`.
"""
from __future__ import annotations

import ast
import hashlib
from pathlib import Path
from typing import Any

from .analyzers import _find_ast_test_node
from .source_index import RepoSourceIndex, dotted_expr
from .task_clues import extract_task_clues

ELIGIBILITY_EVIDENCE_VERSION = "v515-t7c2a-eligibility-evidence-v1"


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_file_cached(
    repo_root: Path,
    rel_path: str,
    cache: dict[str, tuple[ast.Module | None, str]],
) -> tuple[ast.Module | None, str]:
    if rel_path not in cache:
        fp = repo_root / rel_path
        if not fp.is_file():
            cache[rel_path] = (None, "")
        else:
            sha = _file_sha256(fp)
            try:
                tree = ast.parse(fp.read_text(encoding="utf-8", errors="replace"), filename=rel_path)
            except SyntaxError:
                tree = None
            cache[rel_path] = (tree, sha)
    return cache[rel_path]


def _extract_file_imports(tree: ast.Module) -> tuple[dict[str, str], dict[str, tuple[str, str]], set[str]]:
    """Return `(module_aliases, symbol_aliases, reassigned_names)` at module level.

    - `module_aliases`: `{local_name: full_module_path}` (e.g. `import pkg.mod as m` -> `{"m": "pkg.mod"}`)
    - `symbol_aliases`: `{local_name: (module_path, orig_name)}` (e.g. `from pkg.mod import fn as f` -> `{"f": ("pkg.mod", "fn")}`)
    - `reassigned_names`: local names reassigned at module top-level after import (marked uncertain).
    """
    mod_aliases: dict[str, str] = {}
    sym_aliases: dict[str, tuple[str, str]] = {}
    assigned_after: set[str] = set()
    seen_imported: set[str] = set()

    for st in tree.body:
        if isinstance(st, ast.Import):
            for alias in st.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                mod_aliases[local] = alias.name
                seen_imported.add(local)
        elif isinstance(st, ast.ImportFrom):
            mod = st.module or ""
            for alias in st.names:
                if alias.name == "*":
                    continue
                local = alias.asname or alias.name
                sym_aliases[local] = (mod, alias.name)
                seen_imported.add(local)
        elif isinstance(st, (ast.Assign, ast.AnnAssign)):
            targets = st.targets if isinstance(st, ast.Assign) else [st.target]
            for t in targets:
                if isinstance(t, ast.Name) and t.id in seen_imported:
                    assigned_after.add(t.id)
    return mod_aliases, sym_aliases, assigned_after


def _find_reassigned_locals(fn_node: ast.FunctionDef | ast.AsyncFunctionDef, watched: set[str]) -> set[str]:
    """Detect if an imported name is locally shadowed/reassigned inside `fn_node`."""
    reassigned: set[str] = set()
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id in watched:
                    reassigned.add(t.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id in watched:
            reassigned.add(node.target.id)
    return reassigned


def _find_associated_check_ref(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    rel_path: str,
    file_sha: str,
) -> dict[str, Any] | None:
    """Return first deterministic AST assertion/raises/warns check ref inside `fn_node`, or None."""
    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assert):
            sl = int(node.lineno)
            el = int(getattr(node, "end_lineno", sl) or sl)
            return {"kind": "assert", "file_path": rel_path, "start_line": sl, "end_line": el, "file_sha256": file_sha}
        if isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    leaf = dotted_expr(item.context_expr.func).rsplit(".", 1)[-1]
                    if leaf in {"raises", "assertRaises", "assertRaisesRegex", "warns", "assertWarns", "assertWarnsRegex"}:
                        sl = int(node.lineno)
                        el = int(getattr(node, "end_lineno", sl) or sl)
                        return {"kind": f"with:{leaf}", "file_path": rel_path, "start_line": sl, "end_line": el, "file_sha256": file_sha}
        if isinstance(node, ast.Call):
            leaf = dotted_expr(node.func).rsplit(".", 1)[-1]
            if leaf.startswith("assert"):
                sl = int(getattr(node, "lineno", fn_node.lineno))
                el = int(getattr(node, "end_lineno", sl) or sl)
                return {"kind": f"call:{leaf}", "file_path": rel_path, "start_line": sl, "end_line": el, "file_sha256": file_sha}
    return None


def _resolve_unique_prod_def(
    *,
    index: RepoSourceIndex,
    symbol_leaf: str,
    module_hint: str,
) -> tuple[str, dict[str, Any] | None]:
    """Resolve `symbol_leaf` (+ optional `module_hint`) to a UNIQUE production definition in `index`.

    Returns `(status, def_ref_dict_or_none)` where status in:
    - `"unique"`: exactly 1 matching production definition
    - `"ambiguous"`: >1 matching production definitions (never guessed!)
    - `"not_found"`: 0 matching production definitions
    """
    cands = list(index.prod_by_leaf_lower.get(symbol_leaf.lower()) or [])
    if not cands:
        return "not_found", None

    # Filter by module_hint if available
    if module_hint:
        mod_parts = [p for p in module_hint.replace("/", ".").split(".") if p]
        filtered = []
        for d in cands:
            rpath = str(d.get("rel_path") or "").replace("\\", "/")
            r_mod = rpath[:-3].replace("/", ".") if rpath.endswith(".py") else rpath.replace("/", ".")
            if r_mod.endswith(module_hint) or all(pt in r_mod.split(".") for pt in mod_parts[-2:]):
                filtered.append(d)
        if filtered:
            cands = filtered

    # Deduplicate by (rel_path, qual_name, lineno)
    uniq = {(d["rel_path"], d["qual_name"], int(d["lineno"])): d for d in cands}
    if len(uniq) == 1:
        d = next(iter(uniq.values()))
        rel = str(d["rel_path"])
        return "unique", {
            "symbol": str(d["qual_name"]),
            "file_path": rel,
            "start_line": int(d["lineno"]),
            "end_line": int(d.get("end_lineno") or d["lineno"]),
            "file_sha256": str(index.file_hashes.get(rel) or ""),
        }
    return "ambiguous", None


def extract_task_eligibility_evidence(
    *,
    index: RepoSourceIndex,
    task_id: str,
    task_markdown: str,
    model_profile: str,
    base_sha: str,
    displayed_candidate_ids: list[str],
    existing_features_by_tid: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract verifiable public call-resolution evidence for all displayed candidates in one task."""
    clues = extract_task_clues(task_markdown)
    # Build lowercase target symbol set from public task.md clues (zero oracle!)
    target_syms_lower: set[str] = set()
    for item in (*clues.explicit_symbols, *clues.inferred_symbol_stems):
        s_raw = str(
            (item.get("symbol") or item.get("stem") or item.get("value") or "")
            if isinstance(item, dict)
            else (item or "")
        ).strip()
        s_low = s_raw.lower()
        if len(s_low) >= 3:
            target_syms_lower.add(s_low)
            if "." in s_low:
                target_syms_lower.add(s_low.rsplit(".", 1)[-1])

    ast_cache: dict[str, tuple[ast.Module | None, str]] = {}
    out_rows: list[dict[str, Any]] = []
    ex_map = existing_features_by_tid or {}

    for tid in displayed_candidate_ids:
        ex_f = ex_map.get(tid) or {}
        orig_tcm = str(ex_f.get("a_target_call_match") or "none")
        if "::" not in tid:
            continue
        rel_path, qualname = tid.split("::", 1)
        tree, fsha = _parse_file_cached(index.repo_root, rel_path, ast_cache)
        fn_node, cls_node = _find_ast_test_node(tree, qualname) if tree is not None else (None, None)

        if tree is None or fn_node is None:
            out_rows.append({
                "rule_version": ELIGIBILITY_EVIDENCE_VERSION,
                "model_profile": model_profile,
                "task_id": task_id,
                "base_sha": base_sha,
                "test_id": tid,
                "orig_target_call_match": orig_tcm,
                "supplement_verified": False,
                "resolution_status": "unknown",
                "miss_category": "parse_or_resolve_failed",
                "miss_reason": "ast_test_node_not_found",
                "verified_paths": [],
            })
            continue

        mod_aliases, sym_aliases, mod_reassigned = _extract_file_imports(tree)
        watched_names = set(mod_aliases.keys()) | set(sym_aliases.keys())
        local_reassigned = _find_reassigned_locals(fn_node, watched_names) | mod_reassigned

        # Index same-file top-level helpers & class methods for 1-hop wrapper lookup
        top_helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {
            st.name: st for st in tree.body if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and st.name != fn_node.name
        }
        cls_helpers: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
        if cls_node is not None:
            for st in cls_node.body:
                if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)) and st.name != fn_node.name:
                    cls_helpers[st.name] = st

        def _scan_calls_in_fn(
            target_fn: ast.FunctionDef | ast.AsyncFunctionDef,
            reassigned_set: set[str],
        ) -> tuple[list[dict[str, Any]], list[str]]:
            """Scan direct calls for import_alias or qualified_name matching `target_syms_lower`."""
            hits: list[dict[str, Any]] = []
            unknown_reasons: list[str] = []
            for node in ast.walk(target_fn):
                if not isinstance(node, ast.Call):
                    continue
                sl = int(getattr(node, "lineno", target_fn.lineno))
                el = int(getattr(node, "end_lineno", sl) or sl)
                fn_expr = node.func
                d_str = dotted_expr(fn_expr)
                leaf = d_str.rsplit(".", 1)[-1] if d_str else ""

                # Flag dynamic dispatch (`getattr(...)`)
                if leaf == "getattr":
                    unknown_reasons.append("dynamic_dispatch")
                    continue

                # Case A: direct call to imported symbol or alias (`alias(...)`)
                if isinstance(fn_expr, ast.Name) and fn_expr.id in sym_aliases:
                    if fn_expr.id in reassigned_set:
                        unknown_reasons.append("reassigned_alias")
                        continue
                    mod_p, orig_sym = sym_aliases[fn_expr.id]
                    if orig_sym.lower() in target_syms_lower or f"{mod_p}.{orig_sym}".lower() in target_syms_lower:
                        p_kind = "import_alias" if fn_expr.id != orig_sym else "qualified_name"
                        status, def_ref = _resolve_unique_prod_def(index=index, symbol_leaf=orig_sym, module_hint=mod_p)
                        if status == "unique" and def_ref is not None:
                            hits.append({
                                "pattern": p_kind,
                                "matched_symbol": orig_sym,
                                "module_hint": mod_p,
                                "callsite_ref": {"file_path": rel_path, "start_line": sl, "end_line": el, "file_sha256": fsha},
                                "definition_ref": def_ref,
                            })
                        elif status == "ambiguous":
                            unknown_reasons.append("ambiguous_definition")
                        else:
                            unknown_reasons.append("unresolved_import")

                # Case B: attribute call via imported module alias or imported class (`m.fn(...)` / `Cls.method(...)`)
                elif isinstance(fn_expr, ast.Attribute) and d_str:
                    parts = d_str.split(".")
                    root = parts[0]
                    if root in reassigned_set:
                        unknown_reasons.append("reassigned_alias")
                        continue
                    mod_hint = ""
                    sym_cand = parts[-1]
                    p_kind = "qualified_name"
                    if root in mod_aliases:
                        full_mod = mod_aliases[root]
                        mod_hint = ".".join([full_mod, *parts[1:-1]]) if len(parts) > 2 else full_mod
                        p_kind = "import_alias" if root != full_mod.split(".", 1)[0] else "qualified_name"
                    elif root in sym_aliases:
                        mod_p, orig_cls = sym_aliases[root]
                        mod_hint = mod_p
                        if orig_cls.lower() in target_syms_lower and sym_cand.lower() not in target_syms_lower:
                            sym_cand = orig_cls
                        p_kind = "import_alias" if root != orig_cls else "qualified_name"
                    else:
                        continue

                    if sym_cand.lower() in target_syms_lower or f"{mod_hint}.{sym_cand}".lower() in target_syms_lower:
                        status, def_ref = _resolve_unique_prod_def(index=index, symbol_leaf=sym_cand, module_hint=mod_hint)
                        if status == "unique" and def_ref is not None:
                            hits.append({
                                "pattern": p_kind,
                                "matched_symbol": sym_cand,
                                "module_hint": mod_hint,
                                "callsite_ref": {"file_path": rel_path, "start_line": sl, "end_line": el, "file_sha256": fsha},
                                "definition_ref": def_ref,
                            })
                        elif status == "ambiguous":
                            unknown_reasons.append("ambiguous_definition")
                        else:
                            unknown_reasons.append("unresolved_import")
            return hits, unknown_reasons

        direct_hits, unknown_reasons = _scan_calls_in_fn(fn_node, local_reassigned)
        test_check_ref = _find_associated_check_ref(fn_node, rel_path, fsha)

        verified_paths: list[dict[str, Any]] = []
        had_call_without_check = False

        for h in direct_hits:
            if test_check_ref is not None:
                verified_paths.append({
                    **h,
                    "wrapper_ref": None,
                    "check_ref": test_check_ref,
                })
            else:
                had_call_without_check = True

        # Case C: same-file 1-hop wrapper calls (`helper(...)` or `self._helper(...)`)
        for node in ast.walk(fn_node):
            if not isinstance(node, ast.Call):
                continue
            w_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
            w_name = ""
            if isinstance(node.func, ast.Name) and node.func.id in top_helpers:
                w_node = top_helpers[node.func.id]
                w_name = node.func.id
            elif (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"self", "cls"}
                and node.func.attr in cls_helpers
            ):
                w_node = cls_helpers[node.func.attr]
                w_name = f"{cls_node.name}.{node.func.attr}" if cls_node else node.func.attr
            if w_node is None:
                continue

            w_reassigned = _find_reassigned_locals(w_node, watched_names) | mod_reassigned
            w_hits, w_unk = _scan_calls_in_fn(w_node, w_reassigned)
            unknown_reasons.extend(w_unk)
            w_check_ref = test_check_ref or _find_associated_check_ref(w_node, rel_path, fsha)
            sl_call = int(getattr(node, "lineno", fn_node.lineno))
            el_call = int(getattr(node, "end_lineno", sl_call) or sl_call)
            w_sl = int(w_node.lineno)
            w_el = int(getattr(w_node, "end_lineno", w_sl) or w_sl)

            for wh in w_hits:
                if w_check_ref is not None:
                    verified_paths.append({
                        "pattern": "same_file_1hop_wrapper",
                        "matched_symbol": wh["matched_symbol"],
                        "module_hint": wh["module_hint"],
                        "callsite_ref": {"file_path": rel_path, "start_line": sl_call, "end_line": el_call, "file_sha256": fsha},
                        "wrapper_ref": {
                            "wrapper_name": w_name,
                            "file_path": rel_path,
                            "start_line": w_sl,
                            "end_line": w_el,
                            "inner_call_start_line": wh["callsite_ref"]["start_line"],
                            "file_sha256": fsha,
                        },
                        "definition_ref": wh["definition_ref"],
                        "check_ref": w_check_ref,
                    })
                else:
                    had_call_without_check = True

        # Deduplicate verified paths deterministically
        dedup_paths: list[dict[str, Any]] = []
        seen_p: set[tuple[str, str, int, str, int]] = set()
        for vp in verified_paths:
            pk = (
                vp["pattern"],
                vp["matched_symbol"],
                vp["callsite_ref"]["start_line"],
                vp["definition_ref"]["file_path"],
                vp["definition_ref"]["start_line"],
            )
            if pk not in seen_p:
                seen_p.add(pk)
                dedup_paths.append(vp)

        if dedup_paths:
            res_status = "verified"
            miss_cat = "matched"
            miss_reason = "none"
        elif had_call_without_check:
            res_status = "unknown"
            miss_cat = "insufficient_existing_evidence"
            miss_reason = "no_associated_check"
        elif unknown_reasons:
            res_status = "unknown"
            miss_cat = "parse_or_resolve_failed"
            miss_reason = sorted(set(unknown_reasons))[0]
        else:
            res_status = "unmatched"
            miss_cat = "truly_unmatched"
            miss_reason = "no_task_symbol_match"

        out_rows.append({
            "rule_version": ELIGIBILITY_EVIDENCE_VERSION,
            "model_profile": model_profile,
            "task_id": task_id,
            "base_sha": base_sha,
            "test_id": tid,
            "orig_target_call_match": orig_tcm,
            "supplement_verified": bool(dedup_paths),
            "resolution_status": res_status,
            "miss_category": miss_cat,
            "miss_reason": miss_reason,
            "verified_paths": dedup_paths[:8],
        })

    return out_rows
