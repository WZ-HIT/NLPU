"""Method-level pre-task (`base_sha`) dynamic execution coverage & 2-layer shared runtime bridge (RQ4).

Strictly operates on pre-task `base` repository snapshots (`RepoSourceIndex`) and either:
  (a) Pre-sealed `TEST_TRACE_BUNDLE` full-base dynamic trace artifacts (`test_body_only`), or
  (b) Targeted `test_body_only` `sys.setprofile` execution inside an isolated `--network none`
      pre-task environment.

Enforces four strict invariants aligned with the project's formal dynamic-evidence contract:
1. **Zero Oracle / Zero Temporal Leakage**: Never reads target diffs, post-base commits, or gold
   labels, and contains zero benchmark repository names or PR numbers.
2. **Test-Body-Only Profiling**: Captures production function calls strictly inside each test
   method's call body (excluding module import, `setUp`, `@pytest.fixture` setup, and `tearDown`)
   so shared initialization does not falsely couple hundreds of tests.
3. **Complete-Only Evidence & Non-Penalization of Unknowns**: Only `complete` test traces
   contribute `D1` (target production function -> covering tests) and `D2` (`P0` seed ->
   low-frequency shared runtime function -> partner test) edges. Methods with `partial`,
   `unavailable`, or `not_run` status are preserved as unknown without penalty or exclusion.
4. **Per-Instance Minimum Call Depth**: Call depth from the test body root is tracked per
   individual execution instance and aggregated via `min` across parameterized instances of the
   same source test method (never splicing paths across distinct execution instances).
"""
from __future__ import annotations

import ast
from collections import defaultdict
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any, Sequence
import warnings

from .implicit_constraints import (
    BaseProdImplicitSpec,
    extract_base_prod_implicit_spec,
    is_noise_symbol_token,
)
from .source_index import PORTABLE_TEST_RE, RepoSourceIndex
from .task_clues import TaskClues, extract_task_clues

DYNAMIC_BRIDGE_VERSION = "v55-rq4-dynamic-coverage-bridge-v1.0"

_PLUMBING_FUNC_LEAVES: frozenset[str] = frozenset({
    "__init__", "__new__", "__del__", "__repr__", "__str__", "__bytes__",
    "__hash__", "__eq__", "__ne__", "__lt__", "__le__", "__gt__", "__ge__",
    "__bool__", "__nonzero__", "__len__", "__iter__", "__next__", "next",
    "__getitem__", "__setitem__", "__delitem__", "__contains__",
    "__getattr__", "__getattribute__", "__setattr__", "__enter__", "__exit__",
    "__call__", "get", "set", "copy", "deepcopy", "items", "keys", "values",
    "update", "pop", "append", "extend", "clear", "lower", "upper", "strip",
    "split", "join", "format", "debug", "info", "warning", "log",
})


@dataclass
class TaskDynamicTraceLedger:
    """Method-level `test_body_only` dynamic coverage ledger for a single `base_sha` scope."""

    version: str
    source_kind: str  # "sealed_full_bundle" | "targeted_container_profile" | "inprocess_profile" | "unavailable"
    base_sha: str
    collection_status: str  # "ok" | "partial" | "unavailable"
    target_test_files: list[str]
    complete_test_count: int
    partial_test_count: int
    unavailable_test_count: int
    elapsed_seconds: float
    # test_id -> "complete" | "partial" | "unavailable"
    test_status_by_id: dict[str, str]
    # prod_def_id ("rel/prod.py::QualName") -> sorted list of COMPLETE test_ids
    production_to_tests: dict[str, list[str]]
    # complete test_id -> {prod_def_id: min_instance_call_depth}
    test_to_production_depths: dict[str, dict[str, int]]
    diagnostic_note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TaskDynamicTraceLedger":
        t2p_raw = data.get("test_to_production_depths") or {}
        t2p_clean: dict[str, dict[str, int]] = {
            str(tid): {str(pf): int(d) for pf, d in (pmap or {}).items()}
            for tid, pmap in t2p_raw.items()
        }
        p2t_raw = data.get("production_to_tests") or {}
        p2t_clean: dict[str, list[str]] = {
            str(pf): [str(t) for t in (tlist or [])]
            for pf, tlist in p2t_raw.items()
        }
        return cls(
            version=str(data.get("version") or DYNAMIC_BRIDGE_VERSION),
            source_kind=str(data.get("source_kind") or "unavailable"),
            base_sha=str(data.get("base_sha") or ""),
            collection_status=str(data.get("collection_status") or "unavailable"),
            target_test_files=[str(x) for x in (data.get("target_test_files") or [])],
            complete_test_count=int(data.get("complete_test_count") or 0),
            partial_test_count=int(data.get("partial_test_count") or 0),
            unavailable_test_count=int(data.get("unavailable_test_count") or 0),
            elapsed_seconds=float(data.get("elapsed_seconds") or 0.0),
            test_status_by_id={str(k): str(v) for k, v in (data.get("test_status_by_id") or {}).items()},
            production_to_tests=p2t_clean,
            test_to_production_depths=t2p_clean,
            diagnostic_note=str(data.get("diagnostic_note") or ""),
        )


@dataclass
class DynamicCoverageHit:
    test_id: str
    bridge_channel: str  # "D1_target_exec" | "D2_p0_shared_exec"
    focal_prod_def: str
    covering_test_count: int
    min_call_depth: int
    seed_test_id: str
    dynamic_score: float
    summary_tag: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def make_unavailable_dynamic_ledger(base_sha: str, reason: str = "") -> TaskDynamicTraceLedger:
    return TaskDynamicTraceLedger(
        version=DYNAMIC_BRIDGE_VERSION,
        source_kind="unavailable",
        base_sha=base_sha,
        collection_status="unavailable",
        target_test_files=[],
        complete_test_count=0,
        partial_test_count=0,
        unavailable_test_count=0,
        elapsed_seconds=0.0,
        test_status_by_id={},
        production_to_tests={},
        test_to_production_depths={},
        diagnostic_note=reason,
    )


def _field_val(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        val = obj.get(key, default)
        return default if val is None else val
    val = getattr(obj, key, default)
    return default if val is None else val


def build_tracer_symbol_interval_map(index: RepoSourceIndex) -> dict[str, Any]:
    """Build language-level `(rel_path, start_line, end_line) -> canonical_def_id` intervals from `RepoSourceIndex`."""
    prod_by_file: dict[str, list[list[Any]]] = defaultdict(list)
    test_by_file: dict[str, list[list[Any]]] = defaultdict(list)

    # 1. Canonical test definitions from `index.tests_by_id` (supports dict or dataclass entries)
    for tid, trec in index.tests_by_id.items():
        rel_p = str(_field_val(trec, "rel_path", "") or tid.split("::", 1)[0]).strip("/")
        l_start = int(_field_val(trec, "lineno", 0) or _field_val(trec, "start_line", 0) or 0)
        l_end = int(_field_val(trec, "end_lineno", 0) or _field_val(trec, "end_line", 0) or l_start)
        leaf = str(_field_val(trec, "leaf", "") or tid.rsplit("::", 1)[-1].rsplit(".", 1)[-1])
        qual = str(_field_val(trec, "qual_name", "") or (tid.split("::", 1)[1] if "::" in tid else leaf))
        if rel_p and l_start > 0:
            test_by_file[rel_p].append([l_start, max(l_start, l_end), leaf, qual, tid])

    # 2. Fast path: directly use `index.prod_by_leaf_lower` pre-indexed production functions & methods
    prod_leaf_map = getattr(index, "prod_by_leaf_lower", None) or {}
    seen_defs: set[str] = set()
    for sym_list in prod_leaf_map.values():
        for srec in sym_list or ():
            kind = str(_field_val(srec, "kind", ""))
            if kind not in {"function", "method"}:
                continue
            rel_p = str(_field_val(srec, "rel_path", "")).strip("/")
            qual = str(_field_val(srec, "qual_name", ""))
            s_ln = int(_field_val(srec, "lineno", 0) or 0)
            e_ln = int(_field_val(srec, "end_lineno", 0) or s_ln)
            if not rel_p or not qual or s_ln <= 0 or PORTABLE_TEST_RE.search(rel_p):
                continue
            def_id = f"{rel_p}::{qual}"
            if def_id in seen_defs:
                continue
            seen_defs.add(def_id)
            # Allow up to 3 lines above `def` for decorator firstlineno in CPython code objects
            prod_by_file[rel_p].append([max(1, s_ln - 3), max(s_ln, e_ln), def_id, s_ln])

    # Fallback AST scan only if `prod_by_leaf_lower` was unpopulated
    if not seen_defs:
        repo_root = Path(index.repo_root)
        file_hashes = getattr(index, "file_hashes", None) or {}
        cand_files = (
            [rp for rp in file_hashes.keys() if str(rp).endswith(".py")]
            if file_hashes
            else [
                p.relative_to(repo_root).as_posix()
                for p in repo_root.rglob("*.py")
                if "/." not in f"/{p.relative_to(repo_root).as_posix()}"
            ]
        )
        for rel_p in sorted(cand_files):
            if PORTABLE_TEST_RE.search(rel_p):
                continue
            fp = repo_root / rel_p
            if not fp.is_file():
                continue
            try:
                src = fp.read_text(encoding="utf-8", errors="replace")
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    tree = ast.parse(src)
            except (OSError, SyntaxError):
                continue

            def _walk_defs(body: Sequence[ast.stmt], prefix: str) -> None:
                for stmt in body:
                    if isinstance(stmt, ast.ClassDef):
                        nxt_p = f"{prefix}.{stmt.name}" if prefix else stmt.name
                        _walk_defs(stmt.body, nxt_p)
                    elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                        s_ln = min(
                            [stmt.lineno, *(getattr(d, "lineno", stmt.lineno) for d in stmt.decorator_list)]
                        )
                        e_ln = int(getattr(stmt, "end_lineno", None) or stmt.lineno)
                        prod_by_file[rel_p].append([s_ln, max(s_ln, e_ln), f"{rel_p}::{qual}", stmt.lineno])

            _walk_defs(tree.body, "")

    clean_prod_by_file: dict[str, list[list[Any]]] = {}
    for rel_p, rows in prod_by_file.items():
        # Sort tightest span first so methods/nested defs beat outer containers
        rows.sort(key=lambda r: (int(r[1]) - int(r[3]), int(r[3])))
        clean_prod_by_file[rel_p] = [[int(r[0]), int(r[1]), str(r[2])] for r in rows]
    for rel_p in test_by_file:
        test_by_file[rel_p].sort(key=lambda r: (int(r[0]), int(r[1])))

    return {
        "prod_defs_by_file": clean_prod_by_file,
        "test_defs_by_file": dict(test_by_file),
    }


def load_sealed_trace_bundle_ledger(
    *,
    bundle_manifest_path: Path,
    base_sha: str,
    index: RepoSourceIndex | None = None,
) -> TaskDynamicTraceLedger:
    """Load an already-sealed `TEST_TRACE_BUNDLE` (`indexes/production-to-tests.json` & `test-to-production.json`)."""
    bdir = bundle_manifest_path.parent
    p2t_p = bdir / "indexes/production-to-tests.json"
    t2p_p = bdir / "indexes/test-to-production.json"
    idx_json_p = bdir / "index.json"
    if not p2t_p.is_file() or not t2p_p.is_file():
        return make_unavailable_dynamic_ledger(base_sha, "missing_bundle_indexes")

    p2t_raw = json.loads(p2t_p.read_text(encoding="utf-8"))
    t2p_raw = json.loads(t2p_p.read_text(encoding="utf-8"))
    status_by_tid: dict[str, str] = {}
    complete_cnt = partial_cnt = unavail_cnt = 0

    if idx_json_p.is_file():
        try:
            idoc = json.loads(idx_json_p.read_text(encoding="utf-8"))
            methods_raw = idoc.get("methods") or idoc.get("tests") or {}
            if isinstance(methods_raw, dict):
                for tid, minfo in methods_raw.items():
                    st = str((minfo.get("coverage_status") if isinstance(minfo, dict) else minfo) or "complete")
                    status_by_tid[str(tid)] = st
            elif isinstance(methods_raw, list):
                for minfo in methods_raw:
                    if isinstance(minfo, dict) and minfo.get("source_test_id"):
                        status_by_tid[str(minfo["source_test_id"])] = str(
                            minfo.get("coverage_status") or minfo.get("status") or "complete"
                        )
        except (OSError, ValueError):
            pass

    known_tests = set(index.tests_by_id.keys()) if index is not None else set()
    t2p_depths: dict[str, dict[str, int]] = {}
    for tid_k, pval in (t2p_raw or {}).items():
        tid = str(tid_k)
        st = status_by_tid.get(tid, "complete" if pval is not None else "unavailable")
        if st != "complete" or pval is None:
            status_by_tid[tid] = st if st != "complete" else "unavailable"
            continue
        status_by_tid[tid] = "complete"
        if isinstance(pval, dict):
            t2p_depths[tid] = {str(pf): int(d if isinstance(d, int) and d >= 1 else 2) for pf, d in pval.items()}
        elif isinstance(pval, list):
            t2p_depths[tid] = {str(pf): 2 for pf in pval}

    p2t_clean: dict[str, list[str]] = {}
    for pf_k, tlist in (p2t_raw or {}).items():
        if not isinstance(tlist, list):
            continue
        kept = [
            str(t)
            for t in tlist
            if status_by_tid.get(str(t), "complete") == "complete"
            and (not known_tests or str(t) in known_tests)
        ]
        if kept:
            p2t_clean[str(pf_k)] = sorted(set(kept))

    for tid_chk in (known_tests or set(status_by_tid.keys())):
        st = status_by_tid.get(tid_chk, "complete" if tid_chk in t2p_depths else "unavailable")
        status_by_tid[tid_chk] = st
        if st == "complete":
            complete_cnt += 1
        elif st == "partial":
            partial_cnt += 1
        else:
            unavail_cnt += 1

    return TaskDynamicTraceLedger(
        version=DYNAMIC_BRIDGE_VERSION,
        source_kind="sealed_full_bundle",
        base_sha=base_sha,
        collection_status="ok" if complete_cnt > 0 else "unavailable",
        target_test_files=[],
        complete_test_count=complete_cnt,
        partial_test_count=partial_cnt,
        unavailable_test_count=unavail_cnt,
        elapsed_seconds=0.0,
        test_status_by_id=status_by_tid,
        production_to_tests=p2t_clean,
        test_to_production_depths=t2p_depths,
        diagnostic_note="reused_sealed_full_bundle",
    )


# Python 2.7 & Python 3.8-3.13 compatible standalone `test_body_only` tracer script.
# Never uses f-strings or Py3-only syntax so legacy Python 2.7 test suites run natively.
UNIVERSAL_CONTAINER_TRACER_SCRIPT = r'''# -*- coding: utf-8 -*-
import io
import json
import os
import runpy
import signal
import sys
import threading
import time
import unittest


class _TestBodyTracer(object):
    def __init__(self, repo_root, prod_defs_by_file, test_defs_by_file, max_calls_per_instance=180000, max_sec_per_instance=2.5):
        self.repo_root = os.path.realpath(repo_root)
        self.repo_prefixes = [self.repo_root.rstrip(os.sep) + os.sep]
        if os.path.isdir("/ws_ro"):
            ws_rp = os.path.realpath("/ws_ro").rstrip(os.sep) + os.sep
            if ws_rp not in self.repo_prefixes:
                self.repo_prefixes.append(ws_rp)
        self.prod_defs_by_file = prod_defs_by_file
        self.test_defs_by_file = test_defs_by_file
        self.max_calls_per_instance = int(max_calls_per_instance)
        self.max_sec_per_instance = float(max_sec_per_instance)

        self.code_cache = {}
        self.qual_lookup = {}
        self.file_leaf_lookup = {}
        for rel_p, rows in test_defs_by_file.items():
            for row in rows:
                s_ln, e_ln, leaf, qual, tid = row
                self.qual_lookup[(rel_p, qual)] = tid
                self.file_leaf_lookup.setdefault((rel_p, leaf), []).append((int(s_ln), int(e_ln), qual, tid))

        self.active_tid = None
        self.active_prod_stack = []
        self.active_instance_depths = {}
        self.active_calls = 0
        self.active_t0 = 0.0
        self.active_truncated = False

        self.instance_counts = {}
        self.valid_counts = {}
        self.truncated_tids = set()
        self.errored_tids = set()
        self.min_depths_by_tid = {}

    def _rel_path(self, raw_filename):
        if not raw_filename:
            return None
        for cand_fn in (os.path.realpath(raw_filename), os.path.abspath(raw_filename)):
            for pfx in self.repo_prefixes:
                if cand_fn.startswith(pfx):
                    return cand_fn[len(pfx):].replace(os.sep, "/")
        return None

    def resolve_prod_code(self, code_obj):
        hit = self.code_cache.get(code_obj, False)
        if hit is not False:
            return hit
        rel = self._rel_path(getattr(code_obj, "co_filename", None))
        if not rel or rel not in self.prod_defs_by_file:
            self.code_cache[code_obj] = None
            return None
        ln = int(getattr(code_obj, "co_firstlineno", 0) or 0)
        resolved = None
        for row in self.prod_defs_by_file[rel]:
            if int(row[0]) <= ln <= int(row[1]):
                resolved = row[2]
                break
        self.code_cache[code_obj] = resolved
        return resolved

    def resolve_test_id(self, rel_file, cls_name, func_name, first_lineno):
        if rel_file:
            qual = "{0}.{1}".format(cls_name, func_name) if cls_name else func_name
            if (rel_file, qual) in self.qual_lookup:
                return self.qual_lookup[(rel_file, qual)]
            cands = self.file_leaf_lookup.get((rel_file, func_name)) or []
            if len(cands) == 1:
                return cands[0][3]
            for s_ln, e_ln, q_c, tid_c in cands:
                if first_lineno and abs(int(first_lineno) - s_ln) <= 6:
                    return tid_c
                if cls_name and q_c.endswith("{0}.{1}".format(cls_name, func_name)):
                    return tid_c
        return None

    def _profile_cb(self, frame, event, arg):
        if event == "call":
            self.active_calls += 1
            if self.active_calls > self.max_calls_per_instance:
                self.active_truncated = True
                sys.setprofile(None)
                return
            if (self.active_calls & 255) == 0 and (time.time() - self.active_t0) > self.max_sec_per_instance:
                self.active_truncated = True
                sys.setprofile(None)
                return
            pdef = self.resolve_prod_code(frame.f_code)
            if pdef is not None:
                self.active_prod_stack.append((frame, pdef))
                depth = len(self.active_prod_stack)
                prev = self.active_instance_depths.get(pdef)
                if prev is None or depth < prev:
                    self.active_instance_depths[pdef] = depth
        elif event == "return":
            if self.active_prod_stack and self.active_prod_stack[-1][0] is frame:
                self.active_prod_stack.pop()

    def begin_instance(self, tid):
        self.active_tid = tid
        self.active_prod_stack = []
        self.active_instance_depths = {}
        self.active_calls = 0
        self.active_t0 = time.time()
        self.active_truncated = False
        if tid:
            self.instance_counts[tid] = self.instance_counts.get(tid, 0) + 1
            sys.setprofile(self._profile_cb)

    def end_instance(self, had_setup_or_runtime_crash=False):
        sys.setprofile(None)
        tid = self.active_tid
        self.active_tid = None
        if not tid:
            return
        if self.active_truncated:
            self.truncated_tids.add(tid)
        elif had_setup_or_runtime_crash:
            self.errored_tids.add(tid)
        else:
            self.valid_counts[tid] = self.valid_counts.get(tid, 0) + 1
            agg = self.min_depths_by_tid.setdefault(tid, {})
            for pf, d in self.active_instance_depths.items():
                prev = agg.get(pf)
                if prev is None or d < prev:
                    agg[pf] = d
        self.active_prod_stack = []
        self.active_instance_depths = {}

    def export_payload(self, target_test_files, elapsed_sec, note=""):
        status_by_tid = {}
        t2p = {}
        p2t_sets = {}
        complete_cnt = 0
        partial_cnt = 0
        unavail_cnt = 0

        target_set = set(target_test_files or [])
        expected_tids = set(self.instance_counts.keys())
        for rel_p, rows in self.test_defs_by_file.items():
            if not target_set or rel_p in target_set:
                for r in rows:
                    expected_tids.add(r[4])

        for tid in sorted(expected_tids):
            tot = self.instance_counts.get(tid, 0)
            val = self.valid_counts.get(tid, 0)
            if tot > 0 and val == tot and tid not in self.truncated_tids and tid not in self.errored_tids:
                status_by_tid[tid] = "complete"
                complete_cnt += 1
                dmap = self.min_depths_by_tid.get(tid) or {}
                t2p[tid] = dmap
                for pf in dmap:
                    p2t_sets.setdefault(pf, set()).add(tid)
            elif val > 0 or tid in self.truncated_tids:
                status_by_tid[tid] = "partial"
                partial_cnt += 1
            else:
                status_by_tid[tid] = "unavailable"
                unavail_cnt += 1

        p2t = {}
        for pf, s_tids in sorted(p2t_sets.items()):
            p2t[pf] = sorted(s_tids)

        coll_st = "ok" if complete_cnt > 0 else ("partial" if partial_cnt > 0 else "unavailable")
        return {
            "collection_status": coll_st,
            "target_test_files": list(target_test_files),
            "complete_test_count": complete_cnt,
            "partial_test_count": partial_cnt,
            "unavailable_test_count": unavail_cnt,
            "elapsed_seconds": round(float(elapsed_sec), 3),
            "test_status_by_id": status_by_tid,
            "production_to_tests": p2t,
            "test_to_production_depths": t2p,
            "diagnostic_note": note,
        }


class _NlpuTimeout(BaseException):
    pass


def _install_unittest_call_wrapper(tracer):
    orig_run = unittest.TestCase.run
    if getattr(orig_run, "_nlpu_rq4_wrapped", False):
        return

    def _wrapped_run(self, result=None):
        mname = getattr(self, "_testMethodName", None)
        if not mname or not hasattr(self, mname):
            return orig_run(self, result)
        bound = getattr(self, mname)
        func = getattr(bound, "__func__", getattr(bound, "im_func", bound))
        while hasattr(func, "__wrapped__"):
            func = getattr(func, "__wrapped__")
        code = getattr(func, "__code__", getattr(func, "func_code", None))
        cls_obj = self.__class__
        cls_file = None
        try:
            mod = sys.modules.get(cls_obj.__module__)
            cls_file = getattr(mod, "__file__", None)
            if cls_file and cls_file.endswith(".pyc"):
                cls_file = cls_file[:-1]
        except Exception:
            cls_file = None
        rel_f = tracer._rel_path(cls_file) or (tracer._rel_path(code.co_filename) if code else None)
        lineno = getattr(code, "co_firstlineno", 0) if code else 0
        tid = tracer.resolve_test_id(rel_f, cls_obj.__name__, mname, lineno)
        if tid is None and code is not None:
            tid = tracer.resolve_test_id(tracer._rel_path(code.co_filename), cls_obj.__name__, mname, lineno)

        def _traced_method(*m_args, **m_kw):
            tracer.begin_instance(tid)
            try:
                return bound(*m_args, **m_kw)
            finally:
                tracer.end_instance(False)

        self.__dict__[mname] = _traced_method
        try:
            return orig_run(self, result)
        finally:
            self.__dict__.pop(mname, None)

    _wrapped_run._nlpu_rq4_wrapped = True
    unittest.TestCase.run = _wrapped_run


def _run_with_pytest(pytest_mod, tracer, repo_root, existing_files, per_file_timeout, total_timeout=58):
    _install_unittest_call_wrapper(tracer)
    deadline = time.time() + float(max(12, total_timeout))

    class _PytestBodyPlugin(object):
        @pytest_mod.hookimpl(hookwrapper=True)
        def pytest_runtest_call(self, item):
            cls_obj = getattr(item, "cls", None)
            if isinstance(cls_obj, type) and issubclass(cls_obj, unittest.TestCase):
                yield
                return
            tid = None
            try:
                fsp = str(getattr(item, "path", None) or getattr(item, "fspath", ""))
                rel_f = tracer._rel_path(fsp)
                cls_name = cls_obj.__name__ if cls_obj is not None else None
                fn_name = getattr(item, "originalname", None) or item.name.split("[", 1)[0]
                obj = getattr(item, "obj", None)
                while obj is not None and hasattr(obj, "__wrapped__"):
                    obj = getattr(obj, "__wrapped__")
                code = getattr(obj, "__code__", None)
                ln = getattr(code, "co_firstlineno", 0) if code is not None else 0
                tid = tracer.resolve_test_id(rel_f, cls_name, fn_name, ln)
                if tid is None and code is not None:
                    tid = tracer.resolve_test_id(tracer._rel_path(code.co_filename), cls_name, fn_name, ln)
            except Exception:
                tid = None

            tracer.begin_instance(tid)
            outcome = yield
            tracer.end_instance(False)

    def _alarm_handler(signum, frame):
        sys.setprofile(None)
        raise _NlpuTimeout("NLPU_PER_FILE_TIMEOUT")

    has_sigalrm = hasattr(signal, "SIGALRM")
    if has_sigalrm:
        signal.signal(signal.SIGALRM, _alarm_handler)

    os.chdir(repo_root)
    notes = []
    for rel_tf in existing_files:
        rem = deadline - time.time()
        if rem <= 3.0:
            notes.append("budget_cutoff_clean")
            break
        eff_alrm = min(int(per_file_timeout), max(3, int(rem)))
        if has_sigalrm and eff_alrm > 0:
            signal.alarm(eff_alrm)
        try:
            pytest_mod.main(
                ["-q", "--tb=no", "--no-header", "-p", "no:cacheprovider", "-W", "ignore", rel_tf],
                plugins=[_PytestBodyPlugin()],
            )
        except TypeError:
            try:
                pytest_mod.main(
                    ["-q", "--tb=no", "-p", "no:cacheprovider", rel_tf],
                    plugins=[_PytestBodyPlugin()],
                )
            except BaseException as e2:
                sys.setprofile(None)
                notes.append("{0}:{1}".format(rel_tf, type(e2).__name__))
        except BaseException as e:
            sys.setprofile(None)
            notes.append("{0}:{1}".format(rel_tf, type(e).__name__))
        finally:
            if has_sigalrm:
                signal.alarm(0)
    return ";".join(notes[:6])


def _run_with_unittest_runner(tracer, repo_root, existing_files, total_timeout):
    _install_unittest_call_wrapper(tracer)
    tests_dir = os.path.join(repo_root, "tests")
    runtests_py = os.path.join(tests_dir, "runtests.py")
    deadline = time.time() + float(max(15, min(55, total_timeout)))

    def _alarm_handler(signum, frame):
        sys.setprofile(None)
        raise _NlpuTimeout("NLPU_RUNNER_TIMEOUT")

    has_sigalrm = hasattr(signal, "SIGALRM")
    if has_sigalrm:
        signal.signal(signal.SIGALRM, _alarm_handler)

    notes = []
    try:
        if os.path.isfile(runtests_py):
            if tests_dir not in sys.path:
                sys.path.insert(0, tests_dir)
            labels = []
            app_fallbacks = []
            seen_l = set()
            seen_app = set()
            for rf in existing_files:
                sub = rf[len("tests/"):] if rf.startswith("tests/") else rf
                if sub.endswith(".py"):
                    sub = sub[:-3]
                parts = [p for p in sub.split("/") if p and p != "__init__"]
                if not parts:
                    continue
                if parts[0] not in seen_app and os.path.isdir(os.path.join(tests_dir, parts[0])):
                    seen_app.add(parts[0])
                    app_fallbacks.append(parts[0])
                lbl = ".".join(parts[:-1]) if (len(parts) >= 2 and parts[-1] == "tests") else ".".join(parts)
                if lbl and lbl not in seen_l:
                    seen_l.add(lbl)
                    labels.append(lbl)
            if labels:
                with io.open(runtests_py, "r", encoding="utf-8", errors="replace") as fh:
                    r_src = fh.read()
                base_flags = ["--verbosity=0"]
                if "--noinput" in r_src:
                    base_flags.append("--noinput")
                if "--parallel" in r_src:
                    base_flags.append("--parallel=1")

                os.chdir(tests_dir)
                if has_sigalrm:
                    signal.alarm(max(5, min(36, int(deadline - time.time()))))
                old_argv = list(sys.argv)
                ran_ok = False
                try:
                    sys.argv = ["runtests.py"] + base_flags + labels[:6]
                    runpy.run_path(runtests_py, run_name="__main__")
                    ran_ok = len(tracer.instance_counts) > 0
                except SystemExit:
                    ran_ok = len(tracer.instance_counts) > 0
                except BaseException as e:
                    sys.setprofile(None)
                    notes.append("runtests_dotted:{0}".format(type(e).__name__))
                finally:
                    if has_sigalrm:
                        signal.alarm(0)
                    sys.argv = old_argv

                # Fallback if batch failed before running any test (e.g. 1 unimportable module in batch): run top-4 one by one
                if not ran_ok and (deadline - time.time()) > 6.0:
                    for single_lbl in labels[:4]:
                        rem_l = deadline - time.time()
                        if rem_l <= 3.0:
                            break
                        if has_sigalrm:
                            signal.alarm(max(3, min(10, int(rem_l))))
                        try:
                            sys.argv = ["runtests.py"] + base_flags + [single_lbl]
                            runpy.run_path(runtests_py, run_name="__main__")
                        except SystemExit:
                            pass
                        except BaseException as e2:
                            sys.setprofile(None)
                            notes.append("{0}:{1}".format(single_lbl, type(e2).__name__))
                        finally:
                            if has_sigalrm:
                                signal.alarm(0)
                            sys.argv = old_argv
                return ";".join(notes[:6])

        # Generic stdlib unittest loader per file
        os.chdir(repo_root)
        if repo_root not in sys.path:
            sys.path.insert(0, repo_root)
        loader = unittest.defaultTestLoader
        runner = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0)
        for rf in existing_files:
            try:
                suite = loader.discover(
                    start_dir=os.path.dirname(os.path.join(repo_root, rf)) or repo_root,
                    pattern=os.path.basename(rf),
                    top_level_dir=repo_root,
                )
                runner.run(suite)
            except BaseException as e:
                notes.append("{0}:{1}".format(rf, type(e).__name__))
    finally:
        sys.setprofile(None)
        if has_sigalrm:
            signal.alarm(0)
    return ";".join(notes[:6])


def _atomic_write_payload(out_path, payload):
    out_txt = json.dumps(payload, ensure_ascii=False)
    if not isinstance(out_txt, type(u"")):
        out_txt = out_txt.decode("utf-8")
    tmp_p = out_path + ".tmp"
    with io.open(tmp_p, "w", encoding="utf-8") as fo:
        fo.write(out_txt)
        fo.flush()
        os.fsync(fo.fileno())
    try:
        os.chmod(tmp_p, 0o666)
    except BaseException:
        pass
    os.rename(tmp_p, out_path)
    try:
        os.chmod(out_path, 0o666)
    except BaseException:
        pass


def main():
    cfg_path = sys.argv[1]
    out_path = sys.argv[2]
    t0 = time.time()
    with io.open(cfg_path, "r", encoding="utf-8") as fh:
        cfg = json.load(fh)

    repo_root = cfg["repo_root"]
    in_container = (os.path.realpath(repo_root) == "/repo")
    for cand_sp in (os.path.join(repo_root, "test", "lib"), os.path.join(repo_root, "lib"), os.path.join(repo_root, "src"), repo_root):
        if os.path.isdir(cand_sp) and cand_sp not in sys.path:
            sys.path.insert(0, cand_sp)
    target_files = cfg.get("target_test_files") or []
    existing_files = [rf for rf in target_files if os.path.isfile(os.path.join(repo_root, rf))]
    tracer = _TestBodyTracer(
        repo_root=repo_root,
        prod_defs_by_file=cfg.get("prod_defs_by_file") or {},
        test_defs_by_file=cfg.get("test_defs_by_file") or {},
        max_calls_per_instance=cfg.get("max_calls_per_instance", 180000),
        max_sec_per_instance=cfg.get("max_sec_per_instance", 2.5),
    )

    hard_budget = float(cfg.get("total_runner_timeout", 40))
    done_evt = threading.Event()

    def _watchdog():
        if not done_evt.wait(hard_budget + 3.0):
            try:
                sys.setprofile(None)
                tracer.end_instance(True)
                snap = tracer.export_payload(target_files, time.time() - t0, note="watchdog_partial_flush")
                _atomic_write_payload(out_path, snap)
            except BaseException:
                pass
            if in_container:
                try:
                    os.kill(-1, 9)
                except BaseException:
                    pass
            os._exit(0)

    wd = threading.Thread(target=_watchdog)
    wd.daemon = True
    wd.start()

    note = ""
    if not existing_files:
        note = "no_existing_target_test_files"
    else:
        pytest_mod = None
        if not os.path.isfile(os.path.join(repo_root, "tests", "runtests.py")):
            try:
                import pytest as _pt
                pytest_mod = _pt
            except Exception:
                pytest_mod = None

        if pytest_mod is not None:
            note = _run_with_pytest(
                pytest_mod,
                tracer,
                repo_root,
                existing_files,
                int(cfg.get("per_file_timeout", 9)),
                int(hard_budget),
            )
        else:
            # Put slow subprocess-spawning admin/server suites last so fast unit modules always run first
            fast_first = sorted(
                existing_files,
                key=lambda p: (1 if ("admin_scripts" in p or "servers/" in p or "dbshell" in p) else 0),
            )
            note = _run_with_unittest_runner(
                tracer,
                repo_root,
                fast_first,
                int(hard_budget),
            )

    done_evt.set()
    payload = tracer.export_payload(target_files, time.time() - t0, note=note)
    _atomic_write_payload(out_path, payload)
    if in_container:
        try:
            os.kill(-1, 9)
        except BaseException:
            pass
    os._exit(0)


if __name__ == "__main__":
    main()
'''


def _extract_str_id(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return str(
            item.get("def_id")
            or item.get("id")
            or item.get("symbol")
            or item.get("name")
            or item.get("path")
            or ""
        )
    return ""


def select_pre_task_target_test_files_for_tracing(
    *,
    index: RepoSourceIndex,
    task_markdown: str,
    pool_rows_by_id: dict[str, dict[str, Any]],
    cochange_file_scores: dict[str, float] | None = None,
    indirect_hits_by_id: dict[str, Any] | None = None,
    seed_test_ids: Sequence[str] = (),
    max_files: int = 15,
) -> list[str]:
    """Deterministically rank up to `max_files` pre-task candidate test files for targeted dynamic execution."""
    clues = extract_task_clues(task_markdown)
    spec = extract_base_prod_implicit_spec(task_markdown, index, clues=clues)

    prod_stems: set[str] = set()
    for raw_pf in [*(spec.grounded_prod_files or [])[:6], *(clues.explicit_paths or [])]:
        pf = _extract_str_id(raw_pf).strip("/")
        if pf and not PORTABLE_TEST_RE.search(pf):
            st = Path(pf).stem.lower().lstrip("_")
            if len(st) >= 3 and st not in {"init", "base", "common", "utils", "helpers", "compat"}:
                prod_stems.add(st)

    file_scores: dict[str, float] = defaultdict(float)

    # 1. Explicit test paths in task.md & seed P0 files
    for raw_ep in clues.explicit_paths or []:
        ep = _extract_str_id(raw_ep).strip("/")
        if ep and any(t.startswith(f"{ep}::") for t in index.tests_by_id):
            file_scores[ep] += 30.0
    for sid in seed_test_ids:
        if "::" in sid:
            file_scores[sid.split("::", 1)[0]] += 25.0

    # 2. Pre-task Git history co-evolving test modules (H0 <= base_sha)
    for fp, h_sc in (cochange_file_scores or {}).items():
        if h_sc > 0:
            file_scores[fp] += min(14.0, 12.0 * float(h_sc))

    # 3. C Tier-1 indirect call bridge test modules
    ind_per_file: dict[str, float] = defaultdict(float)
    for cid, ih in (indirect_hits_by_id or {}).items():
        if "::" in cid:
            fp = cid.split("::", 1)[0]
            isc = float(getattr(ih, "indirect_score", 0.0) if not isinstance(ih, dict) else ih.get("indirect_score", 0.0))
            ind_per_file[fp] = max(ind_per_file[fp], isc)
    for fp, isc in ind_per_file.items():
        file_scores[fp] += min(12.0, 1.4 * isc)

    # 4. Unified single-pool RRF candidate test files
    best_rk_by_file: dict[str, int] = {}
    for cid, row in (pool_rows_by_id or {}).items():
        if "::" not in cid:
            continue
        fp = cid.split("::", 1)[0]
        rk = int(row.get("unified_pool_rank", 999))
        if fp not in best_rk_by_file or rk < best_rk_by_file[fp]:
            best_rk_by_file[fp] = rk
    for fp, rk in best_rk_by_file.items():
        if rk <= 60:
            file_scores[fp] += max(1.0, 15.0 - 0.24 * rk)

    # 5. Production-to-test filename stem mirroring across full test inventory
    all_test_files = {tid.split("::", 1)[0] for tid in index.tests_by_id if "::" in tid}
    if prod_stems:
        for tf in all_test_files:
            tf_stem = Path(tf).stem.lower()
            if any(
                tf_stem in {f"test_{ps}", f"{ps}_test", f"tests_{ps}"}
                or f"test_{ps}_" in tf_stem
                or tf_stem.endswith(f"_{ps}")
                for ps in prod_stems
            ):
                file_scores[tf] += 11.0

    ranked = sorted(
        (fp for fp in file_scores if fp in all_test_files),
        key=lambda f: (-file_scores[f], f),
    )
    return ranked[:max_files]


def discover_dynamic_coverage_candidates(
    *,
    index: RepoSourceIndex,
    task_markdown: str,
    ledger: TaskDynamicTraceLedger | None,
    canonical_p0: Sequence[str] = (),
    allowed_test_files: set[str] | None = None,
    clues: TaskClues | None = None,
    spec: BaseProdImplicitSpec | None = None,
    max_target_covering_tests: int = 30,
    max_shared_covering_tests: int = 22,
    max_candidates: int = 40,
) -> tuple[dict[str, DynamicCoverageHit], dict[str, Any]]:
    """Query `D1` (target prod -> tests) & `D2` (`P0` seed -> shared low-freq prod -> partner tests).

    Strictly ignores `partial`/`unavailable` traces without penalizing them.
    When `allowed_test_files` is provided, restricts indexed test hits to those files
    to enforce 100% cross-model isolation when sharing a base-level trace cache.
    """
    if ledger is None or ledger.collection_status == "unavailable" or ledger.complete_test_count <= 0:
        return {}, {
            "version": DYNAMIC_BRIDGE_VERSION,
            "dynamic_available": False,
            "complete_test_count": 0,
            "d1_hits": 0,
            "d2_hits": 0,
        }

    eff_clues = clues or extract_task_clues(task_markdown)
    eff_spec = spec or extract_base_prod_implicit_spec(task_markdown, index, clues=eff_clues)

    grounded_defs = {
        _extract_str_id(d) for d in (eff_spec.grounded_prod_defs or [])[:16] if _extract_str_id(d)
    }
    grounded_files = {
        _extract_str_id(f).strip("/")
        for f in [*(eff_spec.grounded_prod_files or [])[:6], *(eff_clues.explicit_paths or [])]
        if _extract_str_id(f) and not PORTABLE_TEST_RE.search(_extract_str_id(f))
    }

    code_focal_leaves: set[str] = set()
    for raw_s in [
        *(getattr(eff_clues, "explicit_symbols", None) or []),
        *(getattr(eff_clues, "code_spans", None) or []),
    ][:20]:
        s_val = _extract_str_id(raw_s).strip("`() ")
        if not s_val or " " in s_val:
            continue
        lf = s_val.rsplit(".", 1)[-1].lower().strip("_")
        if len(lf) >= 3 and not is_noise_symbol_token(lf):
            code_focal_leaves.add(lf)
        if "." in s_val:
            cf = s_val.split(".", 1)[0].lower().strip("_")
            if len(cf) >= 4 and not is_noise_symbol_token(cf):
                code_focal_leaves.add(cf)

    focal_leaves: set[str] = set(code_focal_leaves)
    # Title identifiers (CamelCase/snake_case go to `code_focal_leaves`; plain words restrict to `grounded_files`)
    title_line = ""
    if "## Title" in task_markdown:
        after_t = task_markdown.split("## Title", 1)[1]
        title_line = after_t.split("## Body", 1)[0].strip() if "## Body" in after_t else after_t.splitlines()[0].strip()
    elif task_markdown.strip():
        title_line = task_markdown.strip().splitlines()[0]
    for tok in re.findall(r"[A-Za-z_][A-Za-z0-9_]{3,}", title_line):
        tl = tok.lower().strip("_")
        if len(tl) >= 3 and not is_noise_symbol_token(tl) and tl not in _PLUMBING_FUNC_LEAVES:
            focal_leaves.add(tl)
            if "_" in tok or (any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)):
                code_focal_leaves.add(tl)

    def _allowed_tid(tid: str) -> bool:
        if tid not in index.tests_by_id:
            return False
        if ledger.test_status_by_id.get(tid) != "complete":
            return False
        if allowed_test_files is not None and "::" in tid:
            return tid.split("::", 1)[0] in allowed_test_files
        return True

    # Dynamic specificity ceiling adapts cleanly between full-repo bundles (thousands of tests)
    # and targeted 15-file traces (dozens/hundreds of tests)
    if ledger.source_kind == "sealed_full_bundle":
        eff_d1_cap = max_target_covering_tests
        eff_d2_cap = max_shared_covering_tests
    else:
        eff_d1_cap = min(max_target_covering_tests, max(10, int(0.42 * ledger.complete_test_count)))
        eff_d2_cap = min(max_shared_covering_tests, max(8, int(0.30 * ledger.complete_test_count)))

    p0_set = set(canonical_p0)
    best_by_tid: dict[str, DynamicCoverageHit] = {}
    d1_count = 0
    d2_count = 0

    # ------------------------------------------------------------------
    # Channel D1: Task-Grounded Target Production Function -> Complete Tests
    # ------------------------------------------------------------------
    for prod_id, raw_tlist in ledger.production_to_tests.items():
        if "::" not in prod_id:
            continue
        tlist = [t for t in raw_tlist if _allowed_tid(t)]
        n_cov = len(tlist)
        if n_cov == 0 or n_cov > eff_d1_cap:
            continue

        pf, pq = prod_id.split("::", 1)
        leaf = pq.rsplit(".", 1)[-1]
        leaf_low = leaf.lower()
        leaf_clean = leaf_low.strip("_")
        cls_low = pq.split(".", 1)[0].lower().strip("_") if "." in pq else ""

        sym_matched = (
            (leaf_low in focal_leaves)
            or (len(leaf_clean) >= 3 and leaf_clean in focal_leaves)
            or (len(cls_low) >= 4 and cls_low in focal_leaves)
        )
        code_sym_matched = (
            (leaf_low in code_focal_leaves)
            or (len(leaf_clean) >= 3 and leaf_clean in code_focal_leaves)
            or (len(cls_low) >= 4 and cls_low in code_focal_leaves)
        )
        exact_def = prod_id in grounded_defs
        in_gfile = pf in grounded_files

        if leaf_low in _PLUMBING_FUNC_LEAVES and not (code_sym_matched or exact_def or (in_gfile and sym_matched)):
            continue

        in_gfile_sym = in_gfile and sym_matched
        in_gfile_specific = in_gfile and (n_cov <= 12)
        rare_exact_sym = code_sym_matched and (max(len(leaf_clean), len(cls_low)) >= 5) and (n_cov <= 10)

        if not (exact_def or in_gfile_sym or rare_exact_sym or in_gfile_specific):
            continue

        specificity_bonus = max(0.5, 6.0 - 0.18 * n_cov)
        if in_gfile_sym:
            match_base = 6.2
            ch_kind = "D1_target_exec"
        elif exact_def:
            match_base = 5.5
            ch_kind = "D1_target_exec"
        elif rare_exact_sym:
            match_base = 4.6
            ch_kind = "D1_target_exec"
        else:
            match_base = 3.8
            ch_kind = "D1_grounded_file_exec"

        for tid in tlist:
            depth = int((ledger.test_to_production_depths.get(tid) or {}).get(prod_id, 2))
            depth_bonus = 2.0 if depth == 1 else (1.3 if depth == 2 else (0.7 if depth == 3 else 0.2))
            sc = round(match_base + specificity_bonus + depth_bonus, 3)
            prev = best_by_tid.get(tid)
            if prev is None or sc > prev.dynamic_score:
                best_by_tid[tid] = DynamicCoverageHit(
                    test_id=tid,
                    bridge_channel=ch_kind,
                    focal_prod_def=prod_id,
                    covering_test_count=n_cov,
                    min_call_depth=depth,
                    seed_test_id="",
                    dynamic_score=sc,
                    summary_tag=f"D:{n_cov}",
                )

    d1_count = sum(1 for h in best_by_tid.values() if h.bridge_channel.startswith("D1_"))

    # ------------------------------------------------------------------
    # Channel D2: P0 Seed Test -> Shallow Low-Freq Shared Runtime Function -> Partner Test
    # ------------------------------------------------------------------
    if 1 <= len(p0_set) <= 4:
        for seed_tid in sorted(p0_set):
            if not _allowed_tid(seed_tid):
                continue
            seed_depths = ledger.test_to_production_depths.get(seed_tid) or {}
            for prod_id, s_depth in seed_depths.items():
                if s_depth > 3 or "::" not in prod_id:
                    continue
                pf, pq = prod_id.split("::", 1)
                leaf_low = pq.rsplit(".", 1)[-1].lower()
                leaf_clean = leaf_low.strip("_")
                cls_low = pq.split(".", 1)[0].lower().strip("_") if "." in pq else ""
                sym_matched = (
                    (leaf_low in focal_leaves)
                    or (len(leaf_clean) >= 3 and leaf_clean in focal_leaves)
                    or (len(cls_low) >= 4 and cls_low in focal_leaves)
                )
                if leaf_low in _PLUMBING_FUNC_LEAVES and not (sym_matched or prod_id in grounded_defs):
                    continue
                raw_tlist = ledger.production_to_tests.get(prod_id) or []
                tlist = [t for t in raw_tlist if _allowed_tid(t)]
                n_cov = len(tlist)
                if n_cov < 2 or n_cov > eff_d2_cap:
                    continue

                # Require either task-grounded file/symbol relevance OR ultra-specific shared helper (<= 8 tests)
                is_task_rel = (prod_id in grounded_defs) or (pf in grounded_files) or sym_matched
                if not is_task_rel and n_cov > 8:
                    continue

                rel_bonus = 3.6 if is_task_rel else 2.0
                spec_bonus = max(0.5, 5.0 - 0.18 * n_cov)

                for pt_tid in tlist:
                    if pt_tid in p0_set:
                        continue
                    p_depth = int((ledger.test_to_production_depths.get(pt_tid) or {}).get(prod_id, 2))
                    if p_depth > 3:
                        continue
                    d_bonus = 1.6 if max(s_depth, p_depth) <= 2 else 0.8
                    sc = round(rel_bonus + spec_bonus + d_bonus, 3)
                    prev = best_by_tid.get(pt_tid)
                    if prev is None or sc > prev.dynamic_score:
                        best_by_tid[pt_tid] = DynamicCoverageHit(
                            test_id=pt_tid,
                            bridge_channel="D2_p0_shared_exec",
                            focal_prod_def=prod_id,
                            covering_test_count=n_cov,
                            min_call_depth=p_depth,
                            seed_test_id=seed_tid,
                            dynamic_score=sc,
                            summary_tag=f"DP:{n_cov}",
                        )

    d2_count = sum(1 for h in best_by_tid.values() if h.bridge_channel == "D2_p0_shared_exec")

    ranked_hits = sorted(
        best_by_tid.values(),
        key=lambda h: (-h.dynamic_score, h.covering_test_count, h.min_call_depth, h.test_id),
    )[:max_candidates]
    out_map = {h.test_id: h for h in ranked_hits}
    return out_map, {
        "version": DYNAMIC_BRIDGE_VERSION,
        "dynamic_available": True,
        "source_kind": ledger.source_kind,
        "complete_test_count": ledger.complete_test_count,
        "d1_hits": d1_count,
        "d2_hits": d2_count,
        "returned_hits": len(out_map),
    }
