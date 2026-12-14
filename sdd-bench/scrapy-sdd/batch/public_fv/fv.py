#!/usr/bin/env python3
"""Read-only, offline, repo-agnostic formal verification CLI (public-fv-v2).

Design constraints aligned with NLPU public_detect & ti_toolkit:
- Repository-agnostic: zero repo-specific business rules or single-repo config assumptions.
- Never modifies --repository (/workspace); all temp files & caches live under /tmp.
- Never runs tests, installs packages, or reads host labels/diffs/context.
- Respects SDD_AGENT_NO_TESTS=1 (never imports pytest/unittest/pip/tox).
- Strict timeout, UTF-8 byte cap, and offset pagination to protect 100k rollout budgets.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import configparser
import fnmatch
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import time
import tokenize
import tomllib
from typing import Any

if __package__:
    from . import clause_card_v46, repo_graph
else:
    import clause_card_v46  # type: ignore[no-redef]
    import repo_graph  # type: ignore[no-redef]

sys.dont_write_bytecode = True

FV_VERSION = "public-fv-v4.6"
DEFAULT_MAX_BYTES = 6000
MAX_BYTES_CEILING = 12000
MIN_MAX_BYTES = 1024
DEFAULT_RUNTIME_DIR = "/run/fv-runtime"


def version() -> dict[str, str]:
    return {
        "version": FV_VERSION,
        "implementation_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }


def _attach_runtime(runtime_dir: str | None) -> str | None:
    candidate = runtime_dir or os.environ.get("FV_RUNTIME_DIR") or DEFAULT_RUNTIME_DIR
    if candidate and Path(candidate).is_dir():
        resolved = str(Path(candidate).resolve())
        if resolved not in sys.path:
            sys.path.insert(0, resolved)
        return resolved
    return None


def _json_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def _fit_slice(
    base_payload: dict[str, Any],
    key: str,
    full_slice: list[Any],
    cap: int,
    *,
    offset: int,
    total: int,
    pagination_target: dict[str, Any],
) -> tuple[list[Any], dict[str, Any]]:
    def build_meta(count: int) -> dict[str, Any]:
        next_off = offset + count
        has_more = next_off < total
        return {
            "offset": offset,
            "returned": count,
            "total": total,
            "next_offset": next_off if has_more else None,
            "has_more": has_more,
        }

    lo, hi, best = 0, len(full_slice), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        base_payload[key] = full_slice[:mid]
        pagination_target[key] = build_meta(mid)
        if _json_bytes(base_payload) <= cap:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    chosen = full_slice[:best]
    meta = build_meta(best)
    base_payload[key] = chosen
    pagination_target[key] = meta
    return chosen, meta


def _emit_paginated(
    payload: dict[str, Any],
    sections: list[tuple[str, list[Any], int, int]],
    max_bytes: int,
) -> None:
    cap = max(MIN_MAX_BYTES, min(max_bytes, MAX_BYTES_CEILING))
    out = dict(payload)
    pagination: dict[str, Any] = {}
    out["pagination"] = pagination
    # Reserve worst-case metadata length BEFORE binary search ("false" is 1 byte longer than "true").
    out["truncated"] = False
    out["max_bytes"] = cap

    for key, _items, offset, total in sections:
        out[key] = []
        pagination[key] = {
            "offset": offset,
            "returned": 0,
            "total": total,
            "next_offset": offset if offset < total else None,
            "has_more": offset < total,
        }

    if _json_bytes(out) > cap and "by_file" in out:
        out.pop("by_file", None)

    any_truncated = False
    for key, items, offset, total in sections:
        chosen, meta = _fit_slice(out, key, items, cap, offset=offset, total=total, pagination_target=pagination)
        if len(chosen) < len(items) or meta["has_more"]:
            any_truncated = True

    out["truncated"] = any_truncated
    raw = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > cap:
        fallback = {
            "version": FV_VERSION,
            "ok": payload.get("ok", True),
            "truncated": True,
            "max_bytes": cap,
            "error": "OUTPUT_EXCEEDED_CAP",
            "summary": payload.get("summary", {}),
            "pagination": pagination,
        }
        raw = json.dumps(fallback, ensure_ascii=False, separators=(",", ":"))
    print(raw)


def _emit_simple(payload: dict[str, Any], max_bytes: int) -> None:
    cap = max(MIN_MAX_BYTES, min(max_bytes, MAX_BYTES_CEILING))
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > cap:
        payload = {
            "version": FV_VERSION,
            "ok": payload.get("ok", False),
            "truncated": True,
            "max_bytes": cap,
            "error": str(payload.get("error", "OUTPUT_EXCEEDED_CAP"))[:300],
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    print(raw)


def collect_test_defs(repo_root: Path, rel_path: str) -> list[dict[str, Any]]:
    """Collect exact source test defs matching public_detect/contract.py identity rules."""
    abs_path = repo_root / rel_path
    try:
        with tokenize.open(abs_path) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except (OSError, UnicodeError, SyntaxError):
        return []

    found: list[dict[str, Any]] = []

    def walk(body: list[ast.stmt], scope: tuple[str, ...] = (), bases: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                cls_bases = tuple(
                    b_name
                    for b in node.bases
                    for b_name in [ast.unparse(b).split(".")[-1]]
                    if b_name and b_name != "object"
                )
                walk(node.body, (*scope, node.name), cls_bases)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decorators = [
                    ast.unparse(d.func if isinstance(d, ast.Call) else d).split(".")[-1]
                    for d in node.decorator_list
                ]
                if node.name.startswith("test") and not any(d in {"fixture", "fixturefunc"} for d in decorators):
                    symbol = ".".join((*scope, node.name))
                    is_typed = node.returns is not None or any(
                        a.annotation is not None
                        for a in (
                            list(node.args.posonlyargs)
                            + list(node.args.args)
                            + list(node.args.kwonlyargs)
                            + ([node.args.vararg] if node.args.vararg else [])
                            + ([node.args.kwarg] if node.args.kwarg else [])
                        )
                    )
                    calls: set[str] = set()
                    has_unconstrained_mock = False
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            fn_name = None
                            if isinstance(sub.func, ast.Name):
                                fn_name = sub.func.id
                            elif isinstance(sub.func, ast.Attribute):
                                fn_name = sub.func.attr
                            if fn_name:
                                calls.add(fn_name)
                                if fn_name in {"Mock", "MagicMock", "AsyncMock"}:
                                    kw_names = {kw.arg for kw in sub.keywords if kw.arg}
                                    if not (kw_names & {"spec", "spec_set"}):
                                        has_unconstrained_mock = True
                    found.append(
                        {
                            "id": f"{rel_path}::{symbol}",
                            "path": rel_path,
                            "symbol": symbol,
                            "lineno": node.lineno,
                            "end_lineno": node.end_lineno or node.lineno,
                            "is_typed": is_typed,
                            "has_unconstrained_mock": has_unconstrained_mock,
                            "owner_bases": list(bases),
                            "decorators": decorators,
                            "calls": sorted(calls),
                        }
                    )

    walk(tree.body)
    return found


_PORTABLE_TEST_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$", re.I)
_EXCLUDED_SCAN_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", "node_modules", ".tox", "build", "dist", "test-intentions", "openspec"})


def iter_test_files(repo_root: Path, prefixes: list[str] | None = None) -> list[str]:
    files: set[str] = set()
    for path in sorted(repo_root.rglob("*.py")):
        if path.is_symlink():
            continue
        rel_parts = path.relative_to(repo_root).parts
        if any(part in _EXCLUDED_SCAN_DIRS for part in rel_parts):
            continue
        rel = path.relative_to(repo_root).as_posix()
        if not (rel_parts[0] in {"tests", "test", "testing"} or bool(_PORTABLE_TEST_RE.search(rel))):
            continue
        if prefixes and not any(
            rel == p or rel.startswith(p.rstrip("/") + "/") or fnmatch.fnmatch(rel, p) for p in prefixes
        ):
            continue
        files.add(rel)
    return sorted(files)


def path_to_module(rel_path: str) -> str:
    mod = rel_path[:-3].replace("/", ".") if rel_path.endswith(".py") else rel_path.replace("/", ".")
    if mod.endswith(".__init__"):
        mod = mod[:-9]
    return mod


def resolve_mypy_modules_to_paths(repo_root: Path, module_patterns: list[str]) -> list[str]:
    matched: set[str] = set()
    all_tests = iter_test_files(repo_root)
    for rel in all_tests:
        mod = path_to_module(rel)
        for pat in module_patterns:
            base_pat = pat[:-2] if pat.endswith(".*") else pat
            if mod == base_pat or mod.startswith(base_pat + ".") or fnmatch.fnmatch(mod, pat):
                matched.add(rel)
    return sorted(matched)


def extract_pyproject_mypy_untyped_modules(repo_root: Path, module_prefix: str = "tests.") -> list[str]:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        return []
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    overrides = data.get("tool", {}).get("mypy", {}).get("overrides", [])
    modules: list[str] = []
    for block in overrides:
        if block.get("check_untyped_defs") is False:
            raw_mods = block.get("module", [])
            if isinstance(raw_mods, str):
                raw_mods = [raw_mods]
            for m in raw_mods:
                if not module_prefix or m.startswith(module_prefix):
                    modules.append(m)
    return modules


# ----------------------------- Subcommand 1: selftest -----------------------------
def cmd_selftest(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    rt = _attach_runtime(args.runtime)
    result: dict[str, Any] = {
        "version": FV_VERSION,
        "ok": True,
        "python": sys.version.split()[0],
        "runtime_attached": rt,
        "sdd_agent_no_tests": os.environ.get("SDD_AGENT_NO_TESTS"),
        "checks": {},
    }

    if os.environ.get("SDD_AGENT_NO_TESTS") == "1":
        try:
            __import__("pytest")
            result["checks"]["no_tests_policy"] = {"ok": False, "detail": "pytest import unexpectedly succeeded"}
            result["ok"] = False
        except RuntimeError as exc:
            result["checks"]["no_tests_policy"] = {"ok": True, "detail": str(exc)}
    else:
        result["checks"]["no_tests_policy"] = {"ok": True, "detail": "host mode (SDD_AGENT_NO_TESTS!=1)"}

    try:
        import z3

        x = z3.Int("x")
        s1 = z3.Solver()
        s1.add(x > 0, x < 2)
        r1 = str(s1.check())
        model_x = s1.model()[x].as_long() if r1 == "sat" else None
        s2 = z3.Solver()
        s2.add(x > 5, x < 3)
        r2 = str(s2.check())
        ok_z3 = r1 == "sat" and model_x == 1 and r2 == "unsat"
        result["checks"]["z3"] = {
            "ok": ok_z3,
            "version": z3.get_version_string(),
            "sat_witness": model_x,
            "unsat_check": r2,
        }
        if not ok_z3:
            result["ok"] = False
    except Exception as exc:
        result["checks"]["z3"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["ok"] = False

    try:
        import mypy.version
        from mypy import api as mypy_api

        with tempfile.TemporaryDirectory(prefix="fv-selftest-", dir="/tmp") as td:
            sample = Path(td) / "sample.py"
            sample.write_text("def f(x: int) -> int:\n    return x + 'a'\n", encoding="utf-8")
            selftest_cfg = Path(td) / "selftest.ini"
            selftest_cfg.write_text("[mypy]\n", encoding="utf-8")
            stdout, stderr, rc = mypy_api.run(
                [
                    "--config-file",
                    str(selftest_cfg),
                    "--cache-dir",
                    str(Path(td) / "cache"),
                    "--no-color-output",
                    "--show-error-codes",
                    "--no-error-summary",
                    str(sample),
                ]
            )
        ok_mypy = rc == 1 and "operator" in stdout
        result["checks"]["mypy"] = {
            "ok": ok_mypy,
            "version": mypy.version.__version__,
            "rc": rc,
            "sample_diag": stdout.strip()[:200],
            "stderr": stderr.strip()[:200],
        }
        if not ok_mypy:
            result["ok"] = False
    except Exception as exc:
        result["checks"]["mypy"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        result["ok"] = False

    result["elapsed_ms"] = round((time.monotonic() - t0) * 1000, 1)
    _emit_simple(result, args.max_bytes)
    return 0 if result["ok"] else 1


# ----------------------------- Subcommand 2: ast-scope -----------------------------
def cmd_ast_scope(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    modules: list[str] = []
    if args.from_pyproject_untyped:
        modules = extract_pyproject_mypy_untyped_modules(repo, args.module_prefix)
        files = resolve_mypy_modules_to_paths(repo, modules)
    elif args.modules:
        modules = [m.strip() for m in args.modules.split(",") if m.strip()]
        files = resolve_mypy_modules_to_paths(repo, modules)
    elif args.paths:
        files = iter_test_files(repo, [p.strip() for p in args.paths.split(",") if p.strip()])
    else:
        files = iter_test_files(repo)

    defs_by_file: dict[str, list[dict[str, Any]]] = {rel: collect_test_defs(repo, rel) for rel in files}
    all_defs = [d for rel in files for d in defs_by_file[rel]]

    if args.summarize_by_file:
        profiles: list[dict[str, Any]] = []
        total_typed = 0
        for rel in files:
            fdefs = defs_by_file[rel]
            if not fdefs:
                continue
            n_tot = len(fdefs)
            n_typ = sum(1 for d in fdefs if d["is_typed"])
            total_typed += n_typ
            bases = sorted({b for d in fdefs for b in d["owner_bases"]})
            decs = Counter(dec for d in fdefs for dec in d["decorators"])
            profiles.append(
                {
                    "path": rel,
                    "tests_total": n_tot,
                    "typed_count": n_typ,
                    "untyped_count": n_tot - n_typ,
                    "typed_ratio": round(n_typ / n_tot, 3),
                    "base_classes": bases[:6],
                    "top_decorators": [k for k, _ in decs.most_common(4)],
                }
            )
        offset = max(0, args.offset)
        sliced = profiles[offset : offset + args.limit] if args.limit is not None else profiles[offset:]
        payload = {
            "version": FV_VERSION,
            "ok": True,
            "mode": "summarize_by_file",
            "summary": {
                "scoped_files": len(files),
                "files_with_tests": len(profiles),
                "scoped_tests": len(all_defs),
                "overall_typed_count": total_typed,
                "overall_typed_ratio": round(total_typed / len(all_defs), 3) if all_defs else 0.0,
            },
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
        _emit_paginated(payload, [("file_profiles", sliced, offset, len(profiles))], args.max_bytes)
        return 0

    matched: list[dict[str, Any]] = []
    call_filter = {c.strip() for c in (args.calls or "").split(",") if c.strip()}
    dec_filter = {d.strip() for d in (args.decorator or "").split(",") if d.strip()}
    try:
        name_re = re.compile(args.name_regex) if args.name_regex else None
    except re.error as exc:
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"INVALID_REGEX: {exc}"}, args.max_bytes)
        return 1

    for item in all_defs:
        if args.only_untyped and item["is_typed"]:
            continue
        if args.only_unconstrained_mocks and not item["has_unconstrained_mock"]:
            continue
        if call_filter and not (call_filter & set(item["calls"])):
            continue
        if dec_filter and not (dec_filter & set(item["decorators"])):
            continue
        if name_re and not name_re.search(item["id"]):
            continue
        entry: dict[str, Any] = {
            "id": item["id"],
            "lines": f"{item['lineno']}-{item['end_lineno']}",
            "is_typed": item["is_typed"],
        }
        if item["has_unconstrained_mock"]:
            entry["unconstrained_mock"] = True
        if item["owner_bases"]:
            entry["owner_bases"] = item["owner_bases"]
        matched.append(entry)

    offset = max(0, args.offset)
    sliced = matched[offset : offset + args.limit] if args.limit is not None else matched[offset:]
    by_file = Counter(m["id"].split("::", 1)[0] for m in matched)

    payload = {
        "version": FV_VERSION,
        "ok": True,
        "summary": {
            "scoped_files": len(files),
            "scoped_tests": len(all_defs),
            "matched_tests": len(matched),
            "files_with_matches": len(by_file),
        },
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    if offset == 0:
        payload["summary"]["modules_resolved"] = modules
        payload["by_file"] = dict(sorted(by_file.items()))

    _emit_paginated(payload, [("items", sliced, offset, len(matched))], args.max_bytes)
    return 0


# ----------------------------- Subcommand 3: mypy-diff -----------------------------
DIAG_RE = re.compile(r"^(.+?):(\d+)(?::\d+)?:\s+(error|note):\s+(.*?)(?:\s+\[([a-z0-9-]+)\])?$")


def _parse_module_settings(raw: str | None) -> dict[str, str]:
    if not raw:
        return {}
    out: dict[str, str] = {}
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair:
            continue
        if "=" not in pair:
            raise ValueError(f"Expected KEY=VALUE in --override-module-setting, got: {pair!r}")
        k, v = pair.split("=", 1)
        k, v = k.strip(), v.strip()
        low = v.lower()
        out[k] = "True" if low == "true" else "False" if low == "false" else v
    return out


def _fmt_ini_val(val: Any) -> str:
    if isinstance(val, bool):
        return "True" if val else "False"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val)
    return str(val)


def _build_temp_mypy_config(
    repo: Path,
    td: Path,
    *,
    enable_untyped_modules: list[str],
    module_settings: dict[str, str],
    target_modules: list[str],
    extra_ini: str | None,
) -> Path | None:
    """Build a read-only-safe mypy config under /tmp, or return None to use native repo config."""
    if extra_ini:
        cfg = td / "mypy_override.ini"
        cfg.write_text(extra_ini, encoding="utf-8")
        return cfg

    # If no per-module config overrides requested, let mypy natively discover repo's own config!
    if not enable_untyped_modules and not module_settings:
        return None

    pyproject = repo / "pyproject.toml"
    mypy_ini = repo / "mypy.ini"
    dot_mypy_ini = repo / ".mypy.ini"
    setup_cfg = repo / "setup.cfg"

    lines: list[str] = []
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        mypy_cfg = data.get("tool", {}).get("mypy")
        if mypy_cfg is not None:
            lines.append("[mypy]")
            for k, v in mypy_cfg.items():
                if k == "overrides":
                    continue
                lines.append(f"{k} = {_fmt_ini_val(v)}")
            target_set = set(enable_untyped_modules)
            for ov in mypy_cfg.get("overrides", []):
                mods = ov.get("module", [])
                if isinstance(mods, str):
                    mods = [mods]
                if target_set and ov.get("check_untyped_defs") is False:
                    remaining = [m for m in mods if m not in target_set]
                    flipped = [m for m in mods if m in target_set]
                    if remaining:
                        lines.append(f"\n[mypy-{','.join(remaining)}]")
                        for ok_k, ok_v in ov.items():
                            if ok_k != "module":
                                lines.append(f"{ok_k} = {_fmt_ini_val(ok_v)}")
                    if flipped:
                        lines.append(f"\n[mypy-{','.join(flipped)}]")
                        for ok_k, ok_v in ov.items():
                            if ok_k != "module":
                                val = True if ok_k == "check_untyped_defs" else ok_v
                                lines.append(f"{ok_k} = {_fmt_ini_val(val)}")
                else:
                    lines.append(f"\n[mypy-{','.join(mods)}]")
                    for ok_k, ok_v in ov.items():
                        if ok_k != "module":
                            lines.append(f"{ok_k} = {_fmt_ini_val(ok_v)}")

    if not lines:
        for ini_candidate in (mypy_ini, dot_mypy_ini, setup_cfg):
            if ini_candidate.is_file():
                cp = configparser.ConfigParser()
                try:
                    cp.read(ini_candidate, encoding="utf-8")
                except configparser.Error:
                    continue
                if any(sec == "mypy" or sec.startswith("mypy-") for sec in cp.sections()):
                    lines.append(ini_candidate.read_text(encoding="utf-8"))
                    break

    if not lines:
        lines.append("[mypy]")

    # Append explicit per-module overrides last (highest precedence in mypy .ini format).
    if module_settings and target_modules:
        unique_mods = sorted(set(target_modules))
        lines.append(f"\n[mypy-{','.join(unique_mods)}]")
        for k, v in module_settings.items():
            lines.append(f"{k} = {v}")

    cfg = td / "mypy_effective.ini"
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


def cmd_mypy_diff(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    rt = _attach_runtime(args.runtime)
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    try:
        module_settings = _parse_module_settings(args.override_module_setting)
    except ValueError as exc:
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"INVALID_MODULE_SETTING: {exc}"}, args.max_bytes)
        return 1

    enable_mods: list[str] = []
    if args.flip_pyproject_untyped:
        enable_mods = extract_pyproject_mypy_untyped_modules(repo, args.module_prefix)
    elif args.enable_untyped_modules:
        enable_mods = [m.strip() for m in args.enable_untyped_modules.split(",") if m.strip()]

    explicit_mods = [m.strip() for m in (args.modules or "").split(",") if m.strip()]

    if args.paths:
        target_files = iter_test_files(repo, [p.strip() for p in args.paths.split(",") if p.strip()])
    elif explicit_mods:
        target_files = resolve_mypy_modules_to_paths(repo, explicit_mods)
    elif enable_mods:
        target_files = resolve_mypy_modules_to_paths(repo, enable_mods)
    else:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": "MISSING_SCOPE: specify --paths, --modules, --enable-untyped-modules, or --flip-pyproject-untyped",
            },
            args.max_bytes,
        )
        return 1

    if not target_files:
        payload = {
            "version": FV_VERSION,
            "ok": True,
            "summary": {
                "target_files": 0,
                "total_errors": 0,
                "direct_test_error_count": 0,
                "helper_call_only_test_count": 0,
                "non_test_error_count": 0,
            },
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
        _emit_paginated(payload, [("direct_test_errors", [], 0, 0)], args.max_bytes)
        return 0

    if args.config_file and not Path(args.config_file).is_file():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"CONFIG_NOT_FOUND: {args.config_file}"}, args.max_bytes)
        return 1

    target_modules = explicit_mods or [path_to_module(rel) for rel in target_files]
    extra_mypy_args = list(args.mypy_arg or [])

    cache_key = hashlib.sha256(
        json.dumps(
            {
                "repo": str(repo),
                "files": target_files,
                "mods": enable_mods,
                "mod_settings": module_settings,
                "mypy_args": extra_mypy_args,
                "config": args.config_file,
                "stub_dir": args.stub_dir,
                "ignore_missing": args.ignore_missing_imports,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:16]
    cache_dir = Path("/tmp/fv-mypy-cache") / cache_key
    cache_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="fv-mypy-cfg-", dir="/tmp") as td_str:
        td = Path(td_str)
        extra_ini = Path(args.config_file).read_text(encoding="utf-8") if args.config_file else None
        cfg_path = _build_temp_mypy_config(
            repo,
            td,
            enable_untyped_modules=enable_mods,
            module_settings=module_settings,
            target_modules=target_modules,
            extra_ini=extra_ini,
        )

        cmd = [
            sys.executable,
            "-m",
            "mypy",
            "--cache-dir",
            str(cache_dir),
            "--show-error-codes",
            "--no-color-output",
            "--no-error-summary",
            "--explicit-package-bases",
        ]
        if cfg_path is not None:
            cmd.extend(["--config-file", str(cfg_path)])
        if args.ignore_missing_imports:
            cmd.append("--ignore-missing-imports")
        cmd.extend(extra_mypy_args)
        cmd.extend(target_files)

        env = os.environ.copy()
        pythonpaths = [str(repo)]
        if rt:
            pythonpaths.insert(0, rt)
        if env.get("PYTHONPATH"):
            pythonpaths.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(pythonpaths)

        mypypaths = [str(repo)]
        if args.stub_dir:
            mypypaths.insert(0, str(Path(args.stub_dir).resolve()))
        env["MYPYPATH"] = os.pathsep.join(mypypaths)

        stripped_plugins = False
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=args.timeout,
            )
            if proc.returncode == 2 and "Error importing plugin" in (proc.stderr + proc.stdout) and not args.config_file:
                fallback_cfg = td / "mypy_no_plugins.ini"
                fallback_lines = ["[mypy]", "ignore_missing_imports = True"]
                if module_settings and target_modules:
                    fallback_lines.append(f"\n[mypy-{','.join(sorted(set(target_modules)))}]")
                    for k, v in module_settings.items():
                        fallback_lines.append(f"{k} = {v}")
                fallback_cfg.write_text("\n".join(fallback_lines) + "\n", encoding="utf-8")
                retry_cmd = [c for c in cmd if c != str(cfg_path)] if cfg_path is not None else list(cmd)
                if "--config-file" in retry_cmd:
                    idx_cfg = retry_cmd.index("--config-file")
                    retry_cmd.pop(idx_cfg)
                idx_target = retry_cmd.index(target_files[0])
                retry_cmd[idx_target:idx_target] = ["--config-file", str(fallback_cfg)]
                proc = subprocess.run(
                    retry_cmd,
                    cwd=str(repo),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=args.timeout,
                )
                stripped_plugins = True
        except subprocess.TimeoutExpired:
            _emit_simple({"version": FV_VERSION, "ok": False, "error": f"MYPY_TIMEOUT_{args.timeout}s"}, args.max_bytes)
            return 1

    if proc.returncode not in (0, 1):
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": f"MYPY_CRASH_RC_{proc.returncode}",
                "stderr": proc.stderr.strip()[:400],
                "stdout": proc.stdout.strip()[:400],
            },
            args.max_bytes,
        )
        return 1

    defs_by_file: dict[str, list[dict[str, Any]]] = {rel: collect_test_defs(repo, rel) for rel in target_files}
    def_by_id: dict[str, dict[str, Any]] = {d["id"]: d for dlist in defs_by_file.values() for d in dlist}
    per_test: dict[str, list[dict[str, Any]]] = defaultdict(list)
    non_test_errors: list[dict[str, Any]] = []
    code_counts: Counter[str] = Counter()

    for line in proc.stdout.splitlines():
        m = DIAG_RE.match(line.strip())
        if not m:
            continue
        rel_f, lineno_s, severity, msg, code = m.groups()
        if severity != "error":
            continue
        lineno = int(lineno_s)
        code = code or "unknown"
        code_counts[code] += 1
        rel_norm = PurePosixPath(rel_f.replace("\\", "/")).as_posix()
        if rel_norm not in defs_by_file and (repo / rel_norm).is_file():
            defs_by_file[rel_norm] = collect_test_defs(repo, rel_norm)
            for d in defs_by_file[rel_norm]:
                def_by_id[d["id"]] = d

        owner = None
        for d in defs_by_file.get(rel_norm, []):
            if d["lineno"] <= lineno <= d["end_lineno"]:
                owner = d["id"]
                break
        if owner:
            per_test[owner].append({"line": lineno, "code": code, "msg": msg[:140]})
        else:
            non_test_errors.append({"file": rel_norm, "line": lineno, "code": code, "msg": msg[:120]})

    direct_tests: list[dict[str, Any]] = []
    helper_only_tests: list[dict[str, Any]] = []
    for tid in sorted(per_test):
        errs = per_test[tid]
        codes = sorted({e["code"] for e in errs})
        entry: dict[str, Any] = {
            "id": tid,
            "error_count": len(errs),
            "codes": codes,
            "sample": f"L{errs[0]['line']} [{errs[0]['code']}] {errs[0]['msg']}",
        }
        bases = def_by_id.get(tid, {}).get("owner_bases") or []
        if bases:
            entry["owner_bases"] = bases
        if set(codes) == {"no-untyped-call"}:
            helper_only_tests.append(entry)
        else:
            direct_tests.append(entry)

    offset = max(0, args.offset)
    lim = args.limit

    def slice_list(lst: list[Any], off: int) -> list[Any]:
        return lst[off : off + lim] if lim is not None else lst[off:]

    section = args.section
    if section == "direct":
        sections = [("direct_test_errors", slice_list(direct_tests, offset), offset, len(direct_tests))]
    elif section == "helper":
        sections = [("helper_call_only_tests", slice_list(helper_only_tests, offset), offset, len(helper_only_tests))]
    elif section == "non_test":
        sections = [("non_test_errors", slice_list(non_test_errors, offset), offset, len(non_test_errors))]
    else:
        sections = [
            ("direct_test_errors", slice_list(direct_tests, offset), offset, len(direct_tests)),
            ("helper_call_only_tests", helper_only_tests if offset == 0 else [], 0, len(helper_only_tests)),
            ("non_test_errors", non_test_errors if offset == 0 else [], 0, len(non_test_errors)),
        ]

    payload = {
        "version": FV_VERSION,
        "ok": True,
        "section": section,
        "summary": {
            "target_files": len(target_files),
            "total_errors": sum(code_counts.values()),
            "direct_test_error_count": len(direct_tests),
            "helper_call_only_test_count": len(helper_only_tests),
            "non_test_error_count": len(non_test_errors),
            "top_error_codes": dict(code_counts.most_common(8)),
            "guidance": "Use --section direct|helper|non_test --offset N to page remaining entries.",
        },
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    _emit_paginated(payload, sections, args.max_bytes)
    return 0


# ----------------------------- Subcommand 4: z3-verify -----------------------------
class _SpecTimeout(Exception):
    pass


def _validate_test_id(repo: Path, test_id: str, cache: dict[str, set[str]]) -> bool:
    if "::" not in test_id:
        return False
    rel, _ = test_id.split("::", 1)
    if rel not in cache:
        cache[rel] = {d["id"] for d in collect_test_defs(repo, rel)}
    return test_id in cache[rel]


def _canon(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _build_spec_from_json(doc: dict[str, Any], z3: Any) -> dict[str, Any]:
    """Compile a compact declarative Partial Contract JSON into Z3 dual-bound checks."""
    changed_raw = doc.get("changed_cases", doc.get("changed_values"))
    frame_raw = doc.get("frame_cases", doc.get("frame_values"))
    old_map_raw = doc.get("old_behavior", doc.get("old_output"))
    new_map_raw = doc.get("new_behavior", doc.get("new_output"))
    tests_raw = doc.get("tests")

    if not isinstance(changed_raw, list) or not changed_raw:
        raise ValueError("JSON_SPEC_MISSING_CHANGED_CASES: provide non-empty 'changed_cases' list")
    if not isinstance(frame_raw, list) or not frame_raw:
        raise ValueError("JSON_SPEC_MISSING_FRAME_CASES: provide at least 1 unchanged 'frame_cases' item to guard against over-constraining")
    if not isinstance(old_map_raw, dict) or not isinstance(new_map_raw, dict):
        raise ValueError("JSON_SPEC_MISSING_BEHAVIOR_MAPS: provide 'old_behavior' and 'new_behavior' dicts")
    if not isinstance(tests_raw, list):
        raise ValueError("JSON_SPEC_MISSING_TESTS: provide 'tests' list")

    changed_keys = [_canon(x) for x in changed_raw]
    frame_keys = [_canon(x) for x in frame_raw]

    def norm_map(m: dict[Any, Any], label: str) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for k, v in m.items():
            ck = k if isinstance(k, str) and k in set(changed_keys + frame_keys) else _canon(k)
            # Also match bare string keys when changed_cases contains strings (e.g. "datetime" -> '"datetime"')
            if ck not in set(changed_keys + frame_keys) and isinstance(k, str):
                ck_quoted = _canon(k)
                if ck_quoted in set(changed_keys + frame_keys):
                    ck = ck_quoted
            if isinstance(v, dict) and "one_of" in v and isinstance(v["one_of"], list):
                vals = [_canon(item) for item in v["one_of"]]
            else:
                vals = [_canon(v)]
            if not vals:
                raise ValueError(f"{label} empty value list for {k!r}")
            out[ck] = vals
        return out

    old_map = norm_map(old_map_raw, "old_behavior")
    new_map = norm_map(new_map_raw, "new_behavior")

    all_cases: list[str] = []
    for ck in changed_keys + frame_keys + list(old_map) + list(new_map):
        if ck not in all_cases:
            all_cases.append(ck)

    for ck in changed_keys + frame_keys:
        if ck not in old_map or ck not in new_map:
            raise ValueError(f"JSON_SPEC_INCOMPLETE_MAPPING: case {ck} must appear in both old_behavior and new_behavior")

    all_outputs: list[str] = []

    def reg_out(vo: str) -> int:
        if vo not in all_outputs:
            all_outputs.append(vo)
        return all_outputs.index(vo)

    for m in (old_map, new_map):
        for vs in m.values():
            for v in vs:
                reg_out(v)

    case_id = {c: i for i, c in enumerate(all_cases)}

    def z3_rel(mapping: dict[str, list[str]], x_var: Any, y_var: Any) -> Any:
        clauses = []
        for ck, vs in mapping.items():
            cid = case_id[ck]
            clauses.append(z3.And(x_var == cid, z3.Or([y_var == reg_out(v) for v in vs])))
        return z3.Or(clauses) if clauses else z3.BoolVal(False)

    def prefix_diff_check() -> tuple[bool, str]:
        x, y1, y2 = z3.Ints("x y1 y2")
        s = z3.Solver()
        s.add(
            z3.Or([x == case_id[c] for c in changed_keys]),
            z3_rel(old_map, x, y1),
            z3_rel(new_map, x, y2),
            y1 != y2,
        )
        if s.check() == z3.sat:
            m = s.model()
            cx = all_cases[m[x].as_long()]
            o1 = all_outputs[m[y1].as_long()]
            o2 = all_outputs[m[y2].as_long()]
            return True, f"case={cx}: old={o1} != new={o2}"
        return False, "no changed_case produced old != new"

    def frame_preserved_check() -> tuple[bool, str]:
        x, y1, y2 = z3.Ints("x y1 y2")
        s = z3.Solver()
        s.add(
            z3.Or([x == case_id[c] for c in frame_keys]),
            z3_rel(old_map, x, y1),
            z3_rel(new_map, x, y2),
            y1 != y2,
        )
        if s.check() == z3.sat:
            m = s.model()
            cx = all_cases[m[x].as_long()]
            o1 = all_outputs[m[y1].as_long()]
            o2 = all_outputs[m[y2].as_long()]
            return False, f"frame_case={cx} unexpectedly changed: old={o1} != new={o2}"
        return True, f"all {len(frame_keys)} frame_cases preserved"

    compiled_tests: list[dict[str, Any]] = []
    for t in tests_raw:
        tid = str(t.get("id", ""))
        clause = str(t.get("clause", "")).strip()
        prefix_tag = f"[{clause}] " if clause else ""
        if t.get("status") == "UNCERTAIN":
            compiled_tests.append(
                {
                    "id": tid,
                    "status": "UNCERTAIN",
                    "reason": prefix_tag + str(t.get("reason", "marked UNCERTAIN in json-spec")),
                    "witness": str(t.get("witness", "")),
                }
            )
            continue

        raw_case = t.get("case", t.get("input"))
        ck = _canon(raw_case)
        if ck not in case_id and isinstance(raw_case, str) and raw_case in case_id:
            ck = raw_case
        if ck not in case_id:
            raise ValueError(f"Test {tid!r} references undeclared case {raw_case!r}")
        cid = case_id[ck]

        if "expects_in" in t:
            allowed_ids = [reg_out(_canon(v)) for v in t["expects_in"]]
            exp_desc = f"in {t['expects_in']}"
            pred_fn = lambda y, aids=allowed_ids: z3.Or([y == a for a in aids])
        elif "expects_not" in t:
            forbid_id = reg_out(_canon(t["expects_not"]))
            exp_desc = f"!= {_canon(t['expects_not'])}"
            pred_fn = lambda y, fid=forbid_id: y != fid
        elif "expects" in t:
            exp_id = reg_out(_canon(t["expects"]))
            exp_desc = _canon(t["expects"])
            pred_fn = lambda y, eid=exp_id: y == eid
        else:
            raise ValueError(f"Test {tid!r} must specify 'expects', 'expects_in', 'expects_not', or status='UNCERTAIN'")

        def make_checker(rel_map: dict[str, list[str]], c_idx: int, p_fn: Any) -> Any:
            def _chk() -> bool:
                x, y = z3.Ints("x y")
                s = z3.Solver()
                s.add(x == c_idx, z3_rel(rel_map, x, y), p_fn(y))
                return s.check() == z3.sat

            return _chk

        auto_witness = f"case={ck}: old={old_map.get(ck)} -> new={new_map.get(ck)}, test expects {exp_desc}"
        compiled_tests.append(
            {
                "id": tid,
                "check_old": make_checker(old_map, cid, pred_fn),
                "check_new": make_checker(new_map, cid, pred_fn),
                "reason": prefix_tag + str(t.get("reason", f"asserts {exp_desc} on {ck}")),
                "witness": str(t.get("witness", auto_witness)),
            }
        )

    return {
        "prefix_diff_check": prefix_diff_check,
        "frame_preserved_check": frame_preserved_check,
        "tests": compiled_tests,
    }


def cmd_z3_verify(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    _attach_runtime(args.runtime)
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1
    if bool(args.spec) == bool(args.json_spec):
        _emit_simple(
            {"version": FV_VERSION, "ok": False, "error": "SPEC_ARG_ERROR: specify exactly one of --spec or --json-spec"},
            args.max_bytes,
        )
        return 1

    target_path = Path(args.json_spec or args.spec).resolve()
    if not target_path.is_file():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"SPEC_NOT_FOUND: {target_path}"}, args.max_bytes)
        return 1

    import z3

    z3.set_param("timeout", max(1000, int(args.timeout * 1000)))

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise _SpecTimeout(f"Z3_SPEC_TIMEOUT_{args.timeout}s")

    prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(max(1, int(args.timeout)))
    try:
        if args.json_spec:
            doc = json.loads(target_path.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                _emit_simple({"version": FV_VERSION, "ok": False, "error": "JSON_SPEC_ROOT_NOT_OBJECT"}, args.max_bytes)
                return 1
            spec = _build_spec_from_json(doc, z3)
        else:
            ns = runpy.run_path(str(target_path))
            builder = ns.get("build_spec")
            if not callable(builder):
                _emit_simple({"version": FV_VERSION, "ok": False, "error": "SPEC_MISSING_build_spec(z3)"}, args.max_bytes)
                return 1
            spec = builder(z3)
            if not isinstance(spec, dict):
                _emit_simple({"version": FV_VERSION, "ok": False, "error": "SPEC_RETURN_TYPE_NOT_DICT"}, args.max_bytes)
                return 1

        prefix_fn = spec.get("prefix_diff_check")
        if not callable(prefix_fn):
            _emit_simple({"version": FV_VERSION, "ok": False, "error": "SPEC_MISSING_prefix_diff_check"}, args.max_bytes)
            return 1

        # Gate 1a (Lower-bound anti-underconstraining): old_spec != new_spec on changed domain
        has_diff, diff_witness = prefix_fn()
        if not has_diff:
            _emit_simple(
                {
                    "version": FV_VERSION,
                    "ok": False,
                    "gate": "FAILED_PREFIX_DISCRIMINATION",
                    "error": "old_spec and new_spec are indistinguishable (no differentiating input found); fix spec before judging tests.",
                    "witness": str(diff_witness)[:200],
                    "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                },
                args.max_bytes,
            )
            return 1

        # Gate 1b (Upper-bound Frame Condition anti-overconstraining): frame cases must stay invariant
        frame_fn = spec.get("frame_preserved_check")
        frame_witness = "not_declared"
        if callable(frame_fn):
            frame_ok, frame_witness = frame_fn()
            if not frame_ok:
                _emit_simple(
                    {
                        "version": FV_VERSION,
                        "ok": False,
                        "gate": "FAILED_FRAME_OVERCONSTRAINED",
                        "error": "new_spec altered an unchanged frame case (over-constrained spec); narrow new_spec before judging tests.",
                        "witness": str(frame_witness)[:200],
                        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
                    },
                    args.max_bytes,
                )
                return 1

        id_cache: dict[str, set[str]] = {}
        verdicts: list[dict[str, Any]] = []
        counts: Counter[str] = Counter()
        invalid_ids: list[str] = []

        for item in spec.get("tests", []):
            tid = str(item.get("id", ""))
            valid_id = _validate_test_id(repo, tid, id_cache)
            if not valid_id:
                invalid_ids.append(tid)
            if item.get("status") == "UNCERTAIN":
                verdict = "UNCERTAIN"
                reason = str(item.get("reason", "marked unmodeled by spec"))[:180]
                witness = str(item.get("witness", ""))[:180]
            else:
                old_ok = bool(item["check_old"]())
                new_ok = bool(item["check_new"]())
                if old_ok and not new_ok:
                    verdict = "MUST_UPDATE"
                    reason = str(item.get("reason", "SAT under old_spec, UNSAT under new_spec"))[:180]
                elif old_ok and new_ok:
                    verdict = "NO_UPDATE"
                    reason = str(item.get("reason", "SAT under both old_spec and new_spec"))[:180]
                else:
                    verdict = "UNCERTAIN"
                    reason = f"UNEXPECTED_BASE_UNSAT (old_ok={old_ok}, new_ok={new_ok}); re-read base test"
                witness = str(item.get("witness", ""))[:180]

            counts[verdict] += 1
            verdicts.append(
                {
                    "id": tid,
                    "id_valid_in_base": valid_id,
                    "verdict": verdict,
                    "reason": reason,
                    "witness": witness,
                }
            )
    except _SpecTimeout as exc:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": str(exc),
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            },
            args.max_bytes,
        )
        return 1
    except SyntaxError as exc:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": f"SPEC_SYNTAX_ERROR: line {exc.lineno}: {exc.msg}",
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            },
            args.max_bytes,
        )
        return 1
    except ValueError as exc:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": f"SPEC_VALIDATION_ERROR: {str(exc)[:240]}",
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            },
            args.max_bytes,
        )
        return 1
    except Exception as exc:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": f"SPEC_RUNTIME_ERROR: {type(exc).__name__}: {str(exc)[:220]}",
                "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            },
            args.max_bytes,
        )
        return 1
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, prev_handler)

    offset = max(0, args.offset)
    sliced = verdicts[offset : offset + args.limit] if args.limit is not None else verdicts[offset:]
    gate_name = "PASSED_DUAL_BOUND_GATES" if callable(frame_fn) else "PASSED_PREFIX_DISCRIMINATION"
    payload = {
        "version": FV_VERSION,
        "ok": True,
        "gate": gate_name,
        "prefix_diff_witness": str(diff_witness)[:200],
        "frame_witness": str(frame_witness)[:200],
        "summary": {
            "total_checked": len(verdicts),
            "must_update": counts["MUST_UPDATE"],
            "no_update": counts["NO_UPDATE"],
            "uncertain": counts["UNCERTAIN"],
            "invalid_ids": invalid_ids[:20],
        },
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    _emit_paginated(payload, [("verdicts", sliced, offset, len(verdicts))], args.max_bytes)
    return 0


# ----------------------------- Subcommand 5: repo-constraints -----------------------------
def _scan_config_and_conftest(repo: Path) -> dict[str, Any]:
    filterwarnings_rules: list[str] = []
    filterwarnings_error = False
    xfail_strict = False
    mypy_configured = False
    mypy_untyped_modules: list[str] = []

    pyproj = repo / "pyproject.toml"
    if pyproj.is_file():
        try:
            data = tomllib.loads(pyproj.read_text(encoding="utf-8", errors="replace"))
            ini_opts = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
            fw = ini_opts.get("filterwarnings") or []
            if isinstance(fw, list):
                filterwarnings_rules.extend(str(x).strip() for x in fw[:8])
                if any(str(x).strip().startswith("error") for x in fw):
                    filterwarnings_error = True
            if ini_opts.get("xfail_strict") is True or str(ini_opts.get("xfail_strict", "")).lower() == "true":
                xfail_strict = True
            mypy_sec = data.get("tool", {}).get("mypy")
            if mypy_sec:
                mypy_configured = True
                for ov in mypy_sec.get("overrides") or []:
                    if ov.get("check_untyped_defs") is False:
                        mods = ov.get("module") or []
                        mypy_untyped_modules.extend([mods] if isinstance(mods, str) else mods)
        except Exception:
            pass

    for cfg_name in ("pytest.ini", "setup.cfg", "tox.ini", "mypy.ini"):
        cp_path = repo / cfg_name
        if cp_path.is_file():
            txt = cp_path.read_text(encoding="utf-8", errors="replace")
            if "filterwarnings" in txt and re.search(r"^\s*error\b", txt, re.M):
                filterwarnings_error = True
            if re.search(r"xfail_strict\s*=\s*true", txt, re.I):
                xfail_strict = True
            if "[mypy" in txt:
                mypy_configured = True

    autouse_fixtures: list[str] = []
    shared_fixtures: list[str] = []
    for cf in sorted(repo.rglob("conftest.py"))[:25]:
        rel_parts = cf.relative_to(repo).parts
        if any(p in _EXCLUDED_SCAN_DIRS for p in rel_parts):
            continue
        try:
            with tokenize.open(cf) as stream:
                tree = ast.parse(stream.read())
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for dec in node.decorator_list:
                        d_txt = ast.unparse(dec)
                        if "fixture" in d_txt:
                            shared_fixtures.append(node.name)
                            if "autouse=True" in d_txt.replace(" ", ""):
                                autouse_fixtures.append(f"{cf.relative_to(repo).as_posix()}::{node.name}")
        except Exception:
            continue

    return {
        "filterwarnings_error": filterwarnings_error,
        "filterwarnings_sample": filterwarnings_rules[:5],
        "xfail_strict": xfail_strict,
        "mypy_configured": mypy_configured,
        "mypy_untyped_override_count": len(mypy_untyped_modules),
        "mypy_untyped_sample": mypy_untyped_modules[:6],
        "autouse_fixtures": sorted(set(autouse_fixtures))[:10],
        "shared_fixture_sample": sorted(set(shared_fixtures))[:15],
    }


def _profile_file_granularity(repo: Path, rel_path: str, anchors_low: list[str]) -> dict[str, Any] | None:
    fpath = repo / rel_path
    if not fpath.is_file():
        return None
    try:
        with tokenize.open(fpath) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except Exception:
        return None

    src_lines = src.splitlines()
    methods: list[dict[str, Any]] = []
    inherited_bases: set[str] = set()

    def visit(body: list[ast.stmt], scope: tuple[str, ...] = (), bases: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                cls_bases = tuple(
                    b_str
                    for b in node.bases
                    for b_str in [ast.unparse(b).split(".")[-1]]
                    if b_str and b_str not in {"object", "TestCase"}
                )
                for cb in cls_bases:
                    inherited_bases.add(cb)
                visit(node.body, (*scope, node.name), cls_bases)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) for d in node.decorator_list]
                if not node.name.startswith("test") or any("fixture" in d for d in decs):
                    continue
                sym = ".".join((*scope, node.name))
                asserts = 0
                raises = 0
                unconstrained_mock = False
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assert):
                        asserts += 1
                    elif isinstance(sub, ast.Call):
                        fn_s = ast.unparse(sub.func).split(".")[-1]
                        if fn_s.startswith("assert") or fn_s.startswith("check_"):
                            asserts += 1
                        if fn_s in {"raises", "assertRaises", "assertRaisesRegex"}:
                            raises += 1
                        if fn_s in {"Mock", "MagicMock", "AsyncMock"}:
                            kws = {kw.arg for kw in sub.keywords if kw.arg}
                            if not (kws & {"spec", "spec_set", "autospec"}):
                                unconstrained_mock = True
                is_param = any("parametrize" in d for d in decs)
                param_names = []
                for d in node.decorator_list:
                    if isinstance(d, ast.Call) and "parametrize" in ast.unparse(d.func) and d.args:
                        if isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
                            param_names.append(d.args[0].value)
                start_ln = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end_ln = node.end_lineno or node.lineno
                node_src_low = "\n".join(src_lines[max(0, start_ln - 1) : end_ln]).lower()
                anchor_hits = sum(1 for a in anchors_low if a and a in (sym.lower() + " " + node_src_low))
                span = end_ln - start_ln + 1
                methods.append({
                    "id": f"{rel_path}::{sym}",
                    "lines": f"{node.lineno}-{node.end_lineno or node.lineno}",
                    "span": span,
                    "is_parametrized": is_param,
                    "param_names": param_names[:2],
                    "assertions": asserts,
                    "raises": raises,
                    "unconstrained_mock": unconstrained_mock,
                    "owner_bases": list(bases)[:3],
                    "anchor_hits": anchor_hits,
                })

    visit(tree.body)
    if not methods:
        return None
    n_tot = len(methods)
    n_param = sum(1 for m in methods if m["is_parametrized"])
    avg_asserts = round(sum(m["assertions"] for m in methods) / n_tot, 2)
    param_ratio = round(n_param / n_tot, 3)

    if n_tot <= 3:
        idiom = "MODE_B_SINGLE_ENTRY_FILE"
    elif param_ratio >= 0.30:
        idiom = "MODE_B_PARAMETRIZED_TABLE_DRIVEN"
    elif avg_asserts >= 3.5:
        idiom = "MODE_B_AGGREGATE_MULTI_ASSERT"
    else:
        idiom = "MIXED_CHECK_CANONICAL_OWNER_OR_MODE_C"

    ranked_methods = sorted(
        methods,
        key=lambda m: (m["anchor_hits"], int(m["is_parametrized"]), m["assertions"], m["span"]),
        reverse=True,
    )
    top_candidates = [
        {k: v for k, v in m.items() if k not in {"span", "anchor_hits"} and v not in ([], False)}
        for m in ranked_methods[:5]
    ]
    return {
        "path": rel_path,
        "total_tests": n_tot,
        "parametrized_count": n_param,
        "avg_assertions": avg_asserts,
        "in_place_idiom": idiom,
        "inherited_bases": sorted(inherited_bases)[:5],
        "top_owner_or_parametrized_methods": top_candidates,
    }


def cmd_repo_constraints(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    raw_anchors = [a.strip() for a in (args.anchors or "").split(",") if a.strip()]
    anchors_low = [a.lower() for a in raw_anchors if len(a) >= 2]
    dotted_anchors = [a for a in raw_anchors if "." in a and not a.replace(".", "").isdigit()]
    version_tuples = re.findall(r"\b(\d+)\.(\d+)\b", args.anchors or "")

    gates = _scan_config_and_conftest(repo)
    all_test_files = iter_test_files(repo)

    explicit_files: list[str] = []
    if args.paths:
        explicit_files = iter_test_files(repo, [p.strip() for p in args.paths.split(",") if p.strip()])
    explicit_set = set(explicit_files)

    marker_hits: list[dict[str, Any]] = []
    string_or_reflection_hits: list[dict[str, Any]] = []
    anchor_file_scores: list[tuple[int, str]] = []
    ast_candidates: list[tuple[tuple[int, int, int, int], str, str]] = []

    marker_tokens = (
        "xfail",
        "mark.skip",
        "pytest.skip",
        "skiptest",
        "skipif",
        "importorskip",
        "version_info",
        "str_to_version",
        "skip_if",
    )
    reflect_tokens = ("__dict__", "getmembers(")

    for rel in all_test_files:
        fpath = repo / rel
        try:
            txt = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        txt_low = txt.lower()
        a_score = sum(1 for a in anchors_low if a in txt_low)
        if a_score > 0:
            anchor_file_scores.append((a_score, rel))

        in_explicit = int(rel in explicit_set)
        ver_hit = int(any((f"{maj}, {mn}" in txt or f"{maj}.{mn}" in txt) for maj, mn in version_tuples))
        dotted_hit = int(any(da in txt for da in dotted_anchors))
        reflect_hit = int(any(rt in txt for rt in reflect_tokens))
        marker_kw_hit = any(mt in txt_low for mt in marker_tokens)

        need_marker_scan = marker_kw_hit and (in_explicit or ver_hit or (not anchors_low and not version_tuples) or a_score > 0)
        need_reflect_scan = bool(dotted_hit) or (bool(reflect_hit) and (in_explicit or not anchors_low or a_score > 0))
        if need_marker_scan or need_reflect_scan:
            ast_candidates.append(((in_explicit, dotted_hit, ver_hit, a_score), rel, txt))

    ast_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], -item[0][3], item[1]))

    for _, rel, txt in ast_candidates[:60]:
        try:
            tree = ast.parse(txt)
        except SyntaxError:
            continue
        txt_lines = txt.splitlines()

        def scan_defs(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    scan_defs(node.body, (*scope, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("test"):
                        continue
                    tid = f"{rel}::{'.'.join((*scope, node.name))}"
                    decs_str = " | ".join(ast.unparse(d) for d in node.decorator_list)
                    start_ln = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                    end_ln = node.end_lineno or node.lineno
                    seg = "\n".join(txt_lines[max(0, start_ln - 1) : end_ln])
                    seg_low = (decs_str + "\n" + seg).lower()

                    # 1. @xfail / @skip / version guard hits
                    if any(mt in seg_low for mt in marker_tokens):
                        matched_anchor = [a for a in raw_anchors if a.lower() in seg_low]
                        matched_ver = [f"{maj}.{mn}" for (maj, mn) in version_tuples if f"{maj}, {mn}" in seg or f"{maj}.{mn}" in seg]
                        if matched_anchor or matched_ver or (rel in explicit_set and ("xfail" in decs_str.lower() or "skip" in decs_str.lower())):
                            marker_hits.append({
                                "id": tid,
                                "line": node.lineno,
                                "matched": (matched_anchor + matched_ver)[:4],
                                "decorator_or_guard": (decs_str[:140] if decs_str else "inline_version_or_skip_guard"),
                            })

                    # 2. String-literal dotted module paths & module __dict__ reflection
                    str_consts = [
                        sub.value for sub in ast.walk(node)
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str)
                    ]
                    matched_dotted = [da for da in dotted_anchors if any(da in sc for sc in str_consts)]
                    has_dict_reflect = "__dict__" in seg or "getmembers(" in seg
                    if matched_dotted or (has_dict_reflect and (not anchors_low or any(a in seg_low for a in anchors_low))):
                        string_or_reflection_hits.append({
                            "id": tid,
                            "line": node.lineno,
                            "kind": "STRING_MODULE_PATH" if matched_dotted else "NAMESPACE_DICT_INTROSPECTION",
                            "detail": matched_dotted[:3] if matched_dotted else ["__dict__/getmembers"],
                        })

        scan_defs(tree.body)

    target_granularity_files = explicit_files[:8]
    if not target_granularity_files:
        anchor_file_scores.sort(key=lambda x: (-x[0], x[1]))
        target_granularity_files = [rel for _, rel in anchor_file_scores[:6]]

    granularity_profiles = []
    for rel in target_granularity_files:
        prof = _profile_file_granularity(repo, rel, anchors_low)
        if prof is not None:
            granularity_profiles.append(prof)

    cap = max(MIN_MAX_BYTES, min(args.max_bytes, MAX_BYTES_CEILING))
    elapsed = round((time.monotonic() - t0) * 1000, 1)
    tiers = [
        (6, 4, 10, 10),
        (5, 3, 8, 8),
        (4, 3, 5, 5),
        (3, 2, 4, 4),
        (2, 2, 3, 3),
        (1, 2, 2, 2),
        (1, 1, 1, 1),
        (0, 0, 1, 1),
    ]
    payload: dict[str, Any] = {}
    for n_gran, n_meth, n_mark, n_coup in tiers:
        trimmed_gran = []
        for g in granularity_profiles[:n_gran]:
            gc = dict(g)
            gc["top_owner_or_parametrized_methods"] = g["top_owner_or_parametrized_methods"][:n_meth]
            trimmed_gran.append(gc)
        payload = {
            "version": FV_VERSION,
            "ok": True,
            "anchors": raw_anchors[:10],
            "repo_gates": gates,
            "totals": {
                "granularity_files": len(granularity_profiles),
                "marker_guards": len(marker_hits),
                "indirect_couplings": len(string_or_reflection_hits),
            },
            "candidate_file_granularity": trimmed_gran,
            "marker_and_version_guards": marker_hits[:n_mark],
            "indirect_couplings": string_or_reflection_hits[:n_coup],
            "guidance": (
                "If candidate_file_granularity shows MODE_B_* or parametrized/high-assertion owner methods for your target symbol, "
                "backward-compatible fixes expand those existing methods IN PLACE (Mode-B) even when Z3 reports NO_UPDATE on old inputs!"
            ),
            "elapsed_ms": elapsed,
        }
        if _json_bytes(payload) + 64 <= cap:
            break
    _emit_simple(payload, cap)
    return 0


# ----------------------------- v4.0 / v4.1 Subcommands -----------------------------
def _profile_file_with_sibling_matrix(
    repo: Path,
    rel_path: str,
    anchors_low: list[str],
    primary_low: list[str] | None = None,
    *,
    include_legacy_cap: bool = False,
    prod_slice: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if prod_slice is not None:
        full_prof = clause_card_v46.analyze_file_all_methods_v46(
            repo, rel_path, prod_slice, anchors_low, list(primary_low or anchors_low)
        )
        if full_prof is None:
            return None
        methods_v46 = full_prof["all_methods"]
        ranked_v46 = sorted(
            methods_v46,
            key=lambda m: (
                int(any(c["target_resolution"] == "RESOLVED" for c in m["target_callsites"])),
                int(m["sym_name_hits"] > 0),
                int(bool(m["target_callsites"])),
                m["anchor_hits"],
                int(m["is_parametrized"]),
                int(bool(m["raises"] or m["warns"])),
                len(m["existing_assertions"]),
                m["span"],
            ),
            reverse=True,
        )
        sib_v46 = []
        for m in ranked_v46[:10]:
            item: dict[str, Any] = {
                "id": m["id"],
                "lines": m["lines"],
                "caller_role": m["caller_role"],
            }
            if m["is_parametrized"]:
                item["is_parametrized"] = True
            if m["param_names"]:
                item["param_names"] = m["param_names"]
            if m["raises"]:
                item["raises"] = m["raises"]
            if m["warns"]:
                item["warns"] = m["warns"]
            if m["existing_assertions"]:
                item["assertions"] = len(m["existing_assertions"])
            if m["unconstrained_mock"]:
                item["unconstrained_mock"] = True
            if m["target_callsites"]:
                item["target_callsites"] = [
                    {
                        "target_symbol": cs["target_symbol"],
                        "call_line": cs["call_line"],
                        "target_resolution": cs["target_resolution"],
                        "binding_mode": cs["argument_binding"].get("mode", "UNKNOWN"),
                    }
                    for cs in m["target_callsites"][:3]
                ]
            sib_v46.append(item)
        out_v46: dict[str, Any] = {
            "path": rel_path,
            "total_tests": full_prof["total_tests"],
            "max_class_methods": full_prof["max_class_methods"],
            "in_place_idiom": full_prof["in_place_idiom"],
            "inherited_bases": full_prof["inherited_bases"][:5],
            "sibling_matrix": sib_v46,
        }
        if include_legacy_cap:
            n_t = full_prof["total_tests"]
            m_c = full_prof["max_class_methods"]
            out_v46["mode_b_cardinality_cap"] = 1 if (n_t >= 5 or m_c >= 4) else 2
        return out_v46

    fpath = repo / rel_path
    if not fpath.is_file():
        return None
    try:
        with tokenize.open(fpath) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except Exception:
        return None

    src_lines = src.splitlines()
    methods: list[dict[str, Any]] = []
    class_counts: Counter[str] = Counter()
    inherited_bases: set[str] = set()
    prim_terms = [p for p in (primary_low or anchors_low) if len(p) >= 3]

    def visit(body: list[ast.stmt], scope: tuple[str, ...] = (), bases: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                cls_bases = tuple(
                    b_str
                    for b in node.bases
                    for b_str in [repo_graph._dotted_expr(b).split(".")[-1]]
                    if b_str and b_str not in {"object", "TestCase", "ABC"}
                )
                for cb in cls_bases:
                    inherited_bases.add(cb)
                visit(node.body, (*scope, node.name), cls_bases)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                decs = [ast.unparse(d) for d in node.decorator_list]
                if not node.name.startswith("test") or any("fixture" in d for d in decs):
                    continue
                if scope:
                    class_counts[".".join(scope)] += 1
                sym = ".".join((*scope, node.name))
                asserts = 0
                raises_checked: list[str] = []
                warns_checked: list[str] = []
                kw_used: set[str] = set()
                unconstrained_mock = False
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Assert):
                        asserts += 1
                    elif isinstance(sub, ast.Call):
                        fn_s = repo_graph._dotted_expr(sub.func).split(".")[-1]
                        if fn_s.startswith("assert") or fn_s.startswith("check_"):
                            asserts += 1
                        for kw in sub.keywords:
                            if kw.arg and kw.arg not in {"match", "reason", "spec", "spec_set"}:
                                kw_used.add(kw.arg)
                        if fn_s in {"raises", "assertRaises", "assertRaisesRegex"}:
                            exc_lbl = repo_graph._dotted_expr(sub.args[0]).split(".")[-1] if sub.args else "Exc"
                            m_pat = ""
                            for kw in sub.keywords:
                                if kw.arg == "match" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                                    m_pat = kw.value.value[:44]
                            if not m_pat and fn_s == "assertRaisesRegex" and len(sub.args) >= 2 and isinstance(sub.args[1], ast.Constant):
                                m_pat = str(sub.args[1].value)[:44]
                            raises_checked.append(f"{exc_lbl}({m_pat})" if m_pat else exc_lbl)
                        elif fn_s in {"warns", "assertWarns", "assertWarnsRegex"}:
                            w_lbl = repo_graph._dotted_expr(sub.args[0]).split(".")[-1] if sub.args else "Warning"
                            warns_checked.append(w_lbl)
                        if fn_s in {"Mock", "MagicMock", "AsyncMock"}:
                            kws = {kw.arg for kw in sub.keywords if kw.arg}
                            if not (kws & {"spec", "spec_set", "autospec"}):
                                unconstrained_mock = True
                is_param = any("parametrize" in d for d in decs)
                param_names = []
                for d in node.decorator_list:
                    if isinstance(d, ast.Call) and "parametrize" in ast.unparse(d.func) and d.args:
                        if isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str):
                            param_names.append(d.args[0].value)
                start_ln = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                end_ln = node.end_lineno or node.lineno
                node_src_low = "\n".join(src_lines[max(0, start_ln - 1) : end_ln]).lower()
                sym_low = sym.lower()
                sym_name_hits = sum(1 for p in prim_terms if p in sym_low)
                anchor_hits = sum(1 for a in anchors_low if a and a in (sym_low + " " + node_src_low))
                span = end_ln - start_ln + 1
                methods.append({
                    "id": f"{rel_path}::{sym}",
                    "lines": f"{node.lineno}-{end_ln}",
                    "span": span,
                    "is_parametrized": is_param,
                    "param_names": param_names[:3],
                    "kw_args": sorted(kw_used)[:8],
                    "raises": raises_checked[:3],
                    "warns": warns_checked[:3],
                    "assertions": asserts,
                    "unconstrained_mock": unconstrained_mock,
                    "sym_name_hits": sym_name_hits,
                    "anchor_hits": anchor_hits,
                })

    visit(tree.body)
    if not methods:
        return None
    n_tot = len(methods)
    n_param = sum(1 for m in methods if m["is_parametrized"])
    max_cls = max(class_counts.values()) if class_counts else 0
    avg_asserts = round(sum(m["assertions"] for m in methods) / n_tot, 2)

    for m in methods:
        if m["is_parametrized"] and (m["sym_name_hits"] > 0 or m["anchor_hits"] > 0):
            role = "PARAMETRIZED_CONTRACT_TABLE"
        elif m["sym_name_hits"] > 0:
            role = "DIRECT_SYMBOL_OWNER"
        elif m["raises"] or m["warns"]:
            role = "EXCEPTION_OR_WARNING_CONTRACT"
        elif n_tot <= 3:
            role = "COHESIVE_SMALL_FILE_TEST"
        elif m["anchor_hits"] > 0 and not m["kw_args"]:
            role = "CALLER_WITH_DEFAULT_ARGS__VERIFY_Q3B"
        else:
            role = "SIBLING_CANDIDATE"
        m["caller_role"] = role

    if n_tot <= 3:
        idiom = "MODE_B_SINGLE_ENTRY_FILE"
    elif (n_param / n_tot) >= 0.30:
        idiom = "MODE_B_PARAMETRIZED_TABLE_DRIVEN"
    elif avg_asserts >= 3.5:
        idiom = "MODE_B_AGGREGATE_MULTI_ASSERT"
    else:
        idiom = "COHESIVE_CLASS_OR_OWNER_METHODS"

    ranked = sorted(
        methods,
        key=lambda m: (
            int(m["sym_name_hits"] > 0),
            m["anchor_hits"],
            int(m["is_parametrized"]),
            int(bool(m["raises"] or m["warns"])),
            m["assertions"],
            m["span"],
        ),
        reverse=True,
    )
    sibling_matrix = [
        {k: v for k, v in m.items() if k not in {"span", "anchor_hits", "sym_name_hits"} and v not in ([], False)}
        for m in ranked[:10]
    ]
    prof_out: dict[str, Any] = {
        "path": rel_path,
        "total_tests": n_tot,
        "max_class_methods": max_cls,
        "in_place_idiom": idiom,
        "inherited_bases": sorted(inherited_bases)[:5],
        "sibling_matrix": sibling_matrix,
    }
    if include_legacy_cap:
        prof_out["mode_b_cardinality_cap"] = 1 if (n_tot >= 5 or max_cls >= 4) else 2
    return prof_out


def cmd_compile_spec_card(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    card_mode = getattr(args, "card_mode", None) or os.environ.get("SDD_FV_CARD_MODE", "legacy") or "legacy"

    anchor_doc: dict[str, Any] = {}
    if args.anchors_json:
        aj_path = Path(args.anchors_json)
        if not aj_path.is_file():
            _emit_simple({"version": FV_VERSION, "ok": False, "error": f"ANCHORS_JSON_NOT_FOUND: {aj_path}"}, args.max_bytes)
            return 1
        try:
            anchor_doc = json.loads(aj_path.read_text(encoding="utf-8"))
        except Exception as exc:
            _emit_simple({"version": FV_VERSION, "ok": False, "error": f"ANCHORS_JSON_INVALID: {exc}"}, args.max_bytes)
            return 1

    clauses_json_arg = getattr(args, "clauses_json", None)
    if clauses_json_arg:
        try:
            cj_p = Path(clauses_json_arg)
            raw_cj = json.loads(cj_p.read_text(encoding="utf-8")) if cj_p.is_file() else json.loads(clauses_json_arg)
            if isinstance(raw_cj, list):
                anchor_doc["clauses"] = raw_cj
            elif isinstance(raw_cj, dict) and isinstance(raw_cj.get("clauses"), list):
                anchor_doc["clauses"] = raw_cj["clauses"]
        except Exception as exc:
            _emit_simple({"version": FV_VERSION, "ok": False, "error": f"CLAUSES_JSON_INVALID: {exc}"}, args.max_bytes)
            return 1

    observed_ids_set: set[str] = {str(x).strip() for x in (anchor_doc.get("observed_ids") or []) if "::" in str(x)}
    if getattr(args, "observed_ids", None):
        for raw_oid in str(args.observed_ids).split(","):
            oid = raw_oid.strip()
            if "::" in oid:
                observed_ids_set.add(oid)

    prod_symbols: list[str] = list(anchor_doc.get("prod_symbols") or [])
    if args.prod_symbols:
        prod_symbols.extend(s.strip() for s in args.prod_symbols.split(",") if s.strip())

    planned_calls: list[str] = list(anchor_doc.get("planned_calls") or [])
    if args.planned_calls:
        planned_calls.extend(s.strip() for s in args.planned_calls.split(",") if s.strip())

    raw_anchors: list[str] = [str(x).strip() for x in (anchor_doc.get("config_keys") or []) if str(x).strip()]
    raw_anchors.extend(str(x).strip() for x in (anchor_doc.get("anchors") or []) if str(x).strip())
    if args.anchors:
        raw_anchors.extend(a.strip() for a in args.anchors.split(",") if a.strip())

    direct_scopes: list[str] = list(anchor_doc.get("direct_test_scopes") or [])
    if args.paths:
        direct_scopes.extend(p.strip() for p in args.paths.split(",") if p.strip())

    literal_phrases: list[str] = [str(x).strip() for x in (anchor_doc.get("literal_phrases") or []) if str(x).strip()]
    if getattr(args, "literal_phrases", None):
        sep = "|" if "|" in args.literal_phrases else ","
        literal_phrases.extend(s.strip() for s in args.literal_phrases.split(sep) if s.strip())
    # Preserve original user-supplied anchors before AST expansion for exact case-sensitive needle scan
    user_supplied_terms: list[str] = []
    for term in literal_phrases + raw_anchors:
        if len(term) >= 3 and term not in user_supplied_terms:
            user_supplied_terms.append(term)

    # 1. Production AST Auto-Slicer (Module 2)
    prod_slice = repo_graph.slice_production_anchors(repo, prod_symbols)
    for pc in planned_calls:
        leaf_pc = pc.rsplit(".", 1)[-1]
        if leaf_pc and leaf_pc not in prod_slice["called_leaf_symbols"]:
            prod_slice["called_leaf_symbols"].append(leaf_pc)
        if "." in pc and pc not in prod_slice["called_dotted_symbols"]:
            prod_slice["called_dotted_symbols"].append(pc)

    generic_stems = {"base", "common", "utils", "util", "core", "helpers", "types", "compat", "misc", "main"}
    primary_anchors: list[str] = list(raw_anchors)
    for ps in prod_symbols:
        if "::" in ps:
            for part in ps.split("::", 1)[1].split("."):
                if part and part not in primary_anchors:
                    primary_anchors.append(part)
    exc_names = [e["exception"] for e in prod_slice["raised_exceptions"] if isinstance(e, dict) and e.get("exception")]
    warn_names = [c for w in prod_slice["emitted_warnings"] if isinstance(w, dict) for c in (w.get("categories") or []) if c]
    for hi_sym in planned_calls + exc_names + warn_names + prod_slice["dotted_modules"]:
        if hi_sym and hi_sym not in primary_anchors:
            primary_anchors.append(hi_sym)

    for sym in prod_slice["anchor_symbols"] + [s for s in prod_slice["prod_stems"] if s.lower() not in generic_stems] + prod_slice["plugin_aliases"] + prod_slice["dotted_modules"]:
        if sym and sym not in raw_anchors:
            raw_anchors.append(sym)

    primary_low = list(dict.fromkeys(a.lower() for a in primary_anchors if len(a) >= 2))
    anchors_low = list(dict.fromkeys(a.lower() for a in raw_anchors if len(a) >= 2))
    secondary_low = [a for a in anchors_low if a not in set(primary_low)]
    dotted_anchors = [a for a in raw_anchors if "." in a and not a.replace(".", "").isdigit()]
    version_tuples = re.findall(r"\b(\d+)\.(\d+)\b", " ".join(raw_anchors))

    gates = _scan_config_and_conftest(repo)
    all_test_files = iter_test_files(repo)
    explicit_files = iter_test_files(repo, direct_scopes) if direct_scopes else []
    explicit_set = set(explicit_files)

    # 2. Pre-scan document frequencies to reward high-specificity / case-sensitive matches
    #    and eliminate 200-way alphabetical ties on common lowercase words (e.g. "a HTTP" vs "a HttpResponse" or "via HTTP").
    def _compile_exact_term_regex(term: str) -> re.Pattern[str]:
        prefix = r"(?<![0-9A-Za-z_])" if (term and (term[0].isalnum() or term[0] == "_")) else ""
        suffix = r"(?![0-9A-Za-z_])" if (term and (term[-1].isalnum() or term[-1] == "_")) else ""
        return re.compile(prefix + re.escape(term) + suffix)

    file_texts: list[tuple[str, str, str]] = []
    df_exact: Counter[str] = Counter()
    df_low: Counter[str] = Counter()
    exact_terms = [t for t in dict.fromkeys(literal_phrases + primary_anchors) if len(t) >= 3]
    exact_term_re = {et: _compile_exact_term_regex(et) for et in exact_terms}
    all_low_terms = list(dict.fromkeys(primary_low + secondary_low))

    for rel in all_test_files:
        try:
            txt = (repo / rel).read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        txt_low = txt.lower()
        file_texts.append((rel, txt, txt_low))
        for et in exact_terms:
            if et in txt and exact_term_re[et].search(txt) is not None:
                df_exact[et] += 1
        for lt in all_low_terms:
            if lt in txt_low:
                df_low[lt] += 1

    # Pinpoint exact literal/phrase hits across test code, docstrings, comments, and string literals
    rare_exact_needles = [
        t for t in user_supplied_terms
        if 1 <= df_exact[t] <= 20 and (t in literal_phrases or any(c.isupper() for c in t) or " " in t or "." in t or "_" in t or df_exact[t] <= 8)
    ]
    exact_phrase_hits: list[dict[str, Any]] = []

    marker_tokens = ("xfail", "mark.skip", "pytest.skip", "skiptest", "skipif", "importorskip", "version_info", "str_to_version", "skip_if")
    reflect_tokens = ("__dict__", "getmembers(")
    marker_hits: list[dict[str, Any]] = []
    indirect_couplings: list[dict[str, Any]] = []
    anchor_file_scores: list[tuple[int, str]] = []
    ast_candidates: list[tuple[tuple[int, int, int, int, int, int], str, str]] = []

    def _low_weight(term_l: str, is_primary: bool) -> int:
        df = df_low[term_l]
        if df == 0 or df > 200:
            return 0
        if is_primary:
            return 8 if df <= 12 else (4 if df <= 50 else 2)
        return 3 if df <= 20 else 1

    for rel, txt, txt_low in file_texts:
        rel_low = rel.lower()
        path_bonus = sum(10 for a in primary_low if len(a) >= 3 and a in rel_low)
        exact_bonus = 0
        matched_rare: list[str] = []
        for et in exact_terms:
            if et in txt and exact_term_re[et].search(txt) is not None:
                dfe = df_exact[et]
                if dfe <= 5:
                    exact_bonus += 24
                elif dfe <= 20:
                    exact_bonus += 12
                elif dfe <= 60:
                    exact_bonus += 5
                if et in rare_exact_needles:
                    matched_rare.append(et)
        p_w = sum(_low_weight(a, True) for a in primary_low if a in txt_low)
        s_w = sum(_low_weight(a, False) for a in secondary_low if a in txt_low)
        a_score = path_bonus + exact_bonus + p_w + s_w
        if a_score > 0:
            anchor_file_scores.append((a_score, rel))

        if matched_rare and (card_mode == "v46b" or len(exact_phrase_hits) < 16):
            try:
                tree_ep = ast.parse(txt)
                ep_lines = txt.splitlines()

                def scan_exact_spans(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
                    for node in body:
                        if isinstance(node, ast.ClassDef):
                            scan_exact_spans(node.body, (*scope, node.name))
                        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                            s_ln = max(1, min([node.lineno, *(d.lineno for d in node.decorator_list)]) - 2)
                            e_ln = node.end_lineno or node.lineno
                            chunk = "\n".join(ep_lines[s_ln - 1 : e_ln])
                            hits_here = [
                                nd for nd in matched_rare
                                if nd in chunk and exact_term_re[nd].search(chunk) is not None
                            ]
                            if hits_here:
                                hit_ln = node.lineno
                                for off, raw_ln in enumerate(ep_lines[s_ln - 1 : e_ln], s_ln):
                                    if any(nd in raw_ln and exact_term_re[nd].search(raw_ln) is not None for nd in hits_here):
                                        hit_ln = off
                                        break
                                exact_phrase_hits.append({
                                    "id": f"{rel}::{'.'.join((*scope, node.name))}",
                                    "line": hit_ln,
                                    "matched_phrases": hits_here[:3],
                                    "min_repo_df": min(df_exact[h] for h in hits_here),
                                })

                scan_exact_spans(tree_ep.body)
            except SyntaxError:
                pass

        p_hits = sum(1 for a in primary_low if a in txt_low and df_low[a] <= 200)
        in_exp = int(rel in explicit_set)
        ver_hit = int(any((f"{maj}, {mn}" in txt or f"{maj}.{mn}" in txt) for maj, mn in version_tuples))
        dot_hit = int(any(da in txt for da in dotted_anchors))
        ref_hit = int(any(rt in txt for rt in reflect_tokens))
        mk_hit = any(mt in txt_low for mt in marker_tokens)
        xfail_raises_hit = int("xfail" in txt_low and "raises=" in txt_low and p_hits >= 2)
        xfail_hit = int("xfail" in txt_low and a_score > 0)
        if (mk_hit and (in_exp or ver_hit or (not anchors_low and not version_tuples) or a_score > 0)) or dot_hit or (ref_hit and (in_exp or not anchors_low or a_score > 0)):
            ast_candidates.append(((in_exp, dot_hit, ver_hit, xfail_raises_hit, xfail_hit, a_score), rel, txt))

    exact_phrase_hits.sort(key=lambda x: (x["min_repo_df"], -len(x["matched_phrases"]), x["id"]))

    ast_candidates.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], -item[0][3], -item[0][4], -item[0][5], item[1]))
    ranked_marker_hits: list[tuple[tuple[int, int, int, int, int, int], dict[str, Any]]] = []
    for _, rel, txt in ast_candidates[:60]:
        try:
            tree = ast.parse(txt)
        except SyntaxError:
            continue
        txt_lines = txt.splitlines()

        def scan_defs(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    scan_defs(node.body, (*scope, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not node.name.startswith("test"):
                        continue
                    tid = f"{rel}::{'.'.join((*scope, node.name))}"
                    decs_str = " | ".join(ast.unparse(d) for d in node.decorator_list)
                    decs_low = decs_str.lower()
                    start_ln = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                    end_ln = node.end_lineno or node.lineno
                    seg = "\n".join(txt_lines[max(0, start_ln - 1) : end_ln])
                    seg_low = (decs_str + "\n" + seg).lower()
                    if any(mt in seg_low for mt in marker_tokens):
                        m_anc = [a for a in raw_anchors if a.lower() in seg_low]
                        m_ver = [f"{maj}.{mn}" for (maj, mn) in version_tuples if f"{maj}, {mn}" in seg or f"{maj}.{mn}" in seg]
                        if m_anc or m_ver or (rel in explicit_set and ("xfail" in decs_low or "skip" in decs_low)):
                            dec_prim = sum(1 for a in primary_low if a in decs_low)
                            seg_prim = sum(1 for a in primary_low if a in seg_low)
                            xf_raises_p = int("xfail" in decs_low and "raises=" in decs_low and dec_prim >= 1)
                            rank_key = (
                                xf_raises_p,
                                dec_prim,
                                len(m_ver),
                                int(rel in explicit_set),
                                seg_prim,
                                len(m_anc),
                            )
                            ranked_marker_hits.append((
                                rank_key,
                                {
                                    "id": tid,
                                    "line": node.lineno,
                                    "matched": (m_anc + m_ver)[:4],
                                    "decorator_or_guard": decs_str[:120] if decs_str else "inline_version_or_skip_guard",
                                },
                            ))
                    str_consts = [s.value for s in ast.walk(node) if isinstance(s, ast.Constant) and isinstance(s.value, str)]
                    m_dot = [da for da in dotted_anchors if any(da in sc for sc in str_consts)]
                    has_dict = "__dict__" in seg or "getmembers(" in seg
                    if m_dot or (has_dict and (not anchors_low or any(a in seg_low for a in anchors_low))):
                        indirect_couplings.append({
                            "id": tid,
                            "line": node.lineno,
                            "kind": "STRING_MODULE_PATH" if m_dot else "NAMESPACE_DICT_INTROSPECTION",
                            "detail": m_dot[:3] if m_dot else ["__dict__/getmembers"],
                        })

        scan_defs(tree.body)

    ranked_marker_hits.sort(key=lambda item: (-item[0][0], -item[0][1], -item[0][2], -item[0][3], -item[0][4], -item[0][5], item[1]["id"]))
    marker_hits = [item[1] for item in ranked_marker_hits]

    # 3. Three-Layer Cross-File RepoTestGraph (Module 1)
    anchor_file_scores.sort(key=lambda x: (-x[0], x[1]))
    seed_files: list[str] = list(explicit_files)
    cross_file_bases: list[dict[str, Any]] = []
    interception_hazards: list[dict[str, Any]] = []
    stem_matched_files: list[str] = []

    # Ensure files with rare exact phrase hits are seeded right after explicit files
    eph_seed_slice = exact_phrase_hits if card_mode == "v46b" else exact_phrase_hits[:4]
    for eph in eph_seed_slice:
        ef = eph["id"].split("::", 1)[0]
        if ef not in seed_files:
            seed_files.append(ef)
    for oid in sorted(observed_ids_set):
        of = oid.split("::", 1)[0]
        if of not in seed_files:
            seed_files.append(of)

    a_score_dict = (
        dict(anchor_file_scores)
        if card_mode == "legacy"
        else clause_card_v46.build_anchor_score_map(anchor_file_scores)
    )

    if not args.no_repo_graph:
        graph = repo_graph.build_or_load_repo_test_graph(repo)
        # Prioritize anchor-matched files ahead of broad alphabetical stem buckets
        top_af_cap = 30 if card_mode == "v46b" else 6
        for _, af in anchor_file_scores[:top_af_cap]:
            if af not in seed_files:
                seed_files.append(af)
        stem_map = graph.get("stem_to_files", {})
        for st in [s for s in prod_slice["prod_stems"] if s.lower() not in generic_stems] + [pa.lower() for pa in prod_slice["plugin_aliases"]]:
            ranked_stems = sorted(
                [f for f in stem_map.get(st, []) if a_score_dict.get(f, 0) > 0 or len(stem_map.get(st, [])) <= 6],
                key=lambda f: (-a_score_dict.get(f, 0), f),
            )
            stem_slice = ranked_stems if card_mode == "v46b" else ranked_stems[:6]
            for mf in stem_slice:
                if mf not in stem_matched_files:
                    stem_matched_files.append(mf)
                if mf not in seed_files:
                    seed_files.append(mf)
        cfb_seed = seed_files if card_mode == "v46b" else seed_files[:12]
        cross_file_bases = repo_graph.resolve_cross_file_inherited_tests(graph, cfb_seed, anchors_low)
        if card_mode == "v46b" and cross_file_bases:
            seed_rank = {rp: idx_s for idx_s, rp in enumerate(seed_files)}
            cross_file_bases.sort(
                key=lambda cfb_item: (
                    0 if cfb_item["child_class"].split("::", 1)[0] in explicit_set else 1,
                    seed_rank.get(cfb_item["child_class"].split("::", 1)[0], 999),
                    -a_score_dict.get(cfb_item["base_file"], 0),
                    cfb_item["base_file"],
                )
            )
        for cfb in (cross_file_bases if card_mode == "v46b" else cross_file_bases[:3]):
            bf = cfb["base_file"]
            if bf not in seed_files:
                seed_files.insert(0, bf)
        prio_calls = set(planned_calls) | {p.rsplit(".", 1)[-1] for p in planned_calls}
        interception_hazards = repo_graph.detect_interception_hazards(
            graph,
            prod_slice,
            set(seed_files if card_mode == "v46b" else seed_files[:12]),
            priority_calls=prio_calls,
            anchors_low=anchors_low,
        )
    else:
        for _, af in anchor_file_scores[: (30 if card_mode == "v46b" else 8)]:
            if af not in seed_files:
                seed_files.append(af)

    eff_max_bytes = getattr(args, "max_bytes", None)
    if eff_max_bytes is None or eff_max_bytes == DEFAULT_MAX_BYTES:
        eff_max_bytes = 8192
    cap = max(MIN_MAX_BYTES, min(eff_max_bytes, MAX_BYTES_CEILING))

    if card_mode == "v46b":
        clauses_norm = clause_card_v46.normalize_clauses(
            anchor_doc,
            prod_symbols,
            raw_anchors,
            literal_phrases,
            getattr(args, "triggers", None),
            getattr(args, "expected_terms", None),
        )
        # Layer 1: Complete target-call & anchor candidate file scan BEFORE any view truncation
        target_needles: set[str] = set()
        for s_rec in prod_slice.get("full_signatures") or []:
            lf = str(s_rec.get("leaf") or "")
            if len(lf) >= 3 and lf != "__init__":
                target_needles.add(lf)
            ow = str(s_rec.get("owner_class") or "").rsplit(".", 1)[-1]
            if len(ow) >= 3:
                target_needles.add(ow)
        for cl_n in clauses_norm:
            t_str = str(cl_n.get("target") or "")
            if "::" in t_str:
                t_str = t_str.split("::", 1)[1]
            for part in t_str.split("."):
                if len(part) >= 3 and part != "__init__":
                    target_needles.add(part)

        needle_df: Counter[str] = Counter()
        if target_needles:
            for _rel, txt_b, _tl in file_texts:
                for nd in target_needles:
                    if nd in txt_b:
                        needle_df[nd] += 1

        scan_files: list[str] = []
        seen_scan: set[str] = set()

        def _add_scan(rp: str) -> None:
            if rp and rp not in seen_scan:
                seen_scan.add(rp)
                scan_files.append(rp)

        for rp in seed_files:
            _add_scan(rp)
        for ih in interception_hazards:
            _add_scan(ih["test_id"].split("::", 1)[0])
        for mh_s in marker_hits[:12]:
            _add_scan(mh_s["id"].split("::", 1)[0])
        for ic_s in indirect_couplings[:12]:
            _add_scan(ic_s["id"].split("::", 1)[0])

        broad_hit_files: list[tuple[int, str]] = []
        for rel_f, txt_f, _tl_f in file_texts:
            if rel_f in seen_scan:
                continue
            hit_specific = any(nd in txt_f for nd in target_needles if 1 <= needle_df[nd] <= 60)
            if hit_specific:
                _add_scan(rel_f)
            elif any(nd in txt_f for nd in target_needles if needle_df[nd] > 60) and a_score_dict.get(rel_f, 0) > 0:
                broad_hit_files.append((a_score_dict.get(rel_f, 0), rel_f))
        broad_hit_files.sort(key=lambda x: (-x[0], x[1]))
        for _sc, rel_b in broad_hit_files[:60]:
            _add_scan(rel_b)

        full_file_profiles: list[dict[str, Any]] = []
        for rel_s in scan_files:
            fp_v46 = clause_card_v46.analyze_file_all_methods_v46(
                repo, rel_s, prod_slice, anchors_low, primary_low
            )
            if fp_v46 is not None:
                full_file_profiles.append(fp_v46)

        clause_pool = clause_card_v46.build_clause_evidence_pool_v46(
            clauses=clauses_norm,
            full_file_profiles=full_file_profiles,
            exact_phrase_hits=exact_phrase_hits,
            cross_file_bases=cross_file_bases,
            interception_hazards=interception_hazards,
            marker_hits=marker_hits,
            indirect_couplings=indirect_couplings,
            observed_ids=observed_ids_set,
            prod_slice=prod_slice,
            a_score_dict=a_score_dict,
            priority_files=(explicit_set | set(stem_matched_files)),
            explicit_files=explicit_set,
        )
        peer_rels = clause_card_v46.detect_homologous_peer_modules(repo, prod_symbols)
        full_card_b: dict[str, Any] = {
            "schema": clause_card_v46.CLAUSE_CARD_SCHEMA_B,
            "version": FV_VERSION,
            "ok": True,
            "card_mode": "v46b",
            "stage1_route": anchor_doc.get("stage1_route", args.stage1_route or "UNKNOWN"),
            "prod_ast_slice": {
                "signatures": prod_slice["signatures"][:10],
                "parameters": (prod_slice.get("parameters") or [])[:10],
                "raised_exceptions": prod_slice["raised_exceptions"][:6],
                "emitted_warnings": prod_slice["emitted_warnings"][:4],
                "dotted_modules": prod_slice["dotted_modules"][:8],
                "plugin_aliases": prod_slice["plugin_aliases"][:6],
            },
            "repo_gates": gates,
            "clauses": clause_pool,
            "cross_file_base_suites": cross_file_bases,
            "interception_hazards": interception_hazards,
            "marker_and_version_guards": marker_hits[:12],
            "indirect_couplings": indirect_couplings[:12],
            "stem_isomorphic_files": stem_matched_files,
            "peer_module_relations": peer_rels,
            "scanned_files_count": len(full_file_profiles),
            "scanned_methods_count": sum(fp["total_tests"] for fp in full_file_profiles),
            "saved_card_path": str(args.out_card) if args.out_card else None,
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        }
        if args.out_card:
            out_p = Path(args.out_card)
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(json.dumps(full_card_b, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        view_b = clause_card_v46.render_paginated_v46b_card_view(full_card_b, cap)
        _emit_simple(view_b, cap)
        return 0

    file_profiles = []
    use_v46_slice = prod_slice if card_mode == "v46a" else None
    for rel in seed_files[:8]:
        prof = _profile_file_with_sibling_matrix(repo, rel, anchors_low, primary_low, prod_slice=use_v46_slice)
        if prof is not None:
            file_profiles.append(prof)

    # 4. Assemble deduplicated must_audit_candidates
    must_audit: list[dict[str, str]] = []
    seen_ma: set[str] = set()

    def add_ma(tid: str, src_tag: str) -> None:
        if tid and tid not in seen_ma and len(must_audit) < 10:
            seen_ma.add(tid)
            must_audit.append({"test_id": tid, "source": src_tag})

    for eph in exact_phrase_hits[:3]:
        add_ma(eph["id"], "EXACT_LITERAL_OR_PHRASE_HIT")
    for mh in marker_hits[:3]:
        add_ma(mh["id"], "MARKER_OR_VERSION_GUARD")
    for ih in interception_hazards[:3]:
        add_ma(ih["test_id"], "INTERCEPT_HAZARD")
    for ic in indirect_couplings[:2]:
        add_ma(ic["id"], ic["kind"])
    for cfb in cross_file_bases[:2]:
        for btid in cfb["top_valid_base_test_ids"][:2]:
            add_ma(btid, "CROSS_FILE_BASE_SUITE")
    for fp in file_profiles[:3]:
        if fp["sibling_matrix"]:
            add_ma(fp["sibling_matrix"][0]["id"], "TOP_CANONICAL_OR_PARAMETRIZED_HOME")

    full_card = {
        "version": FV_VERSION,
        "ok": True,
        "stage1_route": anchor_doc.get("stage1_route", args.stage1_route or "UNKNOWN"),
        "prod_ast_slice": {
            "signatures": prod_slice["signatures"][:6],
            "raised_exceptions": prod_slice["raised_exceptions"][:6],
            "emitted_warnings": prod_slice["emitted_warnings"][:4],
            "dotted_modules": prod_slice["dotted_modules"][:6],
            "plugin_aliases": prod_slice["plugin_aliases"][:6],
        },
        "repo_gates": gates,
        "exact_phrase_hits": exact_phrase_hits[:8],
        "cross_file_base_suites": cross_file_bases[:5],
        "interception_hazards": interception_hazards[:6],
        "stem_isomorphic_files": stem_matched_files[:8],
        "marker_and_version_guards": marker_hits[:8],
        "indirect_couplings": indirect_couplings[:8],
        "candidate_files_and_siblings": file_profiles,
        "must_audit_candidates": must_audit,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    if args.out_card:
        out_p = Path(args.out_card)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(full_card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    tiers = [(6, 8, 5, 5), (5, 7, 4, 4), (4, 6, 4, 4), (3, 5, 3, 3), (2, 3, 2, 2), (1, 2, 1, 1)]
    compact: dict[str, Any] = full_card
    for n_fp, n_sib, n_mk, n_hz in tiers:
        trim_fp = []
        for fp in file_profiles[:n_fp]:
            fpc = dict(fp)
            fpc["sibling_matrix"] = fp["sibling_matrix"][:n_sib]
            trim_fp.append(fpc)
        compact = {
            **full_card,
            "exact_phrase_hits": exact_phrase_hits[:max(2, n_mk)],
            "cross_file_base_suites": cross_file_bases[:max(1, n_hz - 1)],
            "interception_hazards": interception_hazards[:n_hz],
            "marker_and_version_guards": marker_hits[:n_mk],
            "indirect_couplings": indirect_couplings[:n_mk],
            "candidate_files_and_siblings": trim_fp,
            "saved_card_path": str(args.out_card) if args.out_card else None,
        }
        if _json_bytes(compact) + 64 <= cap:
            break
    _emit_simple(compact, cap)
    return 0


def cmd_show_card(args: argparse.Namespace) -> int:
    """Paginate `strong_candidates` or expand `weak_hits` from a saved `spec-card-v4.6-b` JSON."""
    payload = clause_card_v46.query_saved_spec_card(
        Path(args.card),
        clause_id=args.clause,
        cursor=args.cursor,
        expand_weak=args.expand_weak,
        offset=max(0, args.offset),
        limit=max(1, min(args.limit, 30)),
    )
    payload["version"] = FV_VERSION
    eff_max = getattr(args, "max_bytes", None) or 8192
    _emit_simple(payload, max(MIN_MAX_BYTES, min(eff_max, MAX_BYTES_CEILING)))
    return 0 if payload.get("ok") else 1


def cmd_verify_assertions(args: argparse.Namespace) -> int:
    """Tiered de-biased assertion verifier (replaces misleading NO_UPDATE label)."""
    t0 = time.monotonic()
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    gates = _scan_config_and_conftest(repo)
    test_ids = [t.strip() for t in (args.tests or "").split(",") if t.strip()]
    results: list[dict[str, Any]] = []

    for tid in test_ids[:16]:
        if "::" not in tid:
            results.append({"id": tid, "verdict": "INVALID_TEST_ID"})
            continue
        rel_path, qual_sym = tid.split("::", 1)
        fpath = repo / rel_path
        if not fpath.is_file():
            results.append({"id": tid, "verdict": "FILE_NOT_FOUND"})
            continue
        try:
            with tokenize.open(fpath) as stream:
                src = stream.read()
            tree = ast.parse(src)
        except Exception as exc:
            results.append({"id": tid, "verdict": "PARSE_ERROR", "detail": str(exc)[:80]})
            continue

        target_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None

        def locate(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
            nonlocal target_node
            for node in body:
                if isinstance(node, ast.ClassDef):
                    locate(node.body, (*scope, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if ".".join((*scope, node.name)) == qual_sym:
                        target_node = node

        locate(tree.body)
        if target_node is None:
            results.append({"id": tid, "verdict": "SYMBOL_NOT_FOUND"})
            continue

        raises_list: list[dict[str, str]] = []
        warns_list: list[str] = []
        kw_args_seen: set[str] = set()
        called_funcs: set[str] = set()
        unconstrained_mocks = False

        for sub in ast.walk(target_node):
            if isinstance(sub, ast.Call):
                fn_d = repo_graph._dotted_expr(sub.func)
                fn_l = fn_d.rsplit(".", 1)[-1]
                if fn_l:
                    called_funcs.add(fn_l)
                for kw in sub.keywords:
                    if kw.arg:
                        kw_args_seen.add(kw.arg)
                if fn_l in {"raises", "assertRaises", "assertRaisesRegex"}:
                    exc_t = repo_graph._dotted_expr(sub.args[0]).rsplit(".", 1)[-1] if sub.args else ""
                    m_str = ""
                    for kw in sub.keywords:
                        if kw.arg == "match" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                            m_str = kw.value.value
                    if not m_str and fn_l == "assertRaisesRegex" and len(sub.args) >= 2 and isinstance(sub.args[1], ast.Constant):
                        m_str = str(sub.args[1].value)
                    raises_list.append({"exception": exc_t, "match": m_str[:80]})
                elif fn_l in {"warns", "assertWarns", "assertWarnsRegex"}:
                    w_t = repo_graph._dotted_expr(sub.args[0]).rsplit(".", 1)[-1] if sub.args else "Warning"
                    warns_list.append(w_t)
                elif fn_l in {"Mock", "MagicMock", "AsyncMock"}:
                    kws = {kw.arg for kw in sub.keywords if kw.arg}
                    if not (kws & {"spec", "spec_set", "autospec"}):
                        unconstrained_mocks = True

        conflict_reasons: list[str] = []
        if args.expect_exception and raises_list:
            for r_item in raises_list:
                if r_item["exception"] and r_item["exception"] != args.expect_exception:
                    conflict_reasons.append(f"ASSERTS_OLD_EXCEPTION:{r_item['exception']}!=expected:{args.expect_exception}")
        if args.sample_new_error_message and raises_list:
            for r_item in raises_list:
                pat = r_item.get("match", "")
                if pat:
                    try:
                        if not re.search(pat, args.sample_new_error_message):
                            conflict_reasons.append(f"REGEX_MISMATCH_ON_NEW_MESSAGE:match={pat!r}")
                    except re.error:
                        if pat not in args.sample_new_error_message:
                            conflict_reasons.append(f"SUBSTR_MISMATCH_ON_NEW_MESSAGE:match={pat!r}")
        if args.changed_param and args.changed_param in kw_args_seen:
            conflict_reasons.append(f"PASSES_CHANGED_KEYWORD_ARG:{args.changed_param}")
        if args.new_warning and gates.get("filterwarnings_error") and not warns_list:
            if not args.target_call or args.target_call in called_funcs:
                conflict_reasons.append(f"UNCAUGHT_NEW_WARNING_UNDER_FILTERWARNINGS_ERROR:{args.new_warning}")
        if args.new_mock_attr and unconstrained_mocks:
            conflict_reasons.append(f"UNCONSTRAINED_MOCK_TRUTHY_HAZARD_ON_ATTR:{args.new_mock_attr}")

        verdict = (
            "DIRECT_CONFLICT_MODE_A"
            if conflict_reasons
            else "LEGACY_ASSERTIONS_PASS__CHECK_MODE_B_IF_CLAUSE_UNCOVERED"
        )
        results.append({
            "id": tid,
            "verdict": verdict,
            "conflict_reasons": conflict_reasons,
            "raises_checked": raises_list[:4],
            "warns_checked": warns_list[:3],
            "kw_args_seen": sorted(kw_args_seen)[:10],
            "unconstrained_mock": unconstrained_mocks,
        })

    payload = {
        "version": FV_VERSION,
        "ok": True,
        "filterwarnings_error_gate": gates.get("filterwarnings_error", False),
        "results": results,
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
    }
    _emit_simple(payload, args.max_bytes)
    return 0


def _validate_single_test_identity(repo: Path, test_id: str) -> str | None:
    if "::" not in test_id:
        return "MISSING_DOUBLE_COLON"
    rel_path, sym = test_id.split("::", 1)
    if not _PORTABLE_TEST_RE.search(rel_path) or not rel_path.endswith(".py") or ".." in Path(rel_path).parts:
        return "INVALID_TEST_PATH"
    fpath = repo / rel_path
    if not fpath.is_file() or fpath.is_symlink():
        return "TEST_FILE_NOT_FOUND"
    defs = collect_test_defs(repo, rel_path)
    cnt = sum(1 for d in defs if d["symbol"] == sym)
    if cnt == 0:
        return "SOURCE_TEST_NOT_FOUND"
    if cnt > 1:
        return "SOURCE_TEST_AMBIGUOUS"
    return None


def cmd_audit_draft(args: argparse.Namespace) -> int:
    """Deterministic pre-finalize audit enforcing Clause Short-Circuit (S1), Mode-B 1-Home Cap (S2),
    and Must-Audit Empty-List / Mode-C New-Test Placement verification (S3)."""
    repo = Path(args.repository).resolve()
    ledger_path = Path(args.ledger)
    if not ledger_path.is_file():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"LEDGER_NOT_FOUND: {ledger_path}"}, args.max_bytes)
        return 1
    try:
        ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"LEDGER_JSON_INVALID: {exc}"}, args.max_bytes)
        return 1

    spec_card: dict[str, Any] = {}
    if args.spec_card and Path(args.spec_card).is_file():
        try:
            spec_card = json.loads(Path(args.spec_card).read_text(encoding="utf-8"))
        except Exception:
            spec_card = {}

    stage1_route = str(ledger.get("stage1_route") or spec_card.get("stage1_route") or "1A_FULL_PROSE")
    raw_selected = list(ledger.get("selected") or [])
    excluded_map = {
        str(x.get("test_id", "")): str(x.get("reason", ""))
        for x in (ledger.get("excluded_must_audit") or [])
        if isinstance(x, dict) and x.get("test_id")
    }

    violations: list[dict[str, Any]] = []
    pruned_by_s1: list[str] = []

    # Step 0: Verify source identities first (protects contract.py MAX_VALIDATIONS=3)
    valid_selected: list[dict[str, str]] = []
    seen_sel: set[str] = set()
    for item in raw_selected:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("test_id", "")).strip()
        if not tid or tid in seen_sel:
            continue
        seen_sel.add(tid)
        err = _validate_single_test_identity(repo, tid)
        if err:
            violations.append({"rule": "IDENTITY_CHECK", "test_id": tid, "error": err})
            continue
        mode = str(item.get("mode", "MODE_A")).upper()
        if mode not in {"MODE_A", "MODE_B"}:
            mode = "MODE_A"
        valid_selected.append({
            "test_id": tid,
            "clause_id": str(item.get("clause_id", "C1")).strip() or "C1",
            "mode": mode,
            "reason": str(item.get("reason", "verified against contract")).strip() or "verified against contract",
        })

    # Rule S1: Clause-Level Conflict-First Short-Circuit on 1A_FULL_PROSE
    if not args.no_short_circuit and stage1_route == "1A_FULL_PROSE":
        mode_a_clauses = {it["clause_id"] for it in valid_selected if it["mode"] == "MODE_A"}
        kept_after_s1: list[dict[str, str]] = []
        for it in valid_selected:
            if it["mode"] == "MODE_B" and it["clause_id"] in mode_a_clauses:
                if args.auto_prune_s1:
                    pruned_by_s1.append(it["test_id"])
                    continue
                violations.append({
                    "rule": "RULE_S1_SHORT_CIRCUIT_MODE_B_ON_COVERED_1A_CLAUSE",
                    "test_id": it["test_id"],
                    "clause_id": it["clause_id"],
                    "fix": f"Clause {it['clause_id']} already has direct MODE_A conflict coverage on 1A_FULL_PROSE; drop redundant MODE_B sibling expansion (or pass --auto-prune-s1).",
                })
            kept_after_s1.append(it)
        valid_selected = kept_after_s1

    # Rule S2: Mode-B Large-Class / Large-File 1-Home Cardinality Cap
    if not args.no_short_circuit:
        file_cap_cache: dict[str, int] = {}
        by_clause_file: dict[tuple[str, str], list[str]] = defaultdict(list)
        for it in valid_selected:
            if it["mode"] == "MODE_B":
                rel_p = it["test_id"].split("::", 1)[0]
                by_clause_file[(it["clause_id"], rel_p)].append(it["test_id"])
        for (cid, rel_p), tids in by_clause_file.items():
            if rel_p not in file_cap_cache:
                prof = _profile_file_with_sibling_matrix(repo, rel_p, [], include_legacy_cap=True)
                file_cap_cache[rel_p] = prof["mode_b_cardinality_cap"] if prof else 1
            cap_n = file_cap_cache[rel_p]
            if len(tids) > cap_n:
                violations.append({
                    "rule": "RULE_S2_MODE_B_CARDINALITY_CAP_EXCEEDED",
                    "clause_id": cid,
                    "path": rel_p,
                    "cap": cap_n,
                    "selected_mode_b_siblings": tids,
                    "fix": f"Keep ONLY the single best canonical/@parametrize/coverage-gap home in {rel_p} for backward-compatible clause {cid} (unless siblings directly fail under MODE_A).",
                })

    # Rule S3: Must-Audit Empty-List Guard & Mode-C New-Test Placement Sidecar
    placement = ledger.get("new_test_placement")
    if not valid_selected and not violations:
        high_prio_sources = {"MARKER_OR_VERSION_GUARD", "INTERCEPT_HAZARD", "STRING_MODULE_PATH", "NAMESPACE_DICT_INTROSPECTION", "CROSS_FILE_BASE_SUITE", "TOP_CANONICAL_OR_PARAMETRIZE_HOME", "TOP_CANONICAL_OR_PARAMETRIZED_HOME"}
        for ma in (spec_card.get("must_audit_candidates") or [])[:4]:
            ma_id = ma.get("test_id", "")
            if ma_id and ma.get("source") in high_prio_sources and ma_id not in excluded_map:
                violations.append({
                    "rule": "RULE_S3_UNAUDITED_MUST_AUDIT_CANDIDATE",
                    "test_id": ma_id,
                    "source": ma.get("source"),
                    "fix": f"Inspect {ma_id} ({ma.get('source')}) before returning an empty list: either select it or record an explicit exclusion reason in excluded_must_audit.",
                })

    ok = len(violations) == 0
    by_path_syms: dict[str, list[str]] = defaultdict(list)
    by_path_reasons: dict[str, list[str]] = defaultdict(list)
    for it in valid_selected:
        p_rel, sym = it["test_id"].split("::", 1)
        by_path_syms[p_rel].append(sym)
        tag_r = f"[{it['clause_id']}:{it['mode']}] {it['reason']}"
        if tag_r not in by_path_reasons[p_rel]:
            by_path_reasons[p_rel].append(tag_r)

    draft_doc = {
        "candidates": [
            {
                "path": p_rel,
                "symbols": by_path_syms[p_rel],
                "reason": "; ".join(by_path_reasons[p_rel])[:280],
            }
            for p_rel in sorted(by_path_syms.keys())
        ]
    }

    if ok and args.out_draft:
        od = Path(args.out_draft)
        od.parent.mkdir(parents=True, exist_ok=True)
        od.write_text(json.dumps(draft_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    placement_written = None
    if ok and isinstance(placement, dict) and placement.get("target_file") and args.planning_dir:
        pdir = Path(args.planning_dir)
        if pdir.is_dir() and os.access(pdir, os.W_OK):
            pl_file = pdir / "new-test-placement.json"
            pl_file.write_text(json.dumps(placement, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            placement_written = str(pl_file)

    result = {
        "version": FV_VERSION,
        "ok": ok,
        "status": "AUDIT_PASS" if ok else "AUDIT_VIOLATIONS",
        "stage1_route": stage1_route,
        "selected_count": len(valid_selected),
        "pruned_by_s1": pruned_by_s1,
        "violations": violations,
        "out_draft": str(args.out_draft) if (ok and args.out_draft) else None,
        "new_test_placement_written": placement_written,
    }
    _emit_simple(result, args.max_bytes)
    return 0 if ok else 2


def cmd_resolve_draft(args: argparse.Namespace) -> int:
    """v4.1 Detect-dedicated pre-save draft validator & cross-file Base* MRO auto-resolver.

    Accepts standard `contract.py` draft JSON (`{"candidates": [{"path": "...", "symbols": [...], "reason": "..."}]}`)
    with zero custom ledger schema friction:
    1. Deterministically resolves inherited `ChildFile::ChildClass.test_*` -> `BaseFile::BaseClass.test_*` via RepoTestGraph MRO.
    2. Deterministically resolves unambiguous bare-function vs single-class scope mismatches within a valid test file.
    3. Protects `contract.py`'s 3-strike validation budget against typos and guards empty `[]` drafts against un-inspected `must_audit_candidates`.
    """
    repo = Path(args.repository).resolve()
    in_path = Path(args.in_draft)
    if not in_path.is_file():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"DRAFT_NOT_FOUND: {in_path}"}, args.max_bytes)
        return 1
    try:
        raw_doc = json.loads(in_path.read_text(encoding="utf-8"))
    except Exception as exc:
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"DRAFT_JSON_INVALID: {exc}"}, args.max_bytes)
        return 1

    if not isinstance(raw_doc, dict) or not isinstance(raw_doc.get("candidates"), list):
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": "DRAFT_SCHEMA_ERROR: expected {\"candidates\": [{\"path\": \"...\", \"symbols\": [\"...\"], \"reason\": \"...\"}]}",
            },
            args.max_bytes,
        )
        return 1

    graph: dict[str, Any] | None = None
    auto_resolved: list[dict[str, str]] = []
    unresolved_invalid: list[dict[str, str]] = []
    by_path_syms: dict[str, list[str]] = defaultdict(list)
    by_path_reasons: dict[str, list[str]] = defaultdict(list)
    seen_ids: set[str] = set()

    for entry in raw_doc["candidates"]:
        if isinstance(entry, str) and "::" in entry:
            items = [(entry.split("::", 1)[0].strip(), entry.split("::", 1)[1].strip(), "verified against contract")]
        elif isinstance(entry, dict):
            p_raw = str(entry.get("path", "")).strip()
            r_raw = str(entry.get("reason", "verified against contract")).strip() or "verified against contract"
            syms_raw = entry.get("symbols")
            if isinstance(syms_raw, list):
                items = []
                for s in syms_raw:
                    s_str = str(s).strip()
                    if not s_str:
                        continue
                    if "::" in s_str:
                        sp, ss = s_str.split("::", 1)
                        items.append((sp.strip(), ss.strip(), r_raw))
                    else:
                        items.append((p_raw, s_str, r_raw))
            else:
                unresolved_invalid.append({"test_id": p_raw, "error": "MISSING_SYMBOLS_LIST"})
                continue
        else:
            continue

        for rel_p, sym, reason in items:
            orig_tid = f"{rel_p}::{sym}"
            err = _validate_single_test_identity(repo, orig_tid)
            final_p, final_sym = rel_p, sym

            if err == "SOURCE_TEST_NOT_FOUND":
                if graph is None:
                    graph = repo_graph.build_or_load_repo_test_graph(repo)
                mro_tid, mro_kind = repo_graph.resolve_inherited_test_identity(graph, orig_tid)
                if mro_tid and _validate_single_test_identity(repo, mro_tid) is None:
                    final_p, final_sym = mro_tid.split("::", 1)
                    auto_resolved.append({"from": orig_tid, "to": mro_tid, "resolution": mro_kind or "BASE_MRO"})
                    err = None
                elif "." not in sym and (repo / rel_p).is_file():
                    defs = collect_test_defs(repo, rel_p)
                    leaf_matches = [d["symbol"] for d in defs if d["symbol"].rsplit(".", 1)[-1] == sym]
                    if len(leaf_matches) == 1:
                        cand_tid = f"{rel_p}::{leaf_matches[0]}"
                        if _validate_single_test_identity(repo, cand_tid) is None:
                            final_sym = leaf_matches[0]
                            auto_resolved.append({"from": orig_tid, "to": cand_tid, "resolution": "UNIQUE_CLASS_SCOPE_IN_FILE"})
                            err = None
                elif "." in sym and (repo / rel_p).is_file():
                    bare_leaf = sym.rsplit(".", 1)[-1]
                    defs = collect_test_defs(repo, rel_p)
                    exact_bare = [d["symbol"] for d in defs if d["symbol"] == bare_leaf]
                    all_leaf = [d["symbol"] for d in defs if d["symbol"].rsplit(".", 1)[-1] == bare_leaf]
                    if len(exact_bare) == 1 and len(all_leaf) == 1:
                        cand_tid = f"{rel_p}::{bare_leaf}"
                        if _validate_single_test_identity(repo, cand_tid) is None:
                            final_sym = bare_leaf
                            auto_resolved.append({"from": orig_tid, "to": cand_tid, "resolution": "UNIQUE_TOPLEVEL_FUNCTION_IN_FILE"})
                            err = None

            if err is not None:
                unresolved_invalid.append({"test_id": orig_tid, "error": err})
                continue

            final_tid = f"{final_p}::{final_sym}"
            if final_tid not in seen_ids:
                seen_ids.add(final_tid)
                by_path_syms[final_p].append(final_sym)
            if reason and reason not in by_path_reasons[final_p]:
                by_path_reasons[final_p].append(reason)

    spec_card: dict[str, Any] = {}
    if args.spec_card and Path(args.spec_card).is_file():
        try:
            spec_card = json.loads(Path(args.spec_card).read_text(encoding="utf-8"))
        except Exception:
            spec_card = {}

    clause_mode_arg = getattr(args, "clause_mode", None) or "auto"
    is_v46b_clause_mode = (
        clause_mode_arg == "v46b"
        or (clause_mode_arg == "auto" and spec_card.get("schema") == clause_card_v46.CLAUSE_CARD_SCHEMA_B)
    )

    decisions_dir_val = getattr(args, "decisions_dir", None) or os.environ.get("SDD_FV_DECISIONS_DIR")
    unrecorded_selected: list[str] = []
    if not unresolved_invalid and decisions_dir_val:
        unrecorded_selected = clause_card_v46.check_selected_recorded_in_decisions(Path(decisions_dir_val), seen_ids)

    not_reviewed_clauses: list[dict[str, str]] = []
    clause_inconsistencies: list[str] = []
    must_audit_uninspected: list[dict[str, str]] = []

    if is_v46b_clause_mode:
        if not unresolved_invalid:
            cr_override: dict[str, Any] | None = None
            cr_arg = getattr(args, "clause_reviews_json", None)
            if cr_arg:
                try:
                    cr_p = Path(cr_arg)
                    cr_override = json.loads(cr_p.read_text(encoding="utf-8")) if cr_p.is_file() else json.loads(cr_arg)
                except Exception as exc:
                    clause_inconsistencies.append(f"CLAUSE_REVIEWS_JSON_INVALID: {exc}")
            nr, inc = clause_card_v46.check_clause_review_completion(spec_card, raw_doc, cr_override, seen_ids)
            not_reviewed_clauses.extend(nr)
            clause_inconsistencies.extend(inc)
    elif not seen_ids and not unresolved_invalid and not args.allow_empty_after_audit:
        high_prio = {
            "EXACT_LITERAL_OR_PHRASE_HIT",
            "MARKER_OR_VERSION_GUARD",
            "INTERCEPT_HAZARD",
            "STRING_MODULE_PATH",
            "NAMESPACE_DICT_INTROSPECTION",
            "CROSS_FILE_BASE_SUITE",
            "TOP_CANONICAL_OR_PARAMETRIZED_HOME",
            "TOP_CANONICAL_OR_PARAMETRIZE_HOME",
        }
        seen_ma_guard: set[str] = set()
        for ma in (spec_card.get("must_audit_candidates") or [])[:5]:
            if isinstance(ma, dict) and ma.get("test_id") and ma.get("source") in high_prio:
                tid_ma = str(ma["test_id"])
                if tid_ma not in seen_ma_guard:
                    seen_ma_guard.add(tid_ma)
                    must_audit_uninspected.append({"test_id": tid_ma, "source": str(ma["source"])})
        for fp in (spec_card.get("candidate_files_and_siblings") or [])[:3]:
            for sm in (fp.get("sibling_matrix") or [])[:2]:
                tid_sm = str(sm.get("id", ""))
                role_sm = str(sm.get("caller_role", ""))
                if (
                    tid_sm
                    and tid_sm not in seen_ma_guard
                    and role_sm in {"DIRECT_SYMBOL_OWNER", "PARAMETRIZED_CONTRACT_TABLE"}
                    and len(must_audit_uninspected) < 5
                ):
                    seen_ma_guard.add(tid_sm)
                    must_audit_uninspected.append({"test_id": tid_sm, "source": role_sm})

    mass_sweep_warning: dict[str, Any] | None = None
    max_default_selected = 45
    if not unresolved_invalid and not getattr(args, "allow_mass_sweep", False) and len(seen_ids) > max_default_selected:
        top_files = sorted(
            ((len(syms), p_rel) for p_rel, syms in by_path_syms.items()),
            reverse=True,
        )[:5]
        mass_sweep_warning = {
            "selected_count": len(seen_ids),
            "threshold": max_default_selected,
            "largest_files": [{"path": p_rel, "count": cnt} for cnt, p_rel in top_files],
        }

    ok = (
        (len(unresolved_invalid) == 0)
        and (len(unrecorded_selected) == 0)
        and (len(not_reviewed_clauses) == 0)
        and (len(clause_inconsistencies) == 0)
        and (len(must_audit_uninspected) == 0)
        and (mass_sweep_warning is None)
    )
    out_doc = {
        "candidates": [
            {
                "path": p_rel,
                "symbols": by_path_syms[p_rel],
                "reason": "; ".join(by_path_reasons[p_rel])[:280] or "verified against contract",
            }
            for p_rel in sorted(by_path_syms.keys())
        ]
    }
    if ok and args.out_draft:
        od = Path(args.out_draft)
        od.parent.mkdir(parents=True, exist_ok=True)
        od.write_text(json.dumps(out_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    status = "RESOLVED_OK"
    fix_hint = None
    if unresolved_invalid:
        status = "INVALID_TEST_IDENTITIES"
        fix_hint = "Fix or drop unresolved_invalid_ids before contract.py save."
    elif unrecorded_selected:
        status = "UNRECORDED_SELECTED_DECISIONS"
        fix_hint = (
            "Persist all selected candidates in candidate-decisions.json via "
            "`python3 /run/detect-tools/decisions.py save-batch` (state='selected') before finalizing."
        )
    elif clause_inconsistencies:
        status = "CLAUSE_REVIEW_INCONSISTENT"
        fix_hint = "; ".join(clause_inconsistencies)
    elif not_reviewed_clauses:
        status = "UNREVIEWED_REQUIREMENT_CLAUSES"
        missing_cids = ", ".join(c["clause"] for c in not_reviewed_clauses)
        fix_hint = (
            f"Requirement clauses still NOT_REVIEWED: [{missing_cids}]. "
            "Merge into ONE targeted verification pass for those clauses (expand Trigger-aligned Base methods or run 1 targeted search if DISCOVERY_GAP), "
            "then include `\"clause_reviews\": {\"C1\": \"SELECTED\" | \"NO_METHOD_EDIT\" | \"UNRESOLVED_AFTER_REVIEW\", ...}` in /tmp/draft.json "
            "(never pad bogus candidates just to clear a clause; empty [] is valid once all clauses reach NO_METHOD_EDIT / UNRESOLVED_AFTER_REVIEW)."
        )
    elif must_audit_uninspected:
        status = "EMPTY_DRAFT_CHECK_MUST_AUDIT_FIRST"
        fix_hint = (
            "Empty draft blocked: inspect must_audit_before_empty in Base tests. "
            "Remember Mode-B & 2-T1: legacy assertions passing NEVER justifies [] when an existing "
            "DIRECT_SYMBOL_OWNER, PARAMETRIZED_CONTRACT_TABLE, Base* suite, or exact-phrase docstring test "
            "covers the target symbol! Re-run with --allow-empty-after-audit ONLY if every listed candidate is genuinely unrelated."
        )
    elif mass_sweep_warning is not None:
        status = "MASS_SWEEP_SANITY_CHECK"
        fix_hint = (
            f"Selected {len(seen_ids)} methods (> {max_default_selected}), indicating an unfiltered whole-file/suite dump. "
            "Prune /tmp/draft.json down to ONLY methods that directly call, configure, or assert the changed symbol/contract "
            "(exclude unrelated sibling tests in those files), or pass --allow-mass-sweep ONLY if every single method has a verified direct AST breakage."
        )

    resp_payload: dict[str, Any] = {
        "version": FV_VERSION,
        "ok": ok,
        "status": status,
        "selected_count": len(seen_ids),
        "auto_resolved": auto_resolved,
        "unresolved_invalid_ids": unresolved_invalid,
        "must_audit_before_empty": must_audit_uninspected,
        "mass_sweep_warning": mass_sweep_warning,
        "fix_hint": fix_hint,
        "out_draft": str(args.out_draft) if (ok and args.out_draft) else None,
    }
    if unrecorded_selected:
        resp_payload["unrecorded_selected_ids"] = unrecorded_selected
    if is_v46b_clause_mode:
        resp_payload["not_reviewed_clauses"] = not_reviewed_clauses
        if clause_inconsistencies:
            resp_payload["clause_inconsistencies"] = clause_inconsistencies

    _emit_simple(resp_payload, args.max_bytes)
    return 0 if ok else 2


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--runtime", default=argparse.SUPPRESS, help="Path to offline fv-runtime site-packages")
    common.add_argument("--max-bytes", type=int, default=argparse.SUPPRESS, help="UTF-8 output cap (1024..12000)")

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", parents=[common])

    p_ast = sub.add_parser("ast-scope", parents=[common])
    p_ast.add_argument("--repository", required=True)
    p_ast.add_argument("--paths", default=None, help="Comma-separated test paths or globs (e.g. 'tests/*client*')")
    p_ast.add_argument("--modules", default=None, help="Comma-separated dotted module patterns")
    p_ast.add_argument("--from-pyproject-untyped", action="store_true")
    p_ast.add_argument("--module-prefix", default="tests.")
    p_ast.add_argument("--summarize-by-file", action="store_true", help="Return per-file AST structural & typing profile")
    p_ast.add_argument("--only-untyped", action="store_true")
    p_ast.add_argument("--only-unconstrained-mocks", action="store_true", help="Filter tests using Mock/MagicMock/AsyncMock without spec/spec_set")
    p_ast.add_argument("--calls", default=None, help="Comma-separated called symbol names")
    p_ast.add_argument("--decorator", default=None, help="Comma-separated decorator names")
    p_ast.add_argument("--name-regex", default=None)
    p_ast.add_argument("--offset", type=int, default=0)
    p_ast.add_argument("--limit", type=int, default=None)

    p_mypy = sub.add_parser("mypy-diff", parents=[common])
    p_mypy.add_argument("--repository", required=True)
    p_mypy.add_argument("--paths", default=None, help="Comma-separated test paths or globs")
    p_mypy.add_argument("--modules", default=None, help="Comma-separated dotted module patterns")
    p_mypy.add_argument("--override-module-setting", default=None, help="Standard mypy per-module overrides, e.g. check_untyped_defs=true or disallow_untyped_defs=true")
    p_mypy.add_argument("--mypy-arg", action="append", default=None, help="Repeatable standard mypy CLI flag, e.g. --mypy-arg=--check-untyped-defs")
    p_mypy.add_argument("--enable-untyped-modules", default=None)
    p_mypy.add_argument("--flip-pyproject-untyped", action="store_true")
    p_mypy.add_argument("--module-prefix", default="tests.")
    p_mypy.add_argument("--config-file", default=None)
    p_mypy.add_argument("--stub-dir", default=None)
    p_mypy.add_argument("--ignore-missing-imports", action="store_true")
    p_mypy.add_argument("--section", choices=("all", "direct", "helper", "non_test"), default="all")
    p_mypy.add_argument("--offset", type=int, default=0)
    p_mypy.add_argument("--limit", type=int, default=None)
    p_mypy.add_argument("--timeout", type=int, default=30)

    p_z3 = sub.add_parser("z3-verify", parents=[common])
    p_z3.add_argument("--repository", required=True)
    p_z3.add_argument("--spec", default=None, help="Python Z3 spec script defining build_spec(z3)")
    p_z3.add_argument("--json-spec", default=None, help="Declarative Partial Contract JSON file")
    p_z3.add_argument("--offset", type=int, default=0)
    p_z3.add_argument("--limit", type=int, default=None)
    p_z3.add_argument("--timeout", type=int, default=10)

    p_rc = sub.add_parser("repo-constraints", parents=[common])
    p_rc.add_argument("--repository", required=True)
    p_rc.add_argument("--anchors", default="", help="Comma-separated target symbols, dotted modules, or version numbers")
    p_rc.add_argument("--paths", default=None, help="Optional comma-separated candidate test paths or globs")

    p_csc = sub.add_parser("compile-spec-card", parents=[common])
    p_csc.add_argument("--repository", required=True)
    p_csc.add_argument("--anchors-json", default=None, help="Path to /tmp/anchors.json")
    p_csc.add_argument("--prod-symbols", default=None, help="Comma-separated path::symbol or path production anchors")
    p_csc.add_argument("--planned-calls", default=None, help="Optional comma-separated newly introduced syscalls/collaborators")
    p_csc.add_argument("--anchors", default="", help="Optional comma-separated extra keywords/config keys/versions")
    p_csc.add_argument("--literal-phrases", default="", help="Optional |- or ,-separated exact case-sensitive literal phrases/messages to scan across tests")
    p_csc.add_argument("--paths", default=None, help="Optional comma-separated candidate test paths or globs")
    p_csc.add_argument("--stage1-route", default=None)
    p_csc.add_argument("--card-mode", choices=("legacy", "v46a", "v46b"), default=None, help="Card schema mode (legacy, v46a, or v46b)")
    p_csc.add_argument("--clauses-json", default=None, help="Optional JSON file or inline JSON defining clauses [{clause, target, triggers, expected_terms}]")
    p_csc.add_argument("--triggers", default="", help="Optional comma-separated trigger condition keywords")
    p_csc.add_argument("--expected-terms", default="", help="Optional comma-separated expected outcome keywords")
    p_csc.add_argument("--observed-ids", default="", help="Optional comma-separated path::symbol test IDs discovered during independent search")
    p_csc.add_argument("--out-card", default="/tmp/compiled_spec_card.json")
    p_csc.add_argument("--no-repo-graph", action="store_true", help="Ablation flag disabling 3-layer cross-file RepoTestGraph")

    p_sc = sub.add_parser("show-card", parents=[common])
    p_sc.add_argument("--card", default="/tmp/compiled_spec_card.json")
    p_sc.add_argument("--clause", default=None)
    p_sc.add_argument("--cursor", default=None, help="Pagination cursor e.g. C1:offset=6")
    p_sc.add_argument("--expand-weak", default=None, help="Weak category name e.g. name_or_lexical_only, marker_only, indirect_coupling_only")
    p_sc.add_argument("--offset", type=int, default=0)
    p_sc.add_argument("--limit", type=int, default=10)

    p_va = sub.add_parser("verify-assertions", parents=[common])
    p_va.add_argument("--repository", required=True)
    p_va.add_argument("--tests", required=True, help="Comma-separated path::symbol test identities")
    p_va.add_argument("--expect-exception", default=None)
    p_va.add_argument("--sample-new-error-message", default=None)
    p_va.add_argument("--changed-param", default=None)
    p_va.add_argument("--new-warning", default=None)
    p_va.add_argument("--target-call", default=None)
    p_va.add_argument("--new-mock-attr", default=None)

    p_ad = sub.add_parser("audit-draft", parents=[common])
    p_ad.add_argument("--repository", required=True)
    p_ad.add_argument("--ledger", required=True, help="Path to /tmp/clause_ledger.json")
    p_ad.add_argument("--spec-card", default="/tmp/compiled_spec_card.json")
    p_ad.add_argument("--out-draft", default="/tmp/audited_draft.json")
    p_ad.add_argument("--planning-dir", default="/workspace/openspec/changes")
    p_ad.add_argument("--auto-prune-s1", action="store_true")
    p_ad.add_argument("--no-short-circuit", action="store_true", help="Ablation flag disabling Rule S1 & S2 short-circuit gates")

    p_rd = sub.add_parser("resolve-draft", parents=[common])
    p_rd.add_argument("--repository", required=True)
    p_rd.add_argument("--in-draft", required=True, help="Input contract.py-format draft JSON")
    p_rd.add_argument("--out-draft", default="/tmp/resolved_draft.json", help="Validated & MRO-resolved draft JSON")
    p_rd.add_argument("--spec-card", default="/tmp/compiled_spec_card.json")
    p_rd.add_argument("--clause-mode", choices=("auto", "legacy", "v46b"), default="auto")
    p_rd.add_argument("--clause-reviews-json", default=None, help="Optional JSON file or inline JSON mapping clause IDs to review terminal states")
    p_rd.add_argument("--decisions-dir", default=None, help="Optional planning directory containing .detect-progress/candidate-decisions.json")
    p_rd.add_argument("--allow-empty-after-audit", action="store_true")
    p_rd.add_argument("--allow-mass-sweep", action="store_true")

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if not hasattr(args, "runtime"):
        args.runtime = None
    if not hasattr(args, "max_bytes"):
        args.max_bytes = DEFAULT_MAX_BYTES

    dispatch = {
        "selftest": cmd_selftest,
        "ast-scope": cmd_ast_scope,
        "mypy-diff": cmd_mypy_diff,
        "z3-verify": cmd_z3_verify,
        "repo-constraints": cmd_repo_constraints,
        "compile-spec-card": cmd_compile_spec_card,
        "show-card": cmd_show_card,
        "verify-assertions": cmd_verify_assertions,
        "audit-draft": cmd_audit_draft,
        "resolve-draft": cmd_resolve_draft,
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
