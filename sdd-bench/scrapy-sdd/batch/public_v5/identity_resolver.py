"""Fine-grained AST + cross-file MRO test identity resolver for Native+Verify v5.

Repository-agnostic, stdlib-only. Classifies raw candidate strings into:
- VALID_SOURCE_TEST
- INHERITED_MRO_RESOLVED (maps SubFile::SubClass.test_x -> BaseFile::BaseClass.test_x)
- NON_TEST_SYMBOL (subtype: FIXTURE_NOT_TEST | HELPER_NOT_TEST | CLASS_NOT_METHOD)
- AMBIGUOUS_SOURCE_TEST
- UNRESOLVED_SYMBOL
- INVALID_TEST_PATH / MALFORMED_ID

Guarantees that every ID in `canonical_p0` passes `public_detect/contract.py` validation.
"""
from __future__ import annotations

import ast
from collections import Counter, deque
from pathlib import Path
import re
import sys
import tokenize
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_BENCH_ROOT = _THIS_DIR.parents[1]
_PUBLIC_DETECT = _BENCH_ROOT / "batch/public_detect"
_PUBLIC_FV = _BENCH_ROOT / "batch/public_fv"
for _p in (str(_THIS_DIR), str(_BENCH_ROOT), str(_PUBLIC_DETECT), str(_PUBLIC_FV)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import contract as pub_contract  # type: ignore
import repo_graph  # type: ignore

_PORTABLE_TEST_RE = re.compile(
    r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$",
    re.I,
)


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


def _decorator_leaf_names(decorator_list: list[ast.expr]) -> list[str]:
    names: list[str] = []
    for dec in decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        d_expr = _dotted_expr(target)
        if d_expr:
            names.append(d_expr.rsplit(".", 1)[-1])
    return names


def _extract_method_ast_profile(
    stmt: ast.FunctionDef | ast.AsyncFunctionDef,
    src_lines: list[str],
    file_imports: dict[str, str],
) -> dict[str, Any]:
    dec_leaves = _decorator_leaf_names(stmt.decorator_list)
    is_parametrized = "parametrize" in dec_leaves
    param_names: list[str] = []
    for dec in stmt.decorator_list:
        if isinstance(dec, ast.Call):
            d_leaf = _dotted_expr(dec.func).rsplit(".", 1)[-1]
            if d_leaf == "parametrize" and dec.args:
                first_arg = dec.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    param_names.extend(
                        [x.strip() for x in first_arg.value.split(",") if x.strip()]
                    )
                elif isinstance(first_arg, (ast.Tuple, ast.List)):
                    for elt in first_arg.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            param_names.append(elt.value.strip())

    calls: set[str] = set()
    dotted_calls: set[str] = set()
    local_imports: set[str] = set()
    patches: set[str] = set()
    raises_targets: set[str] = set()
    warns_targets: set[str] = set()
    has_assert = False

    for sub in ast.walk(stmt):
        if isinstance(sub, ast.Assert):
            has_assert = True
        elif isinstance(sub, ast.ImportFrom):
            mod = sub.module or ""
            for al in sub.names:
                local_imports.add(f"{mod}.{al.name}".strip("."))
        elif isinstance(sub, ast.Import):
            for al in sub.names:
                local_imports.add(al.name)
        elif isinstance(sub, ast.Call):
            fn_d = _dotted_expr(sub.func)
            if fn_d:
                leaf = fn_d.rsplit(".", 1)[-1]
                calls.add(leaf)
                dotted_calls.add(fn_d)
                head = fn_d.split(".", 1)[0]
                if head in file_imports:
                    rest = fn_d.split(".", 1)[1] if "." in fn_d else ""
                    resolved_call = f"{file_imports[head]}.{rest}".rstrip(".")
                    dotted_calls.add(resolved_call)
                if leaf in {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage"}:
                    if sub.args:
                        exc_d = _dotted_expr(sub.args[0])
                        if exc_d:
                            raises_targets.add(exc_d.rsplit(".", 1)[-1])
                    else:
                        raises_targets.add("Exception")
                if leaf in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                    if sub.args:
                        w_d = _dotted_expr(sub.args[0])
                        if w_d:
                            warns_targets.add(w_d.rsplit(".", 1)[-1])
                    else:
                        warns_targets.add("Warning")
            for tgt, _leaf in repo_graph._extract_intercept_from_call(sub):
                patches.add(tgt)

    start_ln = stmt.lineno
    end_ln = getattr(stmt, "end_lineno", None) or start_ln
    excerpt_end = min(end_ln, start_ln + 18)
    snippet = "\n".join(src_lines[start_ln - 1 : excerpt_end])

    return {
        "lineno": start_ln,
        "end_lineno": end_ln,
        "is_async": isinstance(stmt, ast.AsyncFunctionDef),
        "decorators": dec_leaves[:8],
        "is_parametrized": is_parametrized,
        "param_names": param_names[:10],
        "calls": sorted(calls)[:40],
        "dotted_calls": sorted(dotted_calls)[:40],
        "local_imports": sorted(local_imports)[:20],
        "patches": sorted(patches)[:20],
        "raises_targets": sorted(raises_targets)[:10],
        "warns_targets": sorted(warns_targets)[:10],
        "has_assert": has_assert,
        "snippet": snippet,
    }


def index_test_file_ast(repo_root: Path, rel_path: str) -> dict[str, Any]:
    """Parse a single test file and index valid test definitions, fixtures, helpers, and classes."""
    fpath = repo_root / rel_path
    try:
        with tokenize.open(fpath) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except (OSError, UnicodeError, SyntaxError) as exc:
        return {"ok": False, "error": str(exc)}

    src_lines = src.splitlines()
    file_imports: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            for al in node.names:
                if al.name != "*":
                    file_imports[al.asname or al.name] = f"{mod}.{al.name}".strip(".")
        elif isinstance(node, ast.Import):
            for al in node.names:
                file_imports[al.asname or al.name.split(".")[0]] = al.name

    test_counts: Counter[str] = Counter()
    test_profiles: dict[str, dict[str, Any]] = {}
    fixtures: set[str] = set()
    helpers: set[str] = set()
    classes: set[str] = set()

    def walk_body(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                q_cls = ".".join((*scope, node.name))
                classes.add(q_cls)
                walk_body(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q_fn = ".".join((*scope, node.name))
                decs = _decorator_leaf_names(node.decorator_list)
                is_fix = any(d in {"fixture", "fixturefunc"} for d in decs)
                if is_fix:
                    fixtures.add(q_fn)
                elif node.name.startswith("test"):
                    test_counts[q_fn] += 1
                    if test_counts[q_fn] == 1:
                        test_profiles[q_fn] = _extract_method_ast_profile(
                            node, src_lines, file_imports
                        )
                else:
                    helpers.add(q_fn)

    walk_body(tree.body)
    return {
        "ok": True,
        "file_imports": file_imports,
        "test_counts": test_counts,
        "test_profiles": test_profiles,
        "fixtures": fixtures,
        "helpers": helpers,
        "classes": classes,
    }


def _is_valid_test_relpath(repo_root: Path, rel_path: str) -> bool:
    if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
        return False
    if not _PORTABLE_TEST_RE.search(rel_path) or not rel_path.endswith(".py"):
        return False
    full = repo_root / rel_path
    try:
        if not full.is_file() or not full.resolve().is_relative_to(repo_root.resolve()):
            return False
    except (OSError, RuntimeError):
        return False
    for p in [full, *full.parents]:
        if p == repo_root:
            break
        if p.is_symlink():
            return False
    return True


def _resolve_mro_parent_test(
    repo_root: Path,
    graph: dict[str, Any],
    file_cache: dict[str, dict[str, Any]],
    sub_rel_path: str,
    sub_class_qual: str,
    method_name: str,
    *,
    max_hops: int = 5,
) -> str | None:
    """Traverse resolved_bases in MRO breadth-first order to locate inherited `def test_*`."""
    class_defs = graph.get("class_defs", {})
    start_key = f"{sub_rel_path}::{sub_class_qual}"
    if start_key not in class_defs:
        return None

    queue: deque[tuple[str, int]] = deque([(start_key, 0)])
    visited: set[str] = {start_key}
    while queue:
        cur_key, depth = queue.popleft()
        if depth >= max_hops:
            continue
        c_meta = class_defs.get(cur_key)
        if not c_meta:
            continue
        for base_key in c_meta.get("resolved_bases", []):
            if base_key in visited:
                continue
            visited.add(base_key)
            b_meta = class_defs.get(base_key)
            if not b_meta:
                continue
            b_file = b_meta["file"]
            b_qual = b_meta["qualname"]
            if b_file not in file_cache:
                file_cache[b_file] = index_test_file_ast(repo_root, b_file)
            f_idx = file_cache[b_file]
            cand_sym = f"{b_qual}.{method_name}"
            if f_idx.get("ok") and f_idx["test_counts"].get(cand_sym, 0) == 1:
                return f"{b_file}::{cand_sym}"
            queue.append((base_key, depth + 1))
    return None


def testcases_to_contract_draft(testcases: list[str]) -> dict[str, Any]:
    """Convert flat `path::QualSymbol` list into `testcase-v1` detection-draft payload."""
    grouped: dict[str, list[str]] = {}
    for tc in testcases:
        rel, sym = tc.split("::", 1)
        bucket = grouped.setdefault(rel, [])
        if sym not in bucket:
            bucket.append(sym)
    return {
        "candidates": [
            {
                "path": rel,
                "symbols": syms,
                "reason": "Selected existing source test methods requiring updates.",
            }
            for rel, syms in grouped.items()
        ],
    }


def resolve_test_identity_list(
    repo_root: Path,
    raw_testcases: list[str],
    *,
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Classify and canonicalize raw Native test IDs into a contract-valid `canonical_p0` list."""
    repo_root = repo_root.resolve()
    file_cache: dict[str, dict[str, Any]] = {}
    lazy_graph: dict[str, Any] | None = graph

    canonical_p0: list[str] = []
    canonical_seen: set[str] = set()
    profiles_by_id: dict[str, dict[str, Any]] = {}
    records: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()

    for raw_item in raw_testcases:
        item = str(raw_item).strip()
        if not item or "::" not in item:
            counts["MALFORMED_ID"] += 1
            records.append({"raw": raw_item, "status": "MALFORMED_ID", "canonical": None})
            continue

        rel_part, sym_part = item.split("::", 1)
        rel_clean = rel_part.strip().lstrip("./")
        sym_clean = sym_part.strip()
        if not sym_clean:
            counts["MALFORMED_ID"] += 1
            records.append({"raw": raw_item, "status": "MALFORMED_ID", "canonical": None})
            continue

        if not _is_valid_test_relpath(repo_root, rel_clean):
            counts["INVALID_TEST_PATH"] += 1
            records.append({"raw": raw_item, "status": "INVALID_TEST_PATH", "canonical": None})
            continue

        if rel_clean not in file_cache:
            file_cache[rel_clean] = index_test_file_ast(repo_root, rel_clean)
        f_idx = file_cache[rel_clean]
        if not f_idx.get("ok"):
            counts["SOURCE_UNREADABLE"] += 1
            records.append({"raw": raw_item, "status": "SOURCE_UNREADABLE", "canonical": None})
            continue

        t_cnt = f_idx["test_counts"].get(sym_clean, 0)
        if t_cnt == 1:
            cid = f"{rel_clean}::{sym_clean}"
            counts["VALID_SOURCE_TEST"] += 1
            records.append({"raw": raw_item, "status": "VALID_SOURCE_TEST", "canonical": cid})
            if cid not in canonical_seen:
                canonical_seen.add(cid)
                canonical_p0.append(cid)
                profiles_by_id[cid] = {
                    "file": rel_clean,
                    "symbol": sym_clean,
                    **f_idx["test_profiles"][sym_clean],
                }
            continue

        if t_cnt > 1:
            counts["AMBIGUOUS_SOURCE_TEST"] += 1
            records.append({"raw": raw_item, "status": "AMBIGUOUS_SOURCE_TEST", "canonical": None})
            continue

        if sym_clean in f_idx["fixtures"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({
                "raw": raw_item,
                "status": "NON_TEST_SYMBOL",
                "subtype": "FIXTURE_NOT_TEST",
                "canonical": None,
            })
            continue

        if sym_clean in f_idx["helpers"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({
                "raw": raw_item,
                "status": "NON_TEST_SYMBOL",
                "subtype": "HELPER_NOT_TEST",
                "canonical": None,
            })
            continue

        if sym_clean in f_idx["classes"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({
                "raw": raw_item,
                "status": "NON_TEST_SYMBOL",
                "subtype": "CLASS_NOT_METHOD",
                "canonical": None,
            })
            continue

        # Check cross-file MRO inheritance when sym_clean is `SubClass.test_method`
        if "." in sym_clean:
            cls_prefix, leaf_fn = sym_clean.rsplit(".", 1)
            if leaf_fn.startswith("test") and cls_prefix in f_idx["classes"]:
                if lazy_graph is None:
                    lazy_graph = repo_graph.build_or_load_repo_test_graph(repo_root)
                mro_cid = _resolve_mro_parent_test(
                    repo_root, lazy_graph, file_cache, rel_clean, cls_prefix, leaf_fn
                )
                if mro_cid is not None:
                    b_file, b_sym = mro_cid.split("::", 1)
                    counts["INHERITED_MRO_RESOLVED"] += 1
                    records.append({
                        "raw": raw_item,
                        "status": "INHERITED_MRO_RESOLVED",
                        "canonical": mro_cid,
                    })
                    if mro_cid not in canonical_seen:
                        canonical_seen.add(mro_cid)
                        canonical_p0.append(mro_cid)
                        profiles_by_id[mro_cid] = {
                            "file": b_file,
                            "symbol": b_sym,
                            **file_cache[b_file]["test_profiles"][b_sym],
                        }
                    continue

        counts["UNRESOLVED_SYMBOL"] += 1
        records.append({"raw": raw_item, "status": "UNRESOLVED_SYMBOL", "canonical": None})

    # Final safety verification against public_detect/contract.py
    draft = testcases_to_contract_draft(canonical_p0)
    verdict = pub_contract.validate(draft, repository=repo_root, protocol="testcase-v1")
    if not (verdict["structure_valid"] and verdict["identity_valid"]):
        # Filter out any residual contract edge case defensively
        bad_paths_or_syms: set[str] = set()
        for err in verdict.get("errors", []):
            fld = str(err.get("field", ""))
            m = re.match(r"candidates\[(\d+)\](?:\.symbols\[(\d+)\])?", fld)
            if m:
                c_idx = int(m.group(1))
                cand_obj = draft["candidates"][c_idx]
                if m.group(2) is not None:
                    s_idx = int(m.group(2))
                    bad_paths_or_syms.add(f"{cand_obj['path']}::{cand_obj['symbols'][s_idx]}")
                else:
                    for s in cand_obj["symbols"]:
                        bad_paths_or_syms.add(f"{cand_obj['path']}::{s}")
        canonical_p0 = [cid for cid in canonical_p0 if cid not in bad_paths_or_syms]
        for b_id in bad_paths_or_syms:
            profiles_by_id.pop(b_id, None)

    return {
        "raw_count": len(raw_testcases),
        "canonical_p0": canonical_p0,
        "profiles_by_id": profiles_by_id,
        "records": records,
        "counts_by_status": dict(counts),
    }
