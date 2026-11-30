#!/usr/bin/env python3
"""Read-only, offline, byte-bounded formal verification helper CLI (Phase 0).

Design constraints aligned with NLPU public_detect & ti_toolkit:
- Never modifies --repository (/workspace); all temp files & caches live under /tmp.
- Never runs tests, installs packages, or reads host labels/diffs/context.
- Respects SDD_AGENT_NO_TESTS=1 (never imports pytest/unittest/pip/tox).
- Strict timeout, UTF-8 byte cap, and offset pagination to protect 100k rollout budgets.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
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

FV_VERSION = "public-fv-v1"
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
    """Binary-search the maximum prefix of full_slice that keeps base_payload <= cap."""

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
    """Emit payload strictly <= cap, filling sections in priority order with pagination metadata.

    sections: list of (field_name, sliced_items_from_offset, offset, full_total)
    ordered from HIGHEST priority to LOWEST priority.
    """
    cap = max(MIN_MAX_BYTES, min(max_bytes, MAX_BYTES_CEILING))
    out = dict(payload)
    pagination: dict[str, Any] = {}
    out["pagination"] = pagination
    # Set worst-case length metadata BEFORE binary search ("false" is 1 byte longer than "true").
    out["truncated"] = False
    out["max_bytes"] = cap

    # Initialize all requested sections to empty first so metadata fits cleanly.
    for key, _items, offset, total in sections:
        out[key] = []
        pagination[key] = {
            "offset": offset,
            "returned": 0,
            "total": total,
            "next_offset": offset if offset < total else None,
            "has_more": offset < total,
        }

    # Drop optional bulky maps (like by_file) if base payload alone already exceeds cap.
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

    def walk(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk(node.body, (*scope, node.name))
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
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Call):
                            if isinstance(sub.func, ast.Name):
                                calls.add(sub.func.id)
                            elif isinstance(sub.func, ast.Attribute):
                                calls.add(sub.func.attr)
                    found.append(
                        {
                            "id": f"{rel_path}::{symbol}",
                            "path": rel_path,
                            "symbol": symbol,
                            "lineno": node.lineno,
                            "end_lineno": node.end_lineno or node.lineno,
                            "is_typed": is_typed,
                            "decorators": decorators,
                            "calls": sorted(calls),
                        }
                    )

    walk(tree.body)
    return found


def iter_test_files(repo_root: Path, prefixes: list[str] | None = None) -> list[str]:
    roots = [d for d in ("tests", "test", "testing") if (repo_root / d).is_dir()]
    files: list[str] = []
    for root_name in roots:
        for path in sorted((repo_root / root_name).rglob("*.py")):
            if path.is_symlink():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if prefixes and not any(
                rel == p or rel.startswith(p.rstrip("/") + "/") or fnmatch.fnmatch(rel, p) for p in prefixes
            ):
                continue
            files.append(rel)
    return files


def resolve_mypy_modules_to_paths(repo_root: Path, module_patterns: list[str]) -> list[str]:
    matched: set[str] = set()
    all_tests = iter_test_files(repo_root)
    for rel in all_tests:
        mod = rel[:-3].replace("/", ".")
        if mod.endswith(".__init__"):
            mod = mod[:-9]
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
            stdout, stderr, rc = mypy_api.run(
                [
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

    all_defs: list[dict[str, Any]] = []
    for rel in files:
        all_defs.extend(collect_test_defs(repo, rel))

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
        if call_filter and not (call_filter & set(item["calls"])):
            continue
        if dec_filter and not (dec_filter & set(item["decorators"])):
            continue
        if name_re and not name_re.search(item["id"]):
            continue
        matched.append(
            {
                "id": item["id"],
                "lines": f"{item['lineno']}-{item['end_lineno']}",
                "is_typed": item["is_typed"],
            }
        )

    offset = max(0, args.offset)
    sliced = matched[offset : offset + args.limit] if args.limit is not None else matched[offset:]
    by_file = Counter(m["id"].split("::", 1)[0] for m in matched)

    payload: dict[str, Any] = {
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


def _build_temp_mypy_config(
    repo: Path,
    td: Path,
    *,
    enable_untyped_modules: list[str],
    extra_ini: str | None,
) -> Path | None:
    pyproject = repo / "pyproject.toml"
    if not pyproject.is_file() and not extra_ini:
        return None
    if extra_ini:
        cfg = td / "mypy_override.ini"
        cfg.write_text(extra_ini, encoding="utf-8")
        return cfg

    raw_text = pyproject.read_text(encoding="utf-8")
    if not enable_untyped_modules:
        cfg = td / "pyproject.toml"
        cfg.write_text(raw_text, encoding="utf-8")
        return cfg

    data = tomllib.loads(raw_text)
    mypy_cfg = data.get("tool", {}).get("mypy", {})
    lines = ["[mypy]"]
    for k, v in mypy_cfg.items():
        if k == "overrides":
            continue
        if isinstance(v, bool):
            lines.append(f"{k} = {'True' if v else 'False'}")
        elif isinstance(v, list):
            lines.append(f"{k} = {', '.join(str(x) for x in v)}")
        else:
            lines.append(f"{k} = {v}")
    target_set = set(enable_untyped_modules)
    for ov in mypy_cfg.get("overrides", []):
        mods = ov.get("module", [])
        if isinstance(mods, str):
            mods = [mods]
        if ov.get("check_untyped_defs") is False:
            remaining = [m for m in mods if m not in target_set]
            flipped = [m for m in mods if m in target_set]
            if remaining:
                lines.append(f"\n[mypy-{','.join(remaining)}]")
                for ok_k, ok_v in ov.items():
                    if ok_k == "module":
                        continue
                    lines.append(f"{ok_k} = {'True' if ok_v is True else 'False' if ok_v is False else ok_v}")
            if flipped:
                lines.append(f"\n[mypy-{','.join(flipped)}]")
                for ok_k, ok_v in ov.items():
                    if ok_k == "module":
                        continue
                    val = True if ok_k == "check_untyped_defs" else ok_v
                    lines.append(f"{ok_k} = {'True' if val is True else 'False' if val is False else val}")
        else:
            lines.append(f"\n[mypy-{','.join(mods)}]")
            for ok_k, ok_v in ov.items():
                if ok_k == "module":
                    continue
                lines.append(f"{ok_k} = {'True' if ok_v is True else 'False' if ok_v is False else ok_v}")
    cfg = td / "mypy_flipped.ini"
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


def cmd_mypy_diff(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    rt = _attach_runtime(args.runtime)
    repo = Path(args.repository).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1

    enable_mods: list[str] = []
    if args.flip_pyproject_untyped:
        enable_mods = extract_pyproject_mypy_untyped_modules(repo, args.module_prefix)
    elif args.enable_untyped_modules:
        enable_mods = [m.strip() for m in args.enable_untyped_modules.split(",") if m.strip()]

    if args.paths:
        target_files = iter_test_files(repo, [p.strip() for p in args.paths.split(",") if p.strip()])
    elif enable_mods:
        target_files = resolve_mypy_modules_to_paths(repo, enable_mods)
    else:
        _emit_simple(
            {
                "version": FV_VERSION,
                "ok": False,
                "error": "MISSING_SCOPE: specify --paths, --enable-untyped-modules, or --flip-pyproject-untyped",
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

    # Reuse a deterministic /tmp cache directory across paginated calls so page 2/3 are fast.
    cache_key = hashlib.sha256(
        json.dumps(
            {
                "repo": str(repo),
                "mods": enable_mods,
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
        cfg_path = _build_temp_mypy_config(repo, td, enable_untyped_modules=enable_mods, extra_ini=extra_ini)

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

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(repo),
                env=env,
                capture_output=True,
                text=True,
                timeout=args.timeout,
            )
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
        entry = {
            "id": tid,
            "error_count": len(errs),
            "codes": codes,
            "sample": f"L{errs[0]['line']} [{errs[0]['code']}] {errs[0]['msg']}",
        }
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


def cmd_z3_verify(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    _attach_runtime(args.runtime)
    repo = Path(args.repository).resolve()
    spec_path = Path(args.spec).resolve()
    if not repo.is_dir():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"REPOSITORY_NOT_FOUND: {repo}"}, args.max_bytes)
        return 1
    if not spec_path.is_file():
        _emit_simple({"version": FV_VERSION, "ok": False, "error": f"SPEC_NOT_FOUND: {spec_path}"}, args.max_bytes)
        return 1

    import z3

    z3.set_param("timeout", max(1000, int(args.timeout * 1000)))

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise _SpecTimeout(f"Z3_SPEC_TIMEOUT_{args.timeout}s")

    prev_handler = signal.signal(signal.SIGALRM, _on_alarm)
    signal.alarm(max(1, int(args.timeout)))
    try:
        ns = runpy.run_path(str(spec_path))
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
    payload = {
        "version": FV_VERSION,
        "ok": True,
        "gate": "PASSED_PREFIX_DISCRIMINATION",
        "prefix_diff_witness": str(diff_witness)[:200],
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


def build_parser() -> argparse.ArgumentParser:
    # Shared options accepted BOTH before and after subcommand for LLM ergonomics.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--runtime", default=argparse.SUPPRESS, help="Path to offline fv-runtime site-packages")
    common.add_argument("--max-bytes", type=int, default=argparse.SUPPRESS, help="UTF-8 output cap (1024..12000)")

    parser = argparse.ArgumentParser(description=__doc__, parents=[common])
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("selftest", parents=[common])

    p_ast = sub.add_parser("ast-scope", parents=[common])
    p_ast.add_argument("--repository", required=True)
    p_ast.add_argument("--paths", default=None, help="Comma-separated test paths or globs")
    p_ast.add_argument("--modules", default=None, help="Comma-separated dotted module patterns")
    p_ast.add_argument("--from-pyproject-untyped", action="store_true")
    p_ast.add_argument("--module-prefix", default="tests.")
    p_ast.add_argument("--only-untyped", action="store_true")
    p_ast.add_argument("--calls", default=None, help="Comma-separated called symbol names")
    p_ast.add_argument("--decorator", default=None, help="Comma-separated decorator names")
    p_ast.add_argument("--name-regex", default=None)
    p_ast.add_argument("--offset", type=int, default=0)
    p_ast.add_argument("--limit", type=int, default=None)

    p_mypy = sub.add_parser("mypy-diff", parents=[common])
    p_mypy.add_argument("--repository", required=True)
    p_mypy.add_argument("--paths", default=None)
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
    p_z3.add_argument("--spec", required=True)
    p_z3.add_argument("--offset", type=int, default=0)
    p_z3.add_argument("--limit", type=int, default=None)
    p_z3.add_argument("--timeout", type=int, default=10)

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
    }
    return dispatch[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
