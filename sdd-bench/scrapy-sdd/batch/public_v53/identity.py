"""Self-contained stdlib-only AST + cross-file MRO physical test identity resolver for `/run/v53-spec`.

Operates without any external package dependencies inside isolated Docker containers while
maintaining exact canonicalization parity with `public_v5/identity_resolver.py`.
"""
from __future__ import annotations

import ast
from collections import Counter, deque
from pathlib import Path
import re
import tokenize
from typing import Any

PORTABLE_TEST_RE = re.compile(
    r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$",
    re.IGNORECASE,
)


def dotted_expr(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return parts[-1] if parts else ""


def decorator_leaf_names(decorator_list: list[ast.expr]) -> list[str]:
    names: list[str] = []
    for dec in decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        d_expr = dotted_expr(target)
        if d_expr:
            names.append(d_expr.rsplit(".", 1)[-1])
    return names


def is_valid_test_relpath(repo_root: Path, rel_path: str) -> bool:
    if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
        return False
    if not PORTABLE_TEST_RE.search(rel_path) or not rel_path.endswith(".py"):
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


def index_single_test_file(repo_root: Path, rel_path: str) -> dict[str, Any]:
    fpath = repo_root / rel_path
    try:
        with tokenize.open(fpath) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except (OSError, UnicodeError, SyntaxError) as exc:
        return {"ok": False, "error": str(exc)}

    file_imports: dict[str, tuple[str, str, int]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            lvl = int(node.level or 0)
            for al in node.names:
                if al.name != "*":
                    file_imports[al.asname or al.name] = (mod, al.name, lvl)
        elif isinstance(node, ast.Import):
            for al in node.names:
                file_imports[al.asname or al.name.split(".")[0]] = (al.name, "", 0)

    test_counts: Counter[str] = Counter()
    fixtures: set[str] = set()
    helpers: set[str] = set()
    classes: dict[str, list[str]] = {}

    def walk_body(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                q_cls = ".".join((*scope, node.name))
                bases = [dotted_expr(b) for b in node.bases if dotted_expr(b)]
                classes[q_cls] = bases
                walk_body(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q_fn = ".".join((*scope, node.name))
                decs = decorator_leaf_names(node.decorator_list)
                if any(d in {"fixture", "fixturefunc"} for d in decs):
                    fixtures.add(q_fn)
                elif node.name.startswith("test"):
                    test_counts[q_fn] += 1
                else:
                    helpers.add(q_fn)

    walk_body(tree.body)
    return {
        "ok": True,
        "file_imports": file_imports,
        "test_counts": test_counts,
        "fixtures": fixtures,
        "helpers": helpers,
        "classes": classes,
    }


def _resolve_import_to_relpath(
    repo_root: Path,
    current_rel: str,
    mod: str,
    attr: str,
    level: int,
) -> tuple[str | None, str]:
    """Resolve an import `(mod, attr, level)` from `current_rel` to a repository `.py` file and class prefix."""
    cur_parts = list(Path(current_rel).parts[:-1])
    if level > 0:
        up = level - 1
        base_parts = cur_parts[: max(0, len(cur_parts) - up)] if up > 0 else cur_parts
        mod_parts = [p for p in mod.split(".") if p]
        target_parts = [*base_parts, *mod_parts]
    else:
        target_parts = [p for p in mod.split(".") if p]

    candidates: list[tuple[Path, str]] = []
    if target_parts:
        p_py = repo_root.joinpath(*target_parts).with_suffix(".py")
        p_init = repo_root.joinpath(*target_parts, "__init__.py")
        if attr:
            p_sub = repo_root.joinpath(*target_parts, attr).with_suffix(".py")
            candidates.append((p_sub, ""))
        candidates.append((p_py, attr))
        candidates.append((p_init, attr))
    elif attr:
        p_rel = repo_root.joinpath(*cur_parts, attr).with_suffix(".py")
        candidates.append((p_rel, ""))

    for cand_path, sym in candidates:
        try:
            if cand_path.is_file() and cand_path.resolve().is_relative_to(repo_root.resolve()):
                rel = cand_path.relative_to(repo_root).as_posix()
                return rel, sym
        except (OSError, ValueError):
            continue
    return None, attr


def _resolve_inherited_mro_test(
    repo_root: Path,
    file_cache: dict[str, dict[str, Any]],
    start_rel: str,
    start_cls: str,
    method_name: str,
    *,
    max_hops: int = 5,
) -> str | None:
    """Breadth-first MRO traversal across same-file and imported base classes."""
    queue: deque[tuple[str, str, int]] = deque([(start_rel, start_cls, 0)])
    visited: set[tuple[str, str]] = {(start_rel, start_cls)}
    global_cls_index: dict[str, list[tuple[str, str]]] | None = None

    while queue:
        cur_rel, cur_cls, depth = queue.popleft()
        if depth >= max_hops:
            continue
        if cur_rel not in file_cache:
            file_cache[cur_rel] = index_single_test_file(repo_root, cur_rel)
        f_idx = file_cache[cur_rel]
        if not f_idx.get("ok"):
            continue

        bases = f_idx["classes"].get(cur_cls) or []
        f_imps: dict[str, tuple[str, str, int]] = f_idx["file_imports"]

        for b_expr in bases:
            next_targets: list[tuple[str, str]] = []
            # 1. Same-file class
            if b_expr in f_idx["classes"]:
                next_targets.append((cur_rel, b_expr))
            else:
                head = b_expr.split(".", 1)[0]
                tail = b_expr.split(".", 1)[1] if "." in b_expr else ""
                if head in f_imps:
                    mod, attr, lvl = f_imps[head]
                    if tail and attr:
                        b_rel, _ = _resolve_import_to_relpath(repo_root, cur_rel, f"{mod}.{attr}".strip("."), tail, lvl)
                        b_cls = tail
                    elif tail:
                        b_rel, _ = _resolve_import_to_relpath(repo_root, cur_rel, mod, tail.split(".")[0], lvl)
                        b_cls = tail.split(".", 1)[-1] if b_rel and b_rel.endswith(f"{tail.split('.')[0]}.py") else tail
                    else:
                        b_rel, b_sym = _resolve_import_to_relpath(repo_root, cur_rel, mod, attr, lvl)
                        b_cls = b_sym or head
                    if b_rel:
                        next_targets.append((b_rel, b_cls))

                if not next_targets:
                    # Fallback: lazy scan of repository test classes for unique leaf match
                    if global_cls_index is None:
                        global_cls_index = {}
                        for py_p in repo_root.rglob("*.py"):
                            try:
                                rel_p = py_p.relative_to(repo_root).as_posix()
                            except ValueError:
                                continue
                            if not is_valid_test_relpath(repo_root, rel_p):
                                continue
                            if rel_p not in file_cache:
                                file_cache[rel_p] = index_single_test_file(repo_root, rel_p)
                            idx_p = file_cache[rel_p]
                            if idx_p.get("ok"):
                                for q_c in idx_p["classes"]:
                                    leaf_c = q_c.rsplit(".", 1)[-1]
                                    global_cls_index.setdefault(leaf_c, []).append((rel_p, q_c))
                    leaf_target = b_expr.rsplit(".", 1)[-1]
                    matches = global_cls_index.get(leaf_target) or []
                    if len(matches) == 1:
                        next_targets.append(matches[0])

            for b_rel, b_cls in next_targets:
                if (b_rel, b_cls) in visited:
                    continue
                visited.add((b_rel, b_cls))
                if b_rel not in file_cache:
                    file_cache[b_rel] = index_single_test_file(repo_root, b_rel)
                b_idx = file_cache[b_rel]
                if not b_idx.get("ok"):
                    continue
                cand_sym = f"{b_cls}.{method_name}"
                if b_idx["test_counts"].get(cand_sym, 0) == 1 and is_valid_test_relpath(repo_root, b_rel):
                    return f"{b_rel}::{cand_sym}"
                queue.append((b_rel, b_cls, depth + 1))

    return None


def resolve_test_identities(repo_root: Path, raw_testcases: list[str]) -> dict[str, Any]:
    """Canonicalize raw `path::Symbol` strings into verified physical test method IDs."""
    repo_root = repo_root.resolve()
    file_cache: dict[str, dict[str, Any]] = {}
    canonical_ids: list[str] = []
    seen: set[str] = set()
    records: list[dict[str, Any]] = []
    counts: Counter[str] = Counter()

    for raw_item in raw_testcases:
        item = str(raw_item).strip()
        # Strip accidental pytest `[param]` suffix if emitted by agent
        if "[" in item and item.endswith("]"):
            item = item.split("[", 1)[0].strip()
        if not item or "::" not in item:
            counts["MALFORMED_ID"] += 1
            records.append({"raw": raw_item, "status": "MALFORMED_ID", "canonical": None})
            continue

        rel_part, sym_part = item.split("::", 1)
        rel_clean = rel_part.strip().lstrip("./")
        sym_clean = sym_part.strip().replace("::", ".")
        if not sym_clean:
            counts["MALFORMED_ID"] += 1
            records.append({"raw": raw_item, "status": "MALFORMED_ID", "canonical": None})
            continue

        if not is_valid_test_relpath(repo_root, rel_clean):
            counts["INVALID_TEST_PATH"] += 1
            records.append({"raw": raw_item, "status": "INVALID_TEST_PATH", "canonical": None})
            continue

        if rel_clean not in file_cache:
            file_cache[rel_clean] = index_single_test_file(repo_root, rel_clean)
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
            if cid not in seen:
                seen.add(cid)
                canonical_ids.append(cid)
            continue

        if t_cnt > 1:
            counts["AMBIGUOUS_SOURCE_TEST"] += 1
            records.append({"raw": raw_item, "status": "AMBIGUOUS_SOURCE_TEST", "canonical": None})
            continue

        if sym_clean in f_idx["fixtures"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({"raw": raw_item, "status": "NON_TEST_SYMBOL", "subtype": "FIXTURE_NOT_TEST", "canonical": None})
            continue

        if sym_clean in f_idx["helpers"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({"raw": raw_item, "status": "NON_TEST_SYMBOL", "subtype": "HELPER_NOT_TEST", "canonical": None})
            continue

        if sym_clean in f_idx["classes"]:
            counts["NON_TEST_SYMBOL"] += 1
            records.append({"raw": raw_item, "status": "NON_TEST_SYMBOL", "subtype": "CLASS_NOT_METHOD", "canonical": None})
            continue

        if "." in sym_clean:
            cls_prefix, leaf_fn = sym_clean.rsplit(".", 1)
            if leaf_fn.startswith("test") and cls_prefix in f_idx["classes"]:
                mro_cid = _resolve_inherited_mro_test(repo_root, file_cache, rel_clean, cls_prefix, leaf_fn)
                if mro_cid is not None:
                    counts["INHERITED_MRO_RESOLVED"] += 1
                    records.append({"raw": raw_item, "status": "INHERITED_MRO_RESOLVED", "canonical": mro_cid})
                    if mro_cid not in seen:
                        seen.add(mro_cid)
                        canonical_ids.append(mro_cid)
                    continue

        counts["UNRESOLVED_SYMBOL"] += 1
        records.append({"raw": raw_item, "status": "UNRESOLVED_SYMBOL", "canonical": None})

    return {
        "raw_count": len(raw_testcases),
        "canonical_ids": canonical_ids,
        "records": records,
        "counts_by_status": dict(counts),
    }


def apply_delta_to_p0(
    *,
    repo_root: Path,
    canonical_p0: list[str],
    raw_add: list[str],
    raw_remove: list[str],
) -> dict[str, Any]:
    """Apply `P1 = (P0 U ValidAdd) \\ ValidRemove` with conflict cancellation."""
    p0_set = set(canonical_p0)
    res_add = resolve_test_identities(repo_root, raw_add) if raw_add else {"canonical_ids": [], "records": []}
    res_rem = resolve_test_identities(repo_root, raw_remove) if raw_remove else {"canonical_ids": [], "records": []}

    add_set = set(res_add["canonical_ids"])
    rem_candidates = set(raw_remove) | set(res_rem["canonical_ids"])
    conflicts = sorted(add_set & rem_candidates)

    valid_add = sorted((add_set - set(conflicts)) - p0_set)
    valid_remove = sorted((rem_candidates - set(conflicts)) & p0_set)
    dropped_invalid_add = [
        r["raw"]
        for r in res_add["records"]
        if r["status"] not in {"VALID_SOURCE_TEST", "INHERITED_MRO_RESOLVED"}
    ]
    p1 = sorted((p0_set | set(valid_add)) - set(valid_remove))
    return {
        "p1": p1,
        "valid_add": valid_add,
        "valid_remove": valid_remove,
        "conflict_canceled": conflicts,
        "dropped_invalid_add": dropped_invalid_add,
    }
