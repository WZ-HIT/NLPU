#!/usr/bin/env python3
"""Demand-coupled gate triage, AST cluster profiler, and delta-patch verifier for v5.

Repository-agnostic, stdlib-only. Used both on the host to triage frozen `P₀` and
mounted read-only at `/run/v5-tools/verify_draft.py` inside Pass-2 verification containers.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import configparser
import json
import os
from pathlib import Path
import re
import sys
import tomllib
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent
_BENCH_ROOT = _THIS_DIR.parents[1]
_PUBLIC_DETECT = _BENCH_ROOT / "batch/public_detect"
_PUBLIC_FV = _BENCH_ROOT / "batch/public_fv"
for _p in (str(_THIS_DIR), str(_BENCH_ROOT), str(_PUBLIC_DETECT), str(_PUBLIC_FV)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as id_res  # type: ignore
import repo_graph  # type: ignore

COUNTEREVIDENCE_TYPES: tuple[str, ...] = (
    "NORMALIZED_INPUT_NO_TRIGGER",
    "COMPATIBLE_DEFAULT_PRESERVED",
    "SHARED_FIXTURE_OR_HELPER_SUFFICIENT",
    "MODULE_LEVEL_IMPORT_SUFFICIENT",
    "DISJOINT_SCOPE_OR_INTERFACE",
    "ALREADY_HANDLED_OR_ORTHOGONAL",
)

_EXPLICIT_TEST_TOKEN_RE = re.compile(r"\b(test_[A-Za-z0-9_]+)\b(?!\.py\b)")
_PY_PATH_RE = re.compile(r"(?<![A-Za-z0-9_/.-])([A-Za-z0-9_][A-Za-z0-9_./-]*\.py)\b")
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]{2,120})`")
_IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\b")

_WARNING_CHANGE_RE = re.compile(
    r"\b(DeprecationWarning|FutureWarning|UserWarning|PendingDeprecationWarning|"
    r"RuntimeWarning|SyntaxWarning|ResourceWarning|warnings\.warn|"
    r"deprecat(?:e|ed|ion|ing)|emit(?:s|ting)?\s+(?:a\s+)?warning|"
    r"issue(?:s|d)?\s+(?:a\s+)?warning|raise(?:s|d)?\s+(?:a\s+)?warning)\b",
    re.I,
)
_TYPING_CHANGE_RE = re.compile(
    r"\b(mypy|pyright|type\s+annotations?|type\s+hints?|typing\.|TypeVar|ParamSpec|overload)\b",
    re.I,
)
_ASYNC_CUE_RE = re.compile(r"\b(async\s+def|async_|await\b|asynchronous)\b", re.I)
_SYNC_CUE_RE = re.compile(r"\b(synchronous|sync\s+(?:and|or|version|method|api|path|interface))\b", re.I)

_COMMON_STOPWORDS = frozenset({
    "True", "False", "None", "self", "cls", "args", "kwargs", "return", "def", "class",
    "import", "from", "with", "assert", "pytest", "unittest", "test", "tests", "python",
    "ValueError", "TypeError", "KeyError", "RuntimeError", "AttributeError", "IndexError",
    "AssertionError", "NotImplementedError", "Exception", "Warning", "DeprecationWarning",
    "FutureWarning", "UserWarning", "str", "int", "float", "bool", "list", "dict", "set",
    "tuple", "object", "Optional", "Any", "Union", "Callable",
})


def _strip_readiness_header(task_markdown: str) -> str:
    marker = "## Automated Readiness Assessment"
    if marker not in task_markdown:
        return task_markdown
    idx = task_markdown.find(marker)
    head = task_markdown[:idx]
    rest = task_markdown[idx + len(marker) :]
    next_sec = re.search(r"\n##\s+", rest)
    return head + (rest[next_sec.start() :] if next_sec else "")


def detect_repo_strict_warning_gate(repo_root: Path) -> dict[str, Any]:
    """Detect whether the repository escalates warnings to errors in test configs."""
    evidence: list[str] = []
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            doc = tomllib.loads(pyproject.read_text(encoding="utf-8", errors="ignore"))
            pytest_ini = (
                doc.get("tool", {}).get("pytest", {}).get("ini_options", {})
                if isinstance(doc.get("tool"), dict)
                else {}
            )
            fw = pytest_ini.get("filterwarnings", [])
            if isinstance(fw, str):
                fw = [fw]
            if isinstance(fw, list):
                for line in fw:
                    s = str(line).strip().lower()
                    if s == "error" or s.startswith("error:"):
                        evidence.append(f"pyproject.toml:filterwarnings={line}")
        except Exception:
            pass

    for cfg_name in ("pytest.ini", "setup.cfg", "tox.ini"):
        cfg_path = repo_root / cfg_name
        if not cfg_path.is_file():
            continue
        cp = configparser.ConfigParser(interpolation=None)
        try:
            cp.read_string(cfg_path.read_text(encoding="utf-8", errors="ignore"))
            for sec in cp.sections():
                if "pytest" in sec.lower() and cp.has_option(sec, "filterwarnings"):
                    raw_fw = cp.get(sec, "filterwarnings")
                    for ln in raw_fw.splitlines():
                        s = ln.strip().lower()
                        if s == "error" or s.startswith("error:"):
                            evidence.append(f"{cfg_name}:[{sec}] filterwarnings={ln.strip()}")
        except Exception:
            continue

    return {
        "strict_warnings_as_errors": bool(evidence),
        "evidence": evidence[:5],
    }


def extract_task_signals(
    repo_root: Path,
    task_markdown: str,
    *,
    test_files: list[str] | None = None,
) -> dict[str, Any]:
    """Extract objective, verifiable anchors from public task description against `/workspace`."""
    repo_root = repo_root.resolve()
    clean_md = _strip_readiness_header(task_markdown)
    all_test_files = (
        test_files
        if test_files is not None
        else repo_graph._iter_repo_test_files(repo_root)
    )
    test_file_set = set(all_test_files)

    # 1. Explicit test_* tokens mentioned in public task text that physically exist in /workspace
    raw_test_tokens = sorted(set(_EXPLICIT_TEST_TOKEN_RE.findall(clean_md)))
    explicit_test_defs: dict[str, list[str]] = {}
    if raw_test_tokens:
        wanted = set(raw_test_tokens)
        for tf in all_test_files:
            fpath = repo_root / tf
            try:
                txt = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if not any(tok in txt for tok in wanted):
                continue
            f_idx = id_res.index_test_file_ast(repo_root, tf)
            if not f_idx.get("ok"):
                continue
            for qual_sym, cnt in f_idx["test_counts"].items():
                if cnt != 1:
                    continue
                leaf = qual_sym.rsplit(".", 1)[-1]
                if leaf in wanted:
                    explicit_test_defs.setdefault(leaf, []).append(f"{tf}::{qual_sym}")

    # 2. Explicit non-test .py production files mentioned in task text
    explicit_prod_files: list[str] = []
    seen_pf: set[str] = set()
    raw_py_mentions = list(dict.fromkeys(_PY_PATH_RE.findall(clean_md)))
    unresolved_slashed: list[str] = []
    for match in raw_py_mentions:
        cand = match.strip().lstrip("./")
        if cand in test_file_set or id_res._PORTABLE_TEST_RE.search(cand):
            continue
        if (repo_root / cand).is_file() and cand not in seen_pf:
            seen_pf.add(cand)
            explicit_prod_files.append(cand)
        elif "/" in cand:
            unresolved_slashed.append(cand)

    if unresolved_slashed:
        wanted_names = {Path(c).name for c in unresolved_slashed}
        by_name: dict[str, list[str]] = defaultdict(list)
        for root_str, dirs, files in os.walk(repo_root):
            dirs[:] = [d for d in dirs if d not in repo_graph._EXCLUDED_DIRS]
            for fn in files:
                if fn in wanted_names:
                    rel_p = os.path.relpath(os.path.join(root_str, fn), repo_root).replace(os.sep, "/")
                    if rel_p not in test_file_set and not id_res._PORTABLE_TEST_RE.search(rel_p):
                        by_name[fn].append(rel_p)
        for cand in unresolved_slashed:
            matches = [rp for rp in by_name.get(Path(cand).name, []) if rp.endswith(cand)]
            if len(matches) == 1 and matches[0] not in seen_pf:
                seen_pf.add(matches[0])
                explicit_prod_files.append(matches[0])

    # 3. Code identifiers from backticks AND plain-text snake_case / CamelCase / dotted calls
    code_identifiers: set[str] = set()
    dotted_identifiers: set[str] = set()
    for span in _BACKTICK_TOKEN_RE.findall(clean_md):
        s = span.strip()
        if " " in s and not s.startswith("def "):
            continue
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+(?:\(\))?$", s):
            clean_d = s[:-2] if s.endswith("()") else s
            dotted_identifiers.add(clean_d)
            leaf = clean_d.rsplit(".", 1)[-1]
            if leaf not in _COMMON_STOPWORDS and not leaf.startswith("test_"):
                code_identifiers.add(leaf)
        else:
            for ident in _IDENT_RE.findall(s):
                if (
                    ident not in _COMMON_STOPWORDS
                    and not ident.startswith("test_")
                    and len(ident) >= 3
                ):
                    code_identifiers.add(ident)

    # Plain-text dotted paths (e.g. pkg.utils.inspect), snake_case symbols, and CamelCase classes
    for dm in re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]+)+)\b", clean_md):
        if not dm.endswith(".py"):
            dotted_identifiers.add(dm)
            leaf = dm.rsplit(".", 1)[-1]
            if leaf not in _COMMON_STOPWORDS and not leaf.startswith("test_") and len(leaf) >= 3:
                code_identifiers.add(leaf)
    for sm in re.findall(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b", clean_md):
        if sm not in _COMMON_STOPWORDS and not sm.startswith("test_") and len(sm) >= 4:
            code_identifiers.add(sm)
    for cm in re.findall(r"\b([A-Z][a-z0-9]+(?:[A-Z][A-Za-z0-9]*)+)\b", clean_md):
        if cm not in _COMMON_STOPWORDS and not cm.startswith("Test"):
            code_identifiers.add(cm)

    # Also add stems of explicit_prod_files
    prod_stems = {
        Path(pf).stem.lower()
        for pf in explicit_prod_files
        if Path(pf).stem not in {"__init__", "base", "utils", "common", "core"}
    }

    return {
        "raw_explicit_test_tokens": raw_test_tokens,
        "explicit_test_definitions": explicit_test_defs,
        "explicit_prod_files": explicit_prod_files[:15],
        "prod_stems": sorted(prod_stems),
        "code_identifiers": sorted(code_identifiers)[:40],
        "dotted_identifiers": sorted(dotted_identifiers)[:25],
        "mentions_warning_change": bool(_WARNING_CHANGE_RE.search(clean_md)),
        "mentions_typing_change": bool(_TYPING_CHANGE_RE.search(clean_md)),
        "mentions_sync_and_async": bool(
            _ASYNC_CUE_RE.search(clean_md) and _SYNC_CUE_RE.search(clean_md)
        ),
    }


def profile_p0_candidates(
    repo_root: Path,
    canonical_p0: list[str],
    profiles_by_id: dict[str, dict[str, Any]],
    task_signals: dict[str, Any],
) -> dict[str, Any]:
    """Profile each `m ∈ P₀` for directness against task targets and fold into AST clusters."""
    explicit_test_id_set = {
        tid
        for defs in task_signals.get("explicit_test_definitions", {}).values()
        for tid in defs
    }
    explicit_test_leaves = set(task_signals.get("raw_explicit_test_tokens", []))
    target_idents = set(task_signals.get("code_identifiers", []))
    target_dotted = set(task_signals.get("dotted_identifiers", []))
    prod_stems = set(task_signals.get("prod_stems", []))

    file_import_cache: dict[str, dict[str, str]] = {}
    enriched: dict[str, dict[str, Any]] = {}
    cluster_buckets: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    for cid in canonical_p0:
        rel_file, qual_sym = cid.split("::", 1)
        leaf_fn = qual_sym.rsplit(".", 1)[-1]
        prof = profiles_by_id.get(cid)
        if prof is None:
            f_idx = id_res.index_test_file_ast(repo_root, rel_file)
            prof = {
                "file": rel_file,
                "symbol": qual_sym,
                **(f_idx.get("test_profiles", {}).get(qual_sym, {})),
            }
        if rel_file not in file_import_cache:
            f_idx = id_res.index_test_file_ast(repo_root, rel_file)
            file_import_cache[rel_file] = f_idx.get("file_imports", {}) if f_idx.get("ok") else {}

        calls = set(prof.get("calls", []))
        dotted_calls = set(prof.get("dotted_calls", []))
        local_imports = set(prof.get("local_imports", []))
        patches = set(prof.get("patches", []))
        raises_t = list(prof.get("raises_targets", []))
        warns_t = list(prof.get("warns_targets", []))

        is_named = (cid in explicit_test_id_set) or (leaf_fn in explicit_test_leaves)
        direct_ident_hits = sorted(
            (calls & target_idents)
            | {d for d in dotted_calls if d in target_dotted or d.rsplit(".", 1)[-1] in target_idents}
        )
        local_import_or_patch_hits = sorted(
            {
                x
                for x in (local_imports | patches)
                if any(tok in x for tok in target_idents)
                or any(st in x.lower() for st in prod_stems)
            }
        )
        f_imps = file_import_cache[rel_file]
        file_target_import_hit = any(
            (imp_sym in calls)
            and (
                any(tok in imp_target for tok in target_idents)
                or any(dt in imp_target for dt in target_dotted)
                or any(st in imp_target.lower() for st in prod_stems)
            )
            for imp_sym, imp_target in f_imps.items()
        )
        has_direct_in_body = bool(
            is_named
            or direct_ident_hits
            or local_import_or_patch_hits
            or file_target_import_hit
            or (not target_idents and not prod_stems and bool(calls))
        )
        has_exc_or_warn = bool(raises_t or warns_t)

        # Group directory key for large candidate sets
        parent_dir = str(Path(rel_file).parent)
        direct_tag = "DIRECT_BODY" if has_direct_in_body else "INDIRECT_SHARED"
        assert_tag = (
            "RAISES_OR_WARNS"
            if has_exc_or_warn
            else ("PARAMETRIZED" if prof.get("is_parametrized") else "PLAIN_ASSERT")
        )
        c_sig = (parent_dir, direct_tag, assert_tag)
        cluster_buckets[c_sig].append(cid)

        enriched[cid] = {
            **prof,
            "test_id": cid,
            "is_explicitly_named": is_named,
            "direct_ident_hits": direct_ident_hits[:10],
            "local_import_or_patch_hits": local_import_or_patch_hits[:10],
            "has_direct_in_body_target": has_direct_in_body,
            "has_exception_or_warning_assert": has_exc_or_warn,
            "file_level_imports": file_import_cache[rel_file],
        }

    # Assign stable cluster IDs sorted by descending member count
    sorted_groups = sorted(
        cluster_buckets.items(),
        key=lambda kv: (-len(kv[1]), kv[0]),
    )
    clusters: list[dict[str, Any]] = []
    id_to_cluster: dict[str, str] = {}
    for idx, ((p_dir, d_tag, a_tag), members) in enumerate(sorted_groups, start=1):
        cl_id = f"CL-{idx:02d}"
        for m in members:
            id_to_cluster[m] = cl_id
            enriched[m]["cluster_id"] = cl_id
        clusters.append({
            "cluster_id": cl_id,
            "count": len(members),
            "directory": p_dir,
            "directness": d_tag,
            "assertion_kind": a_tag,
            "sample_ids": members[:5],
            "member_ids": members,
        })

    return {
        "candidates": enriched,
        "clusters": clusters,
        "id_to_cluster": id_to_cluster,
    }


def _candidate_covers_prod_file(
    cand_prof: dict[str, Any],
    prod_rel_file: str,
) -> bool:
    stem = Path(prod_rel_file).stem.lower()
    mod_variants = repo_graph._strip_source_root_module(prod_rel_file)
    test_file_low = cand_prof["file"].lower()
    if stem not in {"__init__", "base", "utils", "core"} and stem in test_file_low:
        return True
    f_imps = cand_prof.get("file_level_imports", {})
    for target in list(f_imps.values()) + cand_prof.get("local_imports", []) + cand_prof.get("dotted_calls", []):
        if any(mv in target for mv in mod_variants):
            return True
    return False


def evaluate_v5_gates(
    repo_root: Path,
    task_markdown: str,
    stage1_route: str,
    identity_res: dict[str, Any],
    *,
    graph: dict[str, Any] | None = None,
    test_files: list[str] | None = None,
) -> dict[str, Any]:
    """Deterministically evaluate demand-coupled Gate-C and Gate-D triggers on normalized `P₀`."""
    repo_root = repo_root.resolve()
    lazy_graph = graph if graph is not None else repo_graph.build_or_load_repo_test_graph(repo_root)
    all_test_files = (
        test_files
        if test_files is not None
        else repo_graph._iter_repo_test_files(repo_root)
    )

    p0: list[str] = list(identity_res["canonical_p0"])
    p0_set = set(p0)
    p0_files = {cid.split("::", 1)[0] for cid in p0}

    signals = extract_task_signals(repo_root, task_markdown, test_files=all_test_files)
    prof_pack = profile_p0_candidates(
        repo_root, p0, identity_res.get("profiles_by_id", {}), signals
    )
    cand_profs = prof_pack["candidates"]
    warning_gate = detect_repo_strict_warning_gate(repo_root)

    gate_c_reasons: list[dict[str, Any]] = []
    gate_d_reasons: list[dict[str, Any]] = []

    # -------------------- Gate-C (Demand-Coupled Omission Triggers) --------------------
    # C1: Empty normalized P0
    if len(p0) == 0:
        unresolved_raw = [
            r["raw"]
            for r in identity_res.get("records", [])
            if r["status"] not in {"VALID_SOURCE_TEST", "INHERITED_MRO_RESOLVED"}
        ]
        gate_c_reasons.append({
            "code": "C1_EMPTY_DRAFT",
            "detail": "Normalized initial prediction P0 is empty.",
            "dropped_raw_items": unresolved_raw[:10],
        })

    # C2a: Explicit `test_*` identifier mentioned in public task text is uncovered in P0
    uncovered_explicit_tests: dict[str, list[str]] = {}
    for tok, defs in signals["explicit_test_definitions"].items():
        if not any(d in p0_set for d in defs) and not any(
            cid.rsplit(".", 1)[-1].split("::")[-1] == tok for cid in p0
        ):
            uncovered_explicit_tests[tok] = defs[:6]
    if uncovered_explicit_tests:
        gate_c_reasons.append({
            "code": "C2_UNCOVERED_EXPLICIT_TEST",
            "detail": "Task text explicitly names existing test function(s) absent from P0.",
            "uncovered_tests": uncovered_explicit_tests,
        })

    # C2b: Multiple explicit production modules in task text with partial zero coverage, OR sync+async gap
    explicit_pfs = signals["explicit_prod_files"]
    if len(explicit_pfs) >= 2 and len(p0) >= 1:
        covered_pfs = [
            pf for pf in explicit_pfs
            if any(_candidate_covers_prod_file(cand_profs[c], pf) for c in p0)
        ]
        uncovered_pfs = [pf for pf in explicit_pfs if pf not in covered_pfs]
        if covered_pfs and uncovered_pfs:
            gate_c_reasons.append({
                "code": "C2_UNCOVERED_NAMED_MODULE",
                "detail": "Task explicitly names multiple production modules, and some have zero coverage in P0.",
                "covered_modules": covered_pfs[:6],
                "uncovered_modules": uncovered_pfs[:6],
            })

    if signals["mentions_sync_and_async"] and len(p0) >= 1:
        has_async = any(cand_profs[c].get("is_async") for c in p0)
        has_sync = any(not cand_profs[c].get("is_async") for c in p0)
        if has_async != has_sync:
            gate_c_reasons.append({
                "code": "C2_SYNC_ASYNC_ASYMMETRY",
                "detail": "Task mentions both sync and async paths, but P0 covers only one execution mode.",
                "covered_mode": "async_only" if has_async else "sync_only",
            })

    # C3a: Cross-file Base* parent test definitions inherited by P0 test files but omitted from P0
    if len(p0) >= 1:
        anchors_low = [
            x.lower()
            for x in (signals["code_identifiers"] + signals["prod_stems"])
            if len(x) >= 3
        ]
        if anchors_low:
            inh_hits = repo_graph.resolve_cross_file_inherited_tests(
                lazy_graph, sorted(p0_files), anchors_low, max_hops=3
            )
            missing_base_tests: list[dict[str, Any]] = []
            for h in inh_hits:
                if h["base_file"] in p0_files:
                    continue
                for b_tid in h.get("top_valid_base_test_ids", []):
                    if b_tid in p0_set:
                        continue
                    leaf_low = b_tid.rsplit(".", 1)[-1].lower()
                    if any(a in leaf_low for a in anchors_low):
                        missing_base_tests.append({
                            "test_id": b_tid,
                            "base_class": h["base_class"],
                            "via_subclass": h["child_class"],
                        })
            if missing_base_tests:
                gate_c_reasons.append({
                    "code": "C3_UNCOVERED_CROSS_FILE_BASE",
                    "detail": "Selected test file subclasses a cross-file Base* suite defining target-matched tests not in P0.",
                    "inherited_candidates": missing_base_tests[:8],
                })

    # C3b: Low-clue (1B/1C) task WITHOUT any direct in-body target match yet, coupled with concrete patch/gate
    direct_body_count = sum(1 for c in p0 if cand_profs[c]["has_direct_in_body_target"])
    if stage1_route in {"1B_SHORT_ANCHORED", "1C_INFO_MISSING"} and direct_body_count == 0:
        ident_low = {x.lower() for x in signals["code_identifiers"]}
        stem_low = set(signals["prod_stems"])
        matched_intercepts = [
            it for it in lazy_graph.get("interceptions", [])
            if it["test_id"] not in p0_set
            and (
                it["leaf_attr"].lower() in ident_low
                or any(st in it["target"].lower() for st in stem_low)
            )
        ]
        if matched_intercepts:
            gate_c_reasons.append({
                "code": "C3_LOW_CLUE_INTERCEPT_COLLISION",
                "detail": "Low-clue task has concrete monkeypatch/mock interception sites matching task symbols.",
                "intercept_sites": [
                    {
                        "test_id": it["test_id"],
                        "lineno": it["lineno"],
                        "patched_target": it["target"],
                    }
                    for it in matched_intercepts[:8]
                ],
            })

    # Supplementary structural context attached ONLY if Gate-C is already triggered
    structural_notes: dict[str, Any] = {}
    if gate_c_reasons:
        if signals["mentions_warning_change"] and warning_gate["strict_warnings_as_errors"]:
            structural_notes["strict_warning_gate"] = warning_gate
        if signals["mentions_typing_change"]:
            structural_notes["typing_change_detected"] = True
        non_std_roots = sorted({
            tf.split("/")[0] if tf.split("/")[0] not in {"tests", "test"} else "/".join(tf.split("/")[:3])
            for tf in all_test_files
            if not tf.startswith(("tests/", "test/units/", "test/unit/"))
        })[:10]
        if non_std_roots:
            structural_notes["discovered_test_roots"] = non_std_roots

    # -------------------- Gate-D (Multi-File Dependency-Propagation Avalanche Fuse) --------------------
    # Rule: Protect singletons AND focused 2..24 method PR updates; trigger Gate-D ONLY on
    # large multi-file dependency-propagation avalanches (|P0| >= 25 across >= 4 files).
    if len(p0) >= 25 and len(p0_files) >= 4:
        indirect_ids = [
            c for c in p0 if not cand_profs[c]["has_direct_in_body_target"]
        ]
        gate_d_reasons.append({
            "code": "D1_DEPENDENCY_AVALANCHE",
            "detail": (
                f"P0 selects {len(p0)} test methods across {len(p0_files)} files "
                f"({len(indirect_ids)} without direct in-body target symbol hits); "
                "inspect AST equivalence clusters for concrete counterevidence."
            ),
            "count": len(p0),
            "file_count": len(p0_files),
            "indirect_count": len(indirect_ids),
            "cluster_count": len(prof_pack["clusters"]),
        })

    return {
        "p0_count": len(p0),
        "p0": p0,
        "stage1_route": stage1_route,
        "gate_c_triggered": bool(gate_c_reasons),
        "gate_c_reasons": gate_c_reasons,
        "gate_d_triggered": bool(gate_d_reasons),
        "gate_d_reasons": gate_d_reasons,
        "structural_notes": structural_notes,
        "task_signals": signals,
        "warning_gate": warning_gate,
        "profile_pack": prof_pack,
    }


def _file_ref_exists(repo_root: Path, ref: str, *, allow_task_input: bool = True) -> bool:
    s = str(ref or "").strip()
    if not s:
        return False
    file_part = s.split(":", 1)[0].strip()
    if allow_task_input and file_part in {"/task-input/task.md", "task.md"}:
        return True
    rel = file_part.lstrip("/")
    if rel.startswith("workspace/"):
        rel = rel[len("workspace/") :]
    full = (repo_root / rel).resolve()
    try:
        return full.is_file() and full.is_relative_to(repo_root.resolve())
    except (OSError, RuntimeError):
        return False


def parse_delta_patch_text(raw_text: str) -> dict[str, Any]:
    """Parse structured delta-patch JSON (allowing optional single markdown code fence)."""
    txt = raw_text.strip()
    if not txt:
        raise ValueError("EMPTY_DELTA_PATCH")
    try:
        obj = json.loads(txt)
    except ValueError:
        fences = re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", txt, flags=re.I)
        if len(fences) == 1:
            obj = json.loads(fences[0])
        else:
            raise ValueError("INVALID_DELTA_PATCH_JSON")
    if not isinstance(obj, dict):
        raise ValueError("DELTA_PATCH_MUST_BE_OBJECT")
    allowed_keys = {"add", "remove", "remove_clusters"}
    unknown = set(obj.keys()) - allowed_keys
    if unknown:
        raise ValueError(f"DELTA_PATCH_UNKNOWN_KEYS:{sorted(unknown)}")
    for k in ("add", "remove"):
        if k not in obj or not isinstance(obj[k], list):
            raise ValueError(f"DELTA_PATCH_MISSING_LIST:{k}")
    if "remove_clusters" in obj and not isinstance(obj["remove_clusters"], list):
        raise ValueError("DELTA_PATCH_INVALID_REMOVE_CLUSTERS")
    return obj


def validate_and_apply_delta_patch(
    *,
    repo_root: Path,
    p0: list[str],
    clusters: list[dict[str, Any]],
    patch_obj: dict[str, Any],
    arm: str,
    graph: dict[str, Any] | None = None,
    gate_c_triggered: bool | None = None,
    gate_d_triggered: bool | None = None,
) -> dict[str, Any]:
    """Validate every add/remove entry against Base source evidence and compute P₁ = (P₀ ∪ Add) \\ Remove."""
    if arm not in {"C", "D", "E"}:
        raise ValueError(f"Unsupported delta-patch arm: {arm!r}")
    repo_root = repo_root.resolve()
    p0_set = set(p0)
    cluster_map = {c["cluster_id"]: c for c in clusters}
    lazy_graph = graph

    eff_allow_add = (arm == "C") or (arm == "E" and (True if gate_c_triggered is None else bool(gate_c_triggered)))
    eff_allow_rem = (arm == "D") or (arm == "E" and (True if gate_d_triggered is None else bool(gate_d_triggered)))

    valid_adds: list[dict[str, Any]] = []
    rejected_adds: list[dict[str, Any]] = []
    valid_removes: list[dict[str, Any]] = []
    rejected_removes: list[dict[str, Any]] = []

    if eff_allow_add:
        for entry in patch_obj.get("add", []):
            if not isinstance(entry, dict):
                rejected_adds.append({"entry": entry, "reason": "NOT_DICT"})
                continue
            raw_tid = str(entry.get("test_id") or "").strip()
            req = str(entry.get("requirement") or "").strip()
            src_ev = str(entry.get("source_evidence") or "").strip()
            edit_loc = str(entry.get("edit_location") or "").strip()
            if not raw_tid or len(req) < 5:
                rejected_adds.append({"entry": entry, "reason": "MISSING_TEST_ID_OR_REQUIREMENT"})
                continue
            if not _file_ref_exists(repo_root, src_ev, allow_task_input=True):
                rejected_adds.append({"entry": entry, "reason": f"SOURCE_EVIDENCE_NOT_FOUND:{src_ev}"})
                continue
            if not _file_ref_exists(repo_root, edit_loc, allow_task_input=False):
                rejected_adds.append({"entry": entry, "reason": f"EDIT_LOCATION_NOT_FOUND:{edit_loc}"})
                continue
            if lazy_graph is None:
                lazy_graph = repo_graph.build_or_load_repo_test_graph(repo_root)
            res = id_res.resolve_test_identity_list(repo_root, [raw_tid], graph=lazy_graph)
            if len(res["canonical_p0"]) != 1:
                rejected_adds.append({"entry": entry, "reason": f"INVALID_TEST_IDENTITY:{raw_tid}"})
                continue
            cid = res["canonical_p0"][0]
            valid_adds.append({**entry, "canonical_test_id": cid})
    elif patch_obj.get("add"):
        for entry in patch_obj.get("add", []):
            rejected_adds.append({"entry": entry, "reason": f"ARM_{arm}_FORBIDS_ADD"})

    if eff_allow_rem:
        for entry in patch_obj.get("remove", []):
            if not isinstance(entry, dict):
                rejected_removes.append({"entry": entry, "reason": "NOT_DICT"})
                continue
            raw_tid = str(entry.get("test_id") or "").strip()
            ce_type = str(entry.get("counterevidence_type") or "").strip()
            ce_text = str(entry.get("counterevidence") or "").strip()
            src_loc = str(entry.get("source_location") or "").strip()
            target_cid = raw_tid
            if target_cid not in p0_set:
                if lazy_graph is None:
                    lazy_graph = repo_graph.build_or_load_repo_test_graph(repo_root)
                res = id_res.resolve_test_identity_list(repo_root, [raw_tid], graph=lazy_graph)
                if len(res["canonical_p0"]) == 1 and res["canonical_p0"][0] in p0_set:
                    target_cid = res["canonical_p0"][0]
                else:
                    rejected_removes.append({"entry": entry, "reason": f"TARGET_NOT_IN_P0:{raw_tid}"})
                    continue
            if ce_type not in COUNTEREVIDENCE_TYPES:
                rejected_removes.append({"entry": entry, "reason": f"INVALID_COUNTEREVIDENCE_TYPE:{ce_type}"})
                continue
            if len(ce_text) < 8:
                rejected_removes.append({"entry": entry, "reason": "COUNTEREVIDENCE_TOO_SHORT"})
                continue
            if not _file_ref_exists(repo_root, src_loc, allow_task_input=True):
                rejected_removes.append({"entry": entry, "reason": f"SOURCE_LOCATION_NOT_FOUND:{src_loc}"})
                continue
            valid_removes.append({**entry, "canonical_test_id": target_cid})

        for cl_entry in patch_obj.get("remove_clusters", []) or []:
            if not isinstance(cl_entry, dict):
                rejected_removes.append({"entry": cl_entry, "reason": "CLUSTER_NOT_DICT"})
                continue
            cl_id = str(cl_entry.get("cluster_id") or "").strip()
            ce_type = str(cl_entry.get("counterevidence_type") or "").strip()
            ce_text = str(cl_entry.get("counterevidence") or "").strip()
            src_loc = str(cl_entry.get("source_location") or "").strip()
            raw_excs = cl_entry.get("keep_exceptions") or []
            if cl_id not in cluster_map:
                rejected_removes.append({"entry": cl_entry, "reason": f"UNKNOWN_CLUSTER_ID:{cl_id}"})
                continue
            if ce_type not in COUNTEREVIDENCE_TYPES:
                rejected_removes.append({"entry": cl_entry, "reason": f"INVALID_COUNTEREVIDENCE_TYPE:{ce_type}"})
                continue
            if len(ce_text) < 8:
                rejected_removes.append({"entry": cl_entry, "reason": "COUNTEREVIDENCE_TOO_SHORT"})
                continue
            if not _file_ref_exists(repo_root, src_loc, allow_task_input=True):
                rejected_removes.append({"entry": cl_entry, "reason": f"SOURCE_LOCATION_NOT_FOUND:{src_loc}"})
                continue
            keep_set = {str(x).strip() for x in raw_excs if str(x).strip()}
            for member_cid in cluster_map[cl_id]["member_ids"]:
                if member_cid not in keep_set:
                    valid_removes.append({
                        "test_id": member_cid,
                        "canonical_test_id": member_cid,
                        "via_cluster_id": cl_id,
                        "counterevidence_type": ce_type,
                        "counterevidence": ce_text,
                        "source_location": src_loc,
                    })
    else:
        for entry in (patch_obj.get("remove", []) + (patch_obj.get("remove_clusters") or [])):
            rejected_removes.append({"entry": entry, "reason": f"ARM_{arm}_FORBIDS_REMOVE"})

    remove_set = {r["canonical_test_id"] for r in valid_removes}
    add_list: list[str] = []
    add_seen: set[str] = set()
    for a in valid_adds:
        cid = a["canonical_test_id"]
        if cid not in add_seen:
            add_seen.add(cid)
            add_list.append(cid)

    # P₁ = (P₀ ∪ ValidAdd) \ ValidRemove preserving deterministic order
    union_list = list(p0) + [cid for cid in add_list if cid not in p0_set]
    p1 = [cid for cid in union_list if cid not in remove_set]

    return {
        "arm": arm,
        "p0_count": len(p0),
        "p1_count": len(p1),
        "p1": p1,
        "applied_add_ids": [cid for cid in add_list if cid not in p0_set and cid not in remove_set],
        "applied_remove_ids": [cid for cid in p0 if cid in remove_set],
        "valid_adds": valid_adds,
        "rejected_adds": rejected_adds,
        "valid_removes": valid_removes,
        "rejected_removes": rejected_removes,
    }


def _cli_main() -> int:
    parser = argparse.ArgumentParser(description="In-container v5 draft profiler & delta-patch verifier")
    parser.add_argument(
        "--pack",
        default=os.environ.get("V5_EVIDENCE_PACK", "/run/v5-meta/p0-evidence-pack.json"),
        help="Path to frozen P0 evidence pack JSON",
    )
    parser.add_argument(
        "--repo",
        default="/workspace",
        help="Path to read-only repository root",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("summary", help="Show P0 clusters and triggered verification gates")

    p_cl = sub.add_parser("inspect-cluster", help="Inspect members and AST snippets of a P0 cluster")
    p_cl.add_argument("--cluster", required=True, help="Cluster ID (e.g. CL-01)")
    p_cl.add_argument("--offset", type=int, default=0)
    p_cl.add_argument("--limit", type=int, default=15)

    p_chk = sub.add_parser("check-patch", help="Dry-run validate a delta-patch JSON file before finalizing")
    p_chk.add_argument("patch_file", help="Path to candidate delta-patch JSON (e.g. /scratch/delta.json)")

    args = parser.parse_args()
    pack = json.loads(Path(args.pack).read_text(encoding="utf-8"))
    repo_root = Path(args.repo)

    if args.cmd == "summary":
        out = {
            "arm": pack.get("arm"),
            "p0_count": pack.get("p0_count"),
            "gate_c_reasons": pack.get("gate_c_reasons", []),
            "gate_d_reasons": pack.get("gate_d_reasons", []),
            "clusters": [
                {k: v for k, v in cl.items() if k != "member_ids"}
                for cl in pack.get("clusters", [])
            ],
            "allowed_counterevidence_types": list(COUNTEREVIDENCE_TYPES),
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "inspect-cluster":
        clusters = {c["cluster_id"]: c for c in pack.get("clusters", [])}
        if args.cluster not in clusters:
            print(json.dumps({"error": f"Unknown cluster {args.cluster}", "available": sorted(clusters)}), file=sys.stderr)
            return 2
        cl = clusters[args.cluster]
        members = cl["member_ids"][args.offset : args.offset + args.limit]
        cands = pack.get("candidates", {})
        details = [
            {
                "test_id": m,
                "lineno": cands.get(m, {}).get("lineno"),
                "has_direct_in_body_target": cands.get(m, {}).get("has_direct_in_body_target"),
                "direct_ident_hits": cands.get(m, {}).get("direct_ident_hits"),
                "raises_targets": cands.get(m, {}).get("raises_targets"),
                "warns_targets": cands.get(m, {}).get("warns_targets"),
                "snippet": cands.get(m, {}).get("snippet", ""),
            }
            for m in members
        ]
        print(json.dumps({
            "cluster_id": args.cluster,
            "total_members": len(cl["member_ids"]),
            "offset": args.offset,
            "shown": len(details),
            "members": details,
        }, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "check-patch":
        raw = Path(args.patch_file).read_text(encoding="utf-8")
        patch_obj = parse_delta_patch_text(raw)
        res = validate_and_apply_delta_patch(
            repo_root=repo_root,
            p0=pack["p0"],
            clusters=pack.get("clusters", []),
            patch_obj=patch_obj,
            arm=pack.get("arm", "E"),
            gate_c_triggered=bool(pack.get("gate_c_triggered", True)),
            gate_d_triggered=bool(pack.get("gate_d_triggered", True)),
        )
        ok = not res["rejected_adds"] and not res["rejected_removes"]
        print(json.dumps({"valid": ok, **res}, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
