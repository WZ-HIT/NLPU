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

sys.dont_write_bytecode = True

FV_VERSION = "public-fv-v3.0"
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
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
