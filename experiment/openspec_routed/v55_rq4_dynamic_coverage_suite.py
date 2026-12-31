"""Offline Multi-Repository Method-Level Dynamic Coverage Extractor & 4-Arm `Train-197` RQ4 Ablation Suite (`v5.5-RQ4`).

Implements Option 1 approved by user (strictly offline, `0` online LLM API calls, `¥0.00` spend,
`dev_labels_accessed = False`, `test173_accessed = False`):
1. **100% Reuse of Sealed Full-Base Dynamic Trace Bundles** (`dynamic-trace-artifacts.json`) whenever a
   task's `base_sha` has an existing sealed `TEST_TRACE_BUNDLE` (`test_body_only`).
2. **Isolated `--network none` Targeted Module-Level Dynamic Profiler** for all other repositories:
   - Dynamically resolves local pre-built runner images (`pctm-stage2:<task_id>`, `pctm-stratum-b:<task_id>`,
     or closest PR-era `<repo_prefix>__pr<N>` image).
   - Overlays exact `base_sha` source files from the read-only Stage-1 workspace onto `/repo` inside a
     disposable `--rm --network none` container (guaranteeing 100% `base_sha` Python code identity while
     retaining pre-compiled Cython `.so` extensions where ABI-compatible).
   - Profiles ONLY `test_body_only` calls via `UNIVERSAL_CONTAINER_TRACER_SCRIPT` across the task's
     pre-task Top-15 candidate test files (strictly enforcing per-model `allowed_test_files` isolation).
   - Preserves `partial` / `unavailable` tests as unknown without penalty (`v5.4.2` graceful fallback).
3. **4-Arm Controlled `Train-197` Offline Ablation**:
   - `Arm0_PureStatic_v53` (`RQ3` base static `Top-8`)
   - `Arm1_Static_History_v54` (`RQ2 + RQ3`, `H_0` + `C Tier-1` indirect static)
   - `Arm2_Static_Dynamic_RQ34` (`RQ3 + RQ4`, `C Tier-1` indirect static + `D1/D2` dynamic coverage, NO `H_0`)
   - `Arm3_Full_RQ234` (`RQ2 + RQ3 + RQ4`, full fusion + scatter-aware on-demand `G1 U G2 U G3` router)
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Sequence
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, write_json
from .v51_paired_stage2 import _get_git_head_sha
from .v52_state_features import DEFAULT_SOURCE_INDEX_CACHE, DEFAULT_STAGE1_ROOT
from .v52_structured_contract import is_generic_meta_test_file
from .v53_routed_info_stage2_suite import (
    DEFAULT_OUTPUT_ROOT as V53_OUTPUT_ROOT,
    DEV_SOURCE_INDEX_CACHE,
    HOST_TRAIN_LABELS_JSON,
    MODELS,
)
from .v54_ac_history_indirect_suite import (
    DEFAULT_GIT_CACHE_DIR,
    DEFAULT_MENU_MAX_BYTES,
    DEFAULT_V54_OUTPUT_ROOT,
     DEFAULT_W6_PURE_STATIC_ROOT,
    TwoLevelPlanASelection,
    _GENERIC_SUITE_STEMS,
    extract_title_focus_tokens,
    render_plan_a_two_level_menu_card,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    DEFAULT_TOTAL_MAX_BYTES,
    DynamicCoverageHit,
    IndirectCallHit,
    PreTaskCoChangeLedger,
    TaskDynamicTraceLedger,
    UNIVERSAL_CONTAINER_TRACER_SCRIPT,
    build_or_load_source_index,
    build_tracer_symbol_interval_map,
    discover_dynamic_coverage_candidates,
    discover_indirect_call_candidates,
    extract_base_prod_implicit_spec,
    extract_pre_task_cochange_signals,
    extract_task_clues,
    extract_task_convention_context,
    load_sealed_trace_bundle_ledger,
    make_unavailable_dynamic_ledger,
    score_candidate_convention_profile,
    select_pre_task_target_test_files_for_tracing,
)

V55_RQ4_VERSION = "v55-rq4-dynamic-coverage-and-rq234-fusion-v1.0"
DEFAULT_V55_OUTPUT_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v55-rq4-dynamic-coverage-20261231-v1")
DEFAULT_SEALED_TRACE_ARTIFACTS = Path(
    "/data2/wangzuohit/NLPU-experiments/test-trace/20261112-all98-v2/dynamic-trace-artifacts.json"
)
_PR_NUM_RE = re.compile(r"^(?P<prefix>.+__pr)(?P<num>\d+)$")


def _parse_docker_size_mb(size_str: str) -> float:
    s = (size_str or "").strip().upper()
    m = re.match(r"^([0-9.]+)\s*(GB|MB|KB|B)$", s)
    if not m:
        return 500.0
    val = float(m.group(1))
    unit = m.group(2)
    if unit == "GB":
        return val * 1024.0
    if unit == "MB":
        return val
    if unit == "KB":
        return val / 1024.0
    return val / (1024.0 * 1024.0)


def discover_local_runner_images() -> dict[str, list[tuple[int, str, str]]]:
    """Discover local provisioned `pctm-stage2:*` and `pctm-stratum-b:*` Docker images grouped by `<owner>__<repo>__pr`."""
    try:
        out = subprocess.check_output(
            ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}\t{{.Size}}"],
            text=True,
            timeout=10.0,
        )
    except Exception:
        return {}

    raw_by_prefix: dict[str, list[tuple[int, str, str, float]]] = defaultdict(list)
    seen_tags: set[str] = set()
    lines = sorted(out.splitlines(), key=lambda s: (0 if s.startswith("pctm-stage2:") else 1, s))
    for ln in lines:
        ln = ln.strip()
        if not ln.startswith(("pctm-stage2:", "pctm-stratum-b:")):
            continue
        parts = ln.split("\t")
        img_ref = parts[0]
        sz_mb = _parse_docker_size_mb(parts[1] if len(parts) > 1 else "500MB")
        _, tag = img_ref.split(":", 1)
        if tag in seen_tags:
            continue
        m = _PR_NUM_RE.match(tag)
        if not m:
            continue
        seen_tags.add(tag)
        raw_by_prefix[m.group("prefix")].append((int(m.group("num")), tag, img_ref, sz_mb))

    by_prefix: dict[str, list[tuple[int, str, str]]] = {}
    for pfx, entries in raw_by_prefix.items():
        # Filter out <220MB unprovisioned bare base stubs when >=250MB provisioned images exist for that repo
        provisioned = [(n, t, im) for n, t, im, sz in entries if sz >= 250.0]
        chosen = provisioned if provisioned else [(n, t, im) for n, t, im, _ in entries]
        chosen.sort(key=lambda x: x[0])
        by_prefix[pfx] = chosen
    return by_prefix


def resolve_runner_image_for_task(
    task_id: str,
    images_by_prefix: dict[str, list[tuple[int, str, str]]],
) -> tuple[str | None, str]:
    """Resolve `(docker_image, match_mode)` where `match_mode` is `'exact_task_image'` or `'era_nearest_image'`."""
    m = _PR_NUM_RE.match(task_id)
    if not m:
        return None, "unmatched_task_id"
    pfx = m.group("prefix")
    pr_num = int(m.group("num"))
    cands = images_by_prefix.get(pfx) or []
    if not cands:
        return None, "no_repo_image"
    for c_num, c_tag, c_img in cands:
        if c_tag == task_id:
            return c_img, "exact_task_image"
    best = min(cands, key=lambda x: (abs(x[0] - pr_num), -x[0]))
    return best[2], f"era_nearest_image:{best[1]}"


def run_inprocess_dynamic_profile(
    *,
    index: Any,
    base_sha: str,
    target_test_files: Sequence[str],
    per_file_timeout: int = 12,
    python_executable: str | None = None,
) -> TaskDynamicTraceLedger:
    """Run `UNIVERSAL_CONTAINER_TRACER_SCRIPT` locally in a subprocess (used by unit tests & pure local sandboxes)."""
    sym_map = build_tracer_symbol_interval_map(index)
    py_exe = python_executable or sys.executable
    with tempfile.TemporaryDirectory(prefix="nlpu-rq4-local-") as td:
        td_p = Path(td)
        script_p = td_p / "in_container_tracer.py"
        cfg_p = td_p / "config.json"
        out_p = td_p / "trace_out.json"
        script_p.write_text(UNIVERSAL_CONTAINER_TRACER_SCRIPT, encoding="utf-8")
        write_json(
            cfg_p,
            {
                "repo_root": str(Path(index.repo_root).resolve()),
                "target_test_files": list(target_test_files),
                "per_file_timeout": per_file_timeout,
                "total_runner_timeout": max(20, per_file_timeout * max(1, len(target_test_files))),
                **sym_map,
            },
        )
        proc = subprocess.run(
            [py_exe, str(script_p), str(cfg_p), str(out_p)],
            capture_output=True,
            text=True,
            timeout=max(25, per_file_timeout * max(1, len(target_test_files)) + 10),
            check=False,
        )
        if not out_p.is_file():
            return make_unavailable_dynamic_ledger(
                base_sha,
                f"inprocess_tracer_no_output:rc={proc.returncode}:{proc.stderr[-180:].strip()}",
            )
        try:
            raw = read_json(out_p)
        except Exception as exc:
            return make_unavailable_dynamic_ledger(
                base_sha,
                f"trace_out_read_err:{type(exc).__name__}:{image_match_mode}",
            )
        return TaskDynamicTraceLedger.from_dict(
            {
                **raw,
                "version": V55_RQ4_VERSION,
                "source_kind": "inprocess_profile",
                "base_sha": base_sha,
            }
        )


def run_container_dynamic_profile(
    *,
    task_id: str,
    workspace_dir: Path,
    index: Any,
    base_sha: str,
    docker_image: str,
    image_match_mode: str,
    target_test_files: Sequence[str],
    per_file_timeout: int = 9,
    container_timeout: int = 105,
) -> TaskDynamicTraceLedger:
    """Execute `test_body_only` dynamic tracing inside an isolated `--rm --network none` Docker container."""
    if not target_test_files:
        return make_unavailable_dynamic_ledger(base_sha, "empty_target_test_files")

    sym_map = build_tracer_symbol_interval_map(index)
    t0 = time.time()
    with tempfile.TemporaryDirectory(prefix=f"nlpu-rq4-{task_id[:28]}-") as td:
        td_p = Path(td)
        td_p.chmod(0o777)
        script_p = td_p / "in_container_tracer.py"
        cfg_p = td_p / "config.json"
        out_p = td_p / "trace_out.json"
        script_p.write_text(UNIVERSAL_CONTAINER_TRACER_SCRIPT, encoding="utf-8")
        write_json(
            cfg_p,
            {
                "repo_root": "/repo",
                "target_test_files": list(target_test_files),
                "per_file_timeout": per_file_timeout,
                "total_runner_timeout": min(42, max(20, container_timeout - 50)),
                **sym_map,
            },
        )

        # Fast path: if `/repo` in the image is an empty mountpoint (pure-Python repos), symlink top-level
        # entries from `/ws_ro` in 0.002s (0 disk I/O contention!). Otherwise overlay `.py` onto pre-compiled `/repo`.
        shell_cmd = (
            "umask 0000; mkdir -p /repo && "
            "if [ -z \"$(ls -A /repo 2>/dev/null)\" ]; then "
            "  ln -s /ws_ro/* /repo/ 2>/dev/null || true; "
            "else "
            "  tar -C /ws_ro --exclude=.git --exclude=__pycache__ --exclude='*.pyc' "
            "  --exclude='doc' --exclude='docs' --exclude='galleries' --exclude='examples' "
            "  --exclude='*.png' --exclude='*.pdf' --exclude='*.svg' -cf - . | tar -C /repo -xf -; "
            "fi && "
            "PY='' ; "
            "for p in /opt/venv/bin/python /opt/miniconda3/envs/testbed/bin/python /usr/local/bin/python3 /usr/local/bin/python; do "
            "  if [ -x \"$p\" ]; then PY=\"$p\"; break; fi; "
            "done; "
            "if [ -z \"$PY\" ]; then exit 127; fi; "
            "MPLBACKEND=Agg PYTHONDONTWRITEBYTECODE=1 \"$PY\" /trace_io/in_container_tracer.py /trace_io/config.json /trace_io/trace_out.json; "
            "RC=$?; chmod -R 777 /trace_io 2>/dev/null || true; exit $RC"
        )
        try:
            proc = subprocess.run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    "none",
                    "--cpus",
                    "2",
                    "--memory",
                    "6g",
                    "-v",
                    f"{workspace_dir.resolve()}:/ws_ro:ro",
                    "-v",
                    f"{td_p.resolve()}:/trace_io",
                    docker_image,
                    "sh",
                    "-c",
                    shell_cmd,
                ],
                capture_output=True,
                text=True,
                timeout=container_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return make_unavailable_dynamic_ledger(
                base_sha, f"container_timeout_{container_timeout}s:{image_match_mode}"
            )
        except Exception as exc:
            return make_unavailable_dynamic_ledger(base_sha, f"docker_error:{type(exc).__name__}")

        if not out_p.is_file():
            err_tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
            return make_unavailable_dynamic_ledger(
                base_sha,
                f"no_trace_out:rc={proc.returncode}:{image_match_mode}:{err_tail[0][:140]}",
            )

        try:
            raw = read_json(out_p)
        except Exception as exc:
            return make_unavailable_dynamic_ledger(
                base_sha,
                f"trace_out_read_err:{type(exc).__name__}:{image_match_mode}",
            )
        note_parts = [image_match_mode]
        if raw.get("diagnostic_note"):
            note_parts.append(str(raw["diagnostic_note"]))
        return TaskDynamicTraceLedger.from_dict(
            {
                **raw,
                "version": V55_RQ4_VERSION,
                "source_kind": f"targeted_container_profile:{image_match_mode.split(':', 1)[0]}",
                "base_sha": base_sha,
                "elapsed_seconds": round(time.time() - t0, 3),
                "diagnostic_note": "|".join(note_parts),
            }
        )


# ============================================================================
# Two-Level Representative-File & Sibling Menu Selector with RQ4 Dynamic Fusion
# ============================================================================


def select_rq234_two_level_candidates(
    *,
    index: Any,
    task_markdown: str,
    canonical_p0: Sequence[str],
    base_top8_ids: Sequence[str],
    pool_rows_by_id: dict[str, dict[str, Any]],
    cochange_ledger: PreTaskCoChangeLedger | None = None,
    indirect_hits_by_id: dict[str, IndirectCallHit] | None = None,
    dynamic_hits_by_id: dict[str, DynamicCoverageHit] | None = None,
    conv_profiles_by_id: dict[str, dict[str, float]] | None = None,
    max_rep_files: int = 5,
    max_methods_per_file: int = 6,
    menu_max_bytes: int = DEFAULT_MENU_MAX_BYTES,
    preserve_p0_in_top8: bool = True,
    hard_exclude_generic_meta_suites: bool = True,
) -> TwoLevelPlanASelection:
    """Two-Level Representative-File x Sibling Menu integrating Static (`RQ3`) + History (`RQ2`) + Dynamic (`RQ4`)."""
    p0_set = set(canonical_p0)
    p0_files = {c.split("::", 1)[0] for c in p0_set if "::" in c}
    ind_map = indirect_hits_by_id or {}
    dyn_map = dynamic_hits_by_id or {}
    prof_map = conv_profiles_by_id or {}
    title_toks = extract_title_focus_tokens(task_markdown)
    tmd_low = (task_markdown or "").lower()

    file_co_scores = (cochange_ledger.file_cochange_scores if cochange_ledger else {}) or {}
    file_co_counts = (cochange_ledger.file_cochange_counts if cochange_ledger else {}) or {}
    method_co_counts = (cochange_ledger.method_cochange_counts if cochange_ledger else {}) or {}

    h0_extra_cands: dict[str, int] = {}
    if method_co_counts or file_co_scores:
        top_h0_focus_files = {
            fp
            for fp, fsc in sorted(file_co_scores.items(), key=lambda kv: -kv[1])[:4]
            if fsc >= 0.32
        }
        h0_rel_files = {k.split("::", 1)[0] for k in method_co_counts} | top_h0_focus_files
        if h0_rel_files:
            file_method_total: Counter[str] = Counter()
            by_file_leaf: dict[str, list[str]] = defaultdict(list)
            by_focus_file: dict[str, list[str]] = defaultdict(list)
            for tid_k in index.tests_by_id:
                fp_k = tid_k.split("::", 1)[0]
                if fp_k in h0_rel_files:
                    file_method_total[fp_k] += 1
                    lf_k = tid_k.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
                    by_file_leaf[f"{fp_k}::{lf_k}"].append(tid_k)
                    if fp_k in top_h0_focus_files:
                        by_focus_file[fp_k].append(tid_k)
            for m_key, m_cnt in sorted(method_co_counts.items(), key=lambda kv: (-kv[1], kv[0])):
                fp_k = m_key.split("::", 1)[0]
                if file_method_total[fp_k] < 45 or m_cnt >= 2:
                    for tid_k in by_file_leaf.get(m_key) or ():
                        if tid_k not in h0_extra_cands and len(h0_extra_cands) < 22:
                            h0_extra_cands[tid_k] = 14 + 2 * len(h0_extra_cands)
            for fp_k in sorted(top_h0_focus_files, key=lambda k: -file_co_scores[k])[:2]:
                if 1 <= file_method_total[fp_k] <= 24:
                    for tid_k in by_focus_file[fp_k][:12]:
                        if tid_k not in h0_extra_cands and len(h0_extra_cands) < 30:
                            h0_extra_cands[tid_k] = 24 + len(h0_extra_cands)

    ind_effective_rank: dict[str, int] = {}
    for idx_i, (ic_id, _) in enumerate(
        sorted(ind_map.items(), key=lambda kv: (-kv[1].indirect_score, kv[1].prod_hops + kv[1].test_hops, kv[0]))
    ):
        ind_effective_rank[ic_id] = min(48, 14 + 2 * idx_i)

    dyn_effective_rank: dict[str, int] = {}
    for idx_d, (dc_id, _) in enumerate(
        sorted(dyn_map.items(), key=lambda kv: (-kv[1].dynamic_score, kv[1].covering_test_count, kv[1].min_call_depth, kv[0]))
    ):
        dyn_effective_rank[dc_id] = min(46, 12 + 2 * idx_d)

    all_cand_ids = sorted(
        (set(pool_rows_by_id.keys()) | set(ind_map.keys()) | set(h0_extra_cands.keys()) | set(dyn_map.keys())) - p0_set
    )
    all_cand_ids = [
        c
        for c in all_cand_ids
        if c in index.tests_by_id
        and not (hard_exclude_generic_meta_suites and is_generic_meta_test_file(c.split("::", 1)[0], tmd_low))
    ]

    if preserve_p0_in_top8:
        kept_top8 = [c for c in base_top8_ids if c in index.tests_by_id][:8]
    else:
        kept_top8 = [c for c in base_top8_ids if c not in p0_set and c in index.tests_by_id][:8]
    top8_files = {c.split("::", 1)[0] for c in kept_top8}

    by_file_scored: dict[str, list[tuple[float, str, list[str]]]] = defaultdict(list)
    global_cand_scores: dict[str, float] = {}
    tags_by_id: dict[str, list[str]] = {}

    for cid in all_cand_ids:
        fp = cid.split("::", 1)[0]
        leaf = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
        r = pool_rows_by_id.get(cid) or {}
        prof = prof_map.get(cid) or {}
        ind_hit = ind_map.get(cid)
        dyn_hit = dyn_map.get(cid)
        t_rec = index.tests_by_id.get(cid) or {}

        pool_rk = int(r["unified_pool_rank"]) if "unified_pool_rank" in r else 95
        alt_rk = min(
            ind_effective_rank.get(cid, 95),
            h0_extra_cands.get(cid, 95),
            dyn_effective_rank.get(cid, 95),
        )
        base_rk = min(pool_rk, alt_rk)
        sc = -float(min(base_rk, 95))
        tags: list[str] = []

        # Rule 1 (R1): Function-level pre-task Git history co-change (`H0 <= base_sha`)
        m_h0_cnt = int(method_co_counts.get(f"{fp}::{leaf}", 0))
        if m_h0_cnt > 0:
            sc += 26.0 + min(8.0, 2.0 * m_h0_cnt)
            tags.append(f"H0:{m_h0_cnt}")

        # Rule 6 (R6 - RQ4): Verified `test_body_only` low-frequency runtime execution of focal target / P0-shared prod fn
        # Additive boost scaled by specificity so verified H0 / static direct bindings are never crowded out
        if dyn_hit is not None and dyn_hit.covering_test_count <= 20:
            dyn_boost = 9.0 + min(11.0, 0.95 * float(dyn_hit.dynamic_score))
            if dyn_hit.covering_test_count <= 6:
                dyn_boost += 4.0
            sc += dyn_boost
            tags.append(dyn_hit.summary_tag)

        # Rule 2 (R2): Calls or targets Title's primary focal symbol
        has_direct_call = bool(
            r.get("ep_symbol_call")
            or str(r.get("a_target_call_match") or "none") != "none"
            or prof.get("a1_title_or_primary_target_call", 0.0) >= 0.9
        )
        title_leaf_match = any(tok in leaf for tok in title_toks)
        if prof.get("a1_title_or_primary_target_call", 0.0) >= 0.9 or (
            title_leaf_match and (has_direct_call or ind_hit is not None or dyn_hit is not None)
        ):
            sc += 22.0
            tags.append("Tgt")
        elif title_leaf_match:
            sc += 11.0
            tags.append("Sym")

        # Rule 3 (R3): Multi-case `@parametrize` / `for`-loop / `subTest` table host
        decs_low = " ".join(str(d).lower() for d in (t_rec.get("decorators") or []))
        is_multicase = bool(
            prof.get("b1_multi_case_or_subtest_host", 0.0) >= 0.9
            or str(r.get("a_case_table_owner") or "") in ("parametrize_table", "explicit_case_list")
            or "parametrize" in decs_low
        )
        if is_multicase:
            sc += 15.0
            tags.append("Tbl")

        # Rule 4 (R4): Test-body error literal, custom exception, config setting, or task kwarg collision
        has_body_contract = bool(
            prof.get("a3_c2_c3_contract_collision", 0.0) >= 0.7
            or r.get("ep_kwarg")
            or r.get("b_has_explicit_task_kwarg")
            or r.get("ep_exception")
            or r.get("ep_boundary_literal")
            or r.get("has_flowing_boundary")
        )
        if has_body_contract:
            sc += 18.0
            tags.append("Body")

        # Rule 5 (R5): Static direct / 1-4 hop indirect call hierarchy
        if has_direct_call:
            sc += 16.0
            tags.append("Call")
            if ind_hit is not None:
                sc += 3.0
        elif ind_hit is not None:
            tot_h = ind_hit.prod_hops + ind_hit.test_hops
            hop_base = 12.5 if tot_h <= 2 else 8.5
            sc += hop_base + min(4.0, 0.45 * float(ind_hit.indirect_score))
            tags.append(f"Ind{tot_h}h")

        global_cand_scores[cid] = sc
        tags_by_id[cid] = tags
        by_file_scored[fp].append((sc, cid, tags))

    for fp in by_file_scored:
        by_file_scored[fp].sort(key=lambda x: (-x[0], x[1]))

    if len(kept_top8) < 8:
        kept_set = set(kept_top8)
        for cid, _ in sorted(global_cand_scores.items(), key=lambda kv: (-kv[1], kv[0])):
            if cid not in kept_set:
                kept_top8.append(cid)
                kept_set.add(cid)
                top8_files.add(cid.split("::", 1)[0])
                if len(kept_top8) == 8:
                    break

    # Precompute best high-specificity dynamic hit score per file (`covering_test_count <= 15`)
    best_dyn_by_file: dict[str, float] = defaultdict(float)
    for dc_id, dh in dyn_map.items():
        if "::" in dc_id and dh.covering_test_count <= 15:
            fp_d = dc_id.split("::", 1)[0]
            best_dyn_by_file[fp_d] = max(best_dyn_by_file[fp_d], float(dh.dynamic_score))

    def _score_rep_file(fp: str) -> float:
        entries = by_file_scored[fp]
        best_m_sc = entries[0][0]
        top2_mean = sum(x[0] for x in entries[:2]) / min(2, len(entries))
        f_sc = 0.65 * best_m_sc + 0.35 * top2_mean

        if fp in file_co_scores:
            f_sc += 24.0 * min(1.8, 0.5 + float(file_co_scores[fp])) + min(8.0, 1.5 * int(file_co_counts.get(fp, 0)))

        if fp in best_dyn_by_file:
            f_sc += min(14.0, 1.15 * best_dyn_by_file[fp])

        if fp in top8_files:
            f_sc += 20.0
        if fp in p0_files:
            f_sc += 16.0

        raw_stem = Path(fp.lower()).stem
        if raw_stem in {"tests", "test"} and len(Path(fp).parts) >= 2:
            f_stem = re.sub(r"_tests$|^test_", "", Path(fp.lower()).parent.name)
        else:
            f_stem = re.sub(r"^test_|_test$", "", raw_stem)

        best_a2 = max(
            (prof_map.get(cid, {}).get("a2_prod_to_test_module_match", 0.0) for _, cid, _ in entries[:4]),
            default=0.0,
        )
        if best_a2 >= 0.85 or any(tok == f_stem or tok in f_stem for tok in title_toks):
            f_sc += 18.0
        elif any(tok in fp.lower() for tok in title_toks):
            f_sc += 9.0

        if f_stem in _GENERIC_SUITE_STEMS:
            f_sc -= 22.0
        return f_sc

    rep_files = sorted(by_file_scored.keys(), key=lambda fp: (-_score_rep_file(fp), fp))[:max_rep_files]

    kept_top8_set = set(kept_top8)
    menu_ids_by_file: dict[str, list[str]] = {}
    for fp in rep_files:
        non_top8_siblings = [cid for _, cid, _ in by_file_scored[fp] if cid not in kept_top8_set]
        if non_top8_siblings:
            menu_ids_by_file[fp] = non_top8_siblings[:max_methods_per_file]

    menu_md, menu_b, rendered_menu_ids = render_plan_a_two_level_menu_card(
        index=index,
        representative_files=rep_files,
        menu_ids_by_file=menu_ids_by_file,
        menu_tags_by_id=tags_by_id,
        primary_top8_set=set(kept_top8),
        max_bytes=menu_max_bytes,
    )

    rendered_set = set(rendered_menu_ids)
    trimmed_by_file = {
        fp: [c for c in cids if c in rendered_set]
        for fp, cids in menu_ids_by_file.items()
        if any(c in rendered_set for c in cids)
    }
    all_exposed = list(dict.fromkeys([*kept_top8, *rendered_menu_ids]))

    return TwoLevelPlanASelection(
        primary_top8_ids=kept_top8,
        representative_files=list(trimmed_by_file.keys()),
        menu_ids_by_file=trimmed_by_file,
        menu_tags_by_id={c: tags_by_id.get(c, []) for c in all_exposed},
        all_exposed_ids=all_exposed,
        menu_markdown=menu_md,
        menu_bytes=menu_b,
    )


def build_additive_rq234_selection(
    *,
    index: Any,
    task_markdown: str,
    canonical_p0: Sequence[str],
    base_top8_ids: Sequence[str],
    pool_rows_by_id: dict[str, dict[str, Any]],
    cochange_ledger: PreTaskCoChangeLedger | None,
    indirect_hits_by_id: dict[str, IndirectCallHit] | None,
    dynamic_hits_by_id: dict[str, DynamicCoverageHit] | None,
    conv_profiles_by_id: dict[str, dict[str, float]] | None,
    base_rq23_selection: TwoLevelPlanASelection,
    arm2_rq34_selection: TwoLevelPlanASelection,
    base_rq23_ondemand_attached: bool,
    base_rq23_ondemand_reason: str,
    net_new_api_veto: bool,
    menu_max_bytes: int = DEFAULT_MENU_MAX_BYTES,
) -> tuple[TwoLevelPlanASelection, bool, str, TwoLevelPlanASelection]:
    """Strictly additive `RQ2 + RQ3 + RQ4` layered fusion:

    1. Preserves 100% of `base_rq23_selection` (`v5.4.2` Static + History) items so `RQ4` NEVER crowds out
       verified `H_0` or `C Tier-1` candidates (`Arm3 >= Arm1` monotonically).
    2. Annotates existing exposed items with `(D:N)` / `(DP:N)` runtime execution tags and merges unseen
       high-ranking `Arm2` (`RQ3 + RQ4`) + high-specificity `RQ4` dynamic discoveries ordered by
       `Arm2` structural/convention rank (breaking multi-caller ties by static target/table/body score
       rather than alphabetical `test_id`!) within `<= 1,720 B` (`<= 8,192 B` total `T9d`).
    3. For precision-controlled On-Demand routing:
       - If `G1` or `G2` (`v5.4.2`) already attached the menu, keeps it attached with additive `RQ4` enrichment.
       - Otherwise, Gate `G3` attaches a compact `<= 720 B` Dynamic Execution Supplement ONLY when `RQ4`
         discovers an unseen ultra-specific runtime caller (`D1_target_exec` `<= 10` tests in a non-`P0`
         module, or `D2_p0_shared_exec` `<= 6` tests) outside `P0 U Top-8` (`|P0| <= 2`, `not net_new_api_veto`).
    """
    dyn_map = dynamic_hits_by_id or {}
    p0_set = set(canonical_p0)
    p0_files = {c.split("::", 1)[0] for c in p0_set if "::" in c}
    top8_set = set(base_rq23_selection.primary_top8_ids)
    tmd_low = (task_markdown or "").lower()

    # Build structural/convention tie-break rank map from `arm2_rq34_selection` + `pool_rows_by_id`
    arm2_order_rank: dict[str, int] = {}
    for idx_a2, cid_a2 in enumerate(arm2_rq34_selection.all_exposed_ids):
        arm2_order_rank[cid_a2] = idx_a2

    def _cand_tiebreak_key(cid: str, dh: DynamicCoverageHit | None) -> tuple[float, int, int, float, int, str]:
        in_a2 = 1 if cid in arm2_order_rank else 0
        a2_rk = arm2_order_rank.get(cid, 999)
        pool_rk = int((pool_rows_by_id.get(cid) or {}).get("unified_pool_rank", 999))
        d_sc = float(dh.dynamic_score) if dh is not None else 0.0
        n_cov = int(dh.covering_test_count) if dh is not None else 999
        return (-d_sc, -in_a2, a2_rk, float(pool_rk), n_cov, cid)

    base_exposed_set = set(base_rq23_selection.all_exposed_ids)

    # Candidate pool to additively supplement `base_rq23_selection`:
    # (a) Unseen items exposed by `arm2_rq34_selection`, plus
    # (b) Unseen high-specificity `RQ4` dynamic hits (`covering_test_count <= 15`, `min_call_depth <= 3`).
    supplement_ids: list[str] = []
    seen_supp: set[str] = set()
    for cid_a2 in arm2_rq34_selection.all_exposed_ids:
        if (
            cid_a2 not in base_exposed_set
            and cid_a2 not in top8_set
            and cid_a2 not in p0_set
            and cid_a2 in index.tests_by_id
            and not is_generic_meta_test_file(cid_a2.split("::", 1)[0], tmd_low)
        ):
            supplement_ids.append(cid_a2)
            seen_supp.add(cid_a2)

    qualifying_dyn = sorted(
        (
            dh
            for cid, dh in dyn_map.items()
            if cid not in p0_set
            and cid in index.tests_by_id
            and dh.covering_test_count <= 15
            and dh.min_call_depth <= 3
            and dh.dynamic_score >= 8.2
            and not is_generic_meta_test_file(cid.split("::", 1)[0], tmd_low)
        ),
        key=lambda h: _cand_tiebreak_key(h.test_id, h),
    )
    for dh in qualifying_dyn:
        if dh.test_id not in base_exposed_set and dh.test_id not in top8_set and dh.test_id not in seen_supp:
            supplement_ids.append(dh.test_id)
            seen_supp.add(dh.test_id)

    # 1. Build strictly additive Always-On `Arm3` selection:
    # First measure exact byte size needed to keep 100% of `base_rq23_selection`, then fill up to `1,720 B`!
    merged_rep_files = list(base_rq23_selection.representative_files)
    merged_by_file: dict[str, list[str]] = {
        fp: list(cids) for fp, cids in base_rq23_selection.menu_ids_by_file.items()
    }
    merged_tags: dict[str, list[str]] = {
        cid: list(tgs) for cid, tgs in base_rq23_selection.menu_tags_by_id.items()
    }
    for cid_a2, tgs_a2 in arm2_rq34_selection.menu_tags_by_id.items():
        if cid_a2 not in merged_tags:
            merged_tags[cid_a2] = list(tgs_a2)
    for cid_e, dh_e in dyn_map.items():
        cur = list(merged_tags.get(cid_e) or [])
        if dh_e.summary_tag not in cur:
            cur = [dh_e.summary_tag, *cur]
        merged_tags[cid_e] = cur[:4]

    added_dyn_cnt = 0
    for scid in supplement_ids:
        fp_d = scid.split("::", 1)[0]
        if fp_d not in merged_by_file:
            if len(merged_rep_files) >= 6:
                continue
            merged_rep_files.append(fp_d)
            merged_by_file[fp_d] = []
        if len(merged_by_file[fp_d]) >= 7:
            continue
        merged_by_file[fp_d].append(scid)
        if not merged_tags.get(scid):
            dh_s = dyn_map.get(scid)
            if dh_s is not None:
                merged_tags[scid] = [dh_s.summary_tag, "Tgt" if dh_s.bridge_channel.startswith("D1_") else "Shr"]
        base_exposed_set.add(scid)
        added_dyn_cnt += 1
        if added_dyn_cnt >= 8:
            break

    eff_cap = min(1720, menu_max_bytes + 370)
    full_md, full_b, full_rendered = render_plan_a_two_level_menu_card(
        index=index,
        representative_files=merged_rep_files,
        menu_ids_by_file=merged_by_file,
        menu_tags_by_id=merged_tags,
        primary_top8_set=top8_set,
        max_bytes=eff_cap,
    )
    # Guarantee monotonic superset of `base_rq23_selection.all_exposed_ids` even if `(D:N)` tag prefixes grew lines
    req_menu_ids = [c for c in base_rq23_selection.all_exposed_ids if c not in top8_set]
    if not (set(req_menu_ids) <= set(full_rendered)):
        full_md, full_b, full_rendered = render_plan_a_two_level_menu_card(
            index=index,
            representative_files=merged_rep_files,
            menu_ids_by_file=merged_by_file,
            menu_tags_by_id=base_rq23_selection.menu_tags_by_id | {
                k: v for k, v in merged_tags.items() if k not in base_rq23_selection.menu_tags_by_id
            },
            primary_top8_set=top8_set,
            max_bytes=eff_cap,
        )

    ren_set = set(full_rendered)
    arm3_full_sel = TwoLevelPlanASelection(
        primary_top8_ids=list(base_rq23_selection.primary_top8_ids),
        representative_files=[fp for fp in merged_rep_files if any(c in ren_set for c in merged_by_file.get(fp, ()))],
        menu_ids_by_file={
            fp: [c for c in merged_by_file[fp] if c in ren_set]
            for fp in merged_rep_files
            if any(c in ren_set for c in merged_by_file.get(fp, ()))
        },
        menu_tags_by_id={c: merged_tags.get(c, []) for c in [*base_rq23_selection.primary_top8_ids, *full_rendered]},
        all_exposed_ids=list(dict.fromkeys([*base_rq23_selection.primary_top8_ids, *full_rendered])),
        menu_markdown=full_md,
        menu_bytes=full_b,
    )

    # 2. On-Demand Precision-Controlled Selection:
    if base_rq23_ondemand_attached:
        return arm3_full_sel, True, base_rq23_ondemand_reason, arm3_full_sel

    if net_new_api_veto or len(p0_set) > 2:
        return arm3_full_sel, False, base_rq23_ondemand_reason, arm3_full_sel

    # Gate G3: Surgical dynamic-dispatch rescue!
    # Triggers ONLY when `RQ4` discovers an unseen high-confidence runtime caller outside `P0 U Top-8`
    # that is ALSO ranked inside `arm3_full_sel.all_exposed_ids` (so G3 never fires on low-ranked noise!):
    #   (a) `D1_target_exec` (`<= 9` covering tests, `depth <= 2`, `score >= 11.2`), OR
    #   (b) `D2_p0_shared_exec` (`<= 6` covering tests, `depth <= 2`, `score >= 9.0`)!
    arm3_menu_only_set = set(arm3_full_sel.all_exposed_ids) - (p0_set | top8_set)
    g3_trigger_hits = [
        dh
        for dh in qualifying_dyn
        if dh.test_id in arm3_menu_only_set
        and (
            (
                dh.bridge_channel == "D1_target_exec"
                and dh.covering_test_count <= 9
                and dh.min_call_depth <= 2
                and dh.dynamic_score >= 11.2
            )
            or (
                dh.bridge_channel == "D2_p0_shared_exec"
                and dh.covering_test_count <= 6
                and dh.min_call_depth <= 2
                and dh.dynamic_score >= 9.0
            )
        )
    ]
    if not g3_trigger_hits:
        return arm3_full_sel, False, base_rq23_ondemand_reason, arm3_full_sel

    return arm3_full_sel, True, f"G3_unseen_rq4_{g3_trigger_hits[0].bridge_channel}", arm3_full_sel


def should_attach_on_demand_rq234_menu(
    *,
    canonical_p0: Sequence[str],
    top8_ids: Sequence[str],
    selection: TwoLevelPlanASelection,
    net_new_api_veto: bool,
    has_inlined_issue: bool,
    cochange_ledger: PreTaskCoChangeLedger | None,
    dynamic_hits_by_id: dict[str, DynamicCoverageHit] | None,
) -> tuple[bool, str]:
    """Scatter-aware pre-task on-demand gate (`G1` scattered empty-P0 + `G2` unseen H0 module + `G3` unseen high-spec RQ4 dynamic hit)."""
    if net_new_api_veto:
        return False, "net_new_api_veto"
    if selection.menu_bytes <= 0 or not selection.representative_files:
        return False, "empty_supplementary_menu"

    n_p0 = len(canonical_p0)
    top8_set = set(top8_ids)
    p0_set = set(canonical_p0)
    already_shown = p0_set | top8_set
    top8_files = {c.split("::", 1)[0] for c in top8_ids if "::" in c}

    # Gate G1: Empty P0 with scattered Top-8 (>= 3 distinct test files)
    if n_p0 == 0 and len(top8_files) >= 3:
        return True, "G1_empty_p0_scattered_top8"

    # Gate G2: Compact P0 (1 <= |P0| <= 3) without inlined issue where H0 reveals an unseen co-evolving test module
    if 1 <= n_p0 <= 3 and (not has_inlined_issue) and cochange_ledger is not None:
        covered_files = {c.split("::", 1)[0] for c in already_shown if "::" in c}
        f_scores = cochange_ledger.file_cochange_scores or {}
        m_counts = cochange_ledger.method_cochange_counts or {}
        for fp in selection.representative_files:
            if fp in covered_files:
                continue
            has_fn_co = any(k.startswith(f"{fp}::") and cnt >= 1 for k, cnt in m_counts.items())
            if float(f_scores.get(fp, 0.0)) >= 0.40 and has_fn_co:
                return True, "G2_unseen_h0_cochange_module"

    # Gate G3 (RQ4): Surgical dynamic-dispatch gap (`|P0| <= 2`): attaches ONLY when `test_body_only` runtime
    # profiling discovers an ultra-specific (`<= 10` covering tests, shallow depth `<= 2`, `score >= 10.5`)
    # dynamic target caller in a module NOT already covered by `P0`, rescuing plugin/CLI/callback blindspots
    # without waking tasks whose `P0` or `Top-8` already localized the module.
    if n_p0 <= 2 and dynamic_hits_by_id:
        p0_files = {c.split("::", 1)[0] for c in p0_set if "::" in c}
        menu_only_ids = [c for c in selection.all_exposed_ids if c not in already_shown]
        for cid in menu_only_ids:
            dh = dynamic_hits_by_id.get(cid)
            if dh is None:
                continue
            fp_c = cid.split("::", 1)[0]
            if (
                fp_c not in p0_files
                and dh.covering_test_count <= 10
                and dh.min_call_depth <= 2
                and dh.dynamic_score >= 10.5
            ):
                return True, f"G3_unseen_rq4_{dh.bridge_channel}"

    if n_p0 == 0:
        return False, "top8_already_concentrated"
    return False, "main_top8_sufficient"


# ============================================================================
# Offline Multi-Repo Dynamic Trace Cache Builder (`Train-197` & `Dev-63`)
# ============================================================================


def _collect_single_task_dynamic_ledger(
    *,
    tid: str,
    cmeta: dict[str, Any],
    p0_union_seeds: Sequence[str],
    sealed_artifacts_by_sha: dict[str, dict[str, Any]],
    images_by_prefix: dict[str, list[tuple[int, str, str]]],
    git_cache_dir: Path,
    source_index_cache_dir: Path,
    cache_out_path: Path,
    max_trace_files: int = 15,
    reuse_existing_cache: bool = True,
) -> dict[str, Any]:
    base_sha = str(cmeta["base_sha"])
    if reuse_existing_cache and cache_out_path.is_file():
        try:
            raw_cached = read_json(cache_out_path)
            note_c = str(raw_cached.get("diagnostic_note") or "")
            st_c = str(raw_cached.get("collection_status") or "unavailable")
            # Automatically re-run prior I/O-timeout or permission-error entries while reusing all completed caches!
            if (
                str(raw_cached.get("base_sha") or "") == base_sha
                and not note_c.startswith(("container_timeout_", "trace_out_read_err:"))
                and (st_c in {"ok", "partial"} or "ModuleNotFound" in note_c or "exact_task_image" in note_c or "era_nearest_image" in note_c)
            ):
                if st_c in {"ok", "partial"} or raw_cached.get("repo_unrunnable_confirmed"):
                    return {
                        "task_id": tid,
                        "repo": tid.split("__")[0],
                        "status": st_c,
                        "source_kind": str(raw_cached.get("source_kind") or "unavailable"),
                        "complete_test_count": int(raw_cached.get("complete_test_count") or 0),
                        "elapsed_seconds": float(raw_cached.get("elapsed_seconds") or 0.0),
                        "reused_cache": True,
                        "note": note_c,
                    }
        except Exception:
            pass

    tdir = Path(cmeta["stage1_task_dir"])
    ws = tdir / "workspace"
    idx = build_or_load_source_index(ws, cache_dir=source_index_cache_dir, use_disk_cache=True)

    # Path A: 100% reuse of sealed full-base dynamic trace bundle when available (`Scrapy` 36/36 Train + 5/5 Dev)
    if base_sha in sealed_artifacts_by_sha:
        man_p = Path(sealed_artifacts_by_sha[base_sha]["path"])
        ledger = load_sealed_trace_bundle_ledger(bundle_manifest_path=man_p, base_sha=base_sha, index=idx)
        cache_out_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(
            cache_out_path,
            {
                "version": ledger.version,
                "source_kind": "sealed_full_bundle",
                "base_sha": base_sha,
                "collection_status": ledger.collection_status,
                "complete_test_count": ledger.complete_test_count,
                "partial_test_count": ledger.partial_test_count,
                "unavailable_test_count": ledger.unavailable_test_count,
                "elapsed_seconds": 0.0,
                "bundle_manifest_path": str(man_p),
                "diagnostic_note": ledger.diagnostic_note,
            },
        )
        return {
            "task_id": tid,
            "repo": tid.split("__")[0],
            "status": ledger.collection_status,
            "source_kind": ledger.source_kind,
            "complete_test_count": ledger.complete_test_count,
            "elapsed_seconds": 0.0,
            "reused_cache": False,
            "note": ledger.diagnostic_note,
        }

    # Path B: Targeted Top-15 candidate test file execution inside isolated `--network none` container
    docker_img, match_mode = resolve_runner_image_for_task(tid, images_by_prefix)
    if not docker_img:
        ledger = make_unavailable_dynamic_ledger(base_sha, match_mode)
        cache_out_path.parent.mkdir(parents=True, exist_ok=True)
        write_json(cache_out_path, ledger.to_dict())
        return {
            "task_id": tid,
            "repo": tid.split("__")[0],
            "status": "unavailable",
            "source_kind": "unavailable",
            "complete_test_count": 0,
            "elapsed_seconds": 0.0,
            "reused_cache": False,
            "note": match_mode,
        }

    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    raw_clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=raw_clues)
    indirect_hits, _ = discover_indirect_call_candidates(
        idx, task_md, clues=raw_clues, spec=spec, max_hops=4, max_candidates=45
    )
    grounded_pf = set(spec.grounded_prod_files[:6]) | {
        str(p.get("path")).strip("/")
        for p in raw_clues.explicit_paths
        if p.get("path") and "test" not in str(p.get("path")).lower()
    }
    test_file_sizes = dict(Counter(t_id.split("::", 1)[0] for t_id in idx.tests_by_id))
    repo_slug = str(cmeta["repo"]).replace("/", "__")
    git_dir = git_cache_dir / f"{repo_slug}.git"
    cochange = extract_pre_task_cochange_signals(
        git_dir=git_dir if git_dir.is_dir() else None,
        base_sha=base_sha,
        grounded_prod_files=sorted(grounded_pf),
        test_file_method_counts=test_file_sizes,
    )

    # Model-agnostic pool union (ranks averaged across pre-extracted unified pool) + seed files cached together;
    # per-model `allowed_test_files` strictly filters out the other model's P0 files at query time!
    merged_pool: dict[str, dict[str, Any]] = {}
    for m in MODELS:
        for cid, row in (((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}).items():
            rk = int(row.get("unified_pool_rank", 999))
            if cid not in merged_pool or rk < int(merged_pool[cid].get("unified_pool_rank", 999)):
                merged_pool[cid] = row

    agnostic_top15 = select_pre_task_target_test_files_for_tracing(
        index=idx,
        task_markdown=task_md,
        pool_rows_by_id=merged_pool,
        cochange_file_scores=cochange.file_cochange_scores,
        indirect_hits_by_id=indirect_hits,
        seed_test_ids=(),
        max_files=max_trace_files,
    )
    p0_seed_files = [
        sid.split("::", 1)[0]
        for sid in p0_union_seeds
        if "::" in sid and sid in idx.tests_by_id
    ]
    files_to_trace = list(dict.fromkeys([*agnostic_top15, *p0_seed_files]))[: max_trace_files + 4]

    ledger = run_container_dynamic_profile(
        task_id=tid,
        workspace_dir=ws,
        index=idx,
        base_sha=base_sha,
        docker_image=docker_img,
        image_match_mode=match_mode,
        target_test_files=files_to_trace,
        per_file_timeout=9,
        container_timeout=105,
    )
    cache_out_path.parent.mkdir(parents=True, exist_ok=True)
    write_json(cache_out_path, ledger.to_dict())
    return {
        "task_id": tid,
        "repo": tid.split("__")[0],
        "status": ledger.collection_status,
        "source_kind": ledger.source_kind,
        "complete_test_count": ledger.complete_test_count,
        "elapsed_seconds": ledger.elapsed_seconds,
        "reused_cache": False,
        "note": ledger.diagnostic_note,
    }


def collect_split_dynamic_coverage_cache(
    *,
    split_name: str = "train197",
    v53_root: Path = V53_OUTPUT_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    sealed_trace_artifacts_json: Path = DEFAULT_SEALED_TRACE_ARTIFACTS,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    max_workers: int = 8,
    max_trace_files: int = 15,
    reuse_existing_cache: bool = True,
) -> dict[str, Any]:
    """Build per-task method-level dynamic trace cache for `train197` (zero LLM calls, zero labels read)."""
    t0 = time.time()
    is_train = split_name == "train197"
    split_cache = read_json(
        v53_root / ("cache/train197-unified-extracted.json" if is_train else "cache/dev63-unified-extracted.json")
    )
    src_idx_cache = DEFAULT_SOURCE_INDEX_CACHE if is_train else DEV_SOURCE_INDEX_CACHE

    p0_union_by_tid: dict[str, set[str]] = defaultdict(set)
    if is_train:
        for m in MODELS:
            sf = DEFAULT_STAGE1_ROOT / m / "native-train-seals.jsonl"
            for ln in sf.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    r = json.loads(ln)
                    p0_union_by_tid[str(r["task_id"])].update(r.get("canonical_p0") or [])
    else:
        from .v53_routed_info_stage2_suite import HIST_DEV63_ROOT

        for m in MODELS:
            sf = HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl"
            for ln in sf.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    r = json.loads(ln)
                    p0_union_by_tid[str(r["task_id"])].update(r.get("canonical_p0") or [])

    sealed_by_sha: dict[str, dict[str, Any]] = {}
    if sealed_trace_artifacts_json.is_file():
        sealed_by_sha = dict((read_json(sealed_trace_artifacts_json).get("artifacts")) or {})

    images_by_prefix = discover_local_runner_images()
    cache_dir = output_root / "trace_cache" / split_name
    cache_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, max_workers)) as pool:
        futs = {
            pool.submit(
                _collect_single_task_dynamic_ledger,
                tid=tid,
                cmeta=cmeta,
                p0_union_seeds=sorted(p0_union_by_tid.get(tid, set())),
                sealed_artifacts_by_sha=sealed_by_sha,
                images_by_prefix=images_by_prefix,
                git_cache_dir=git_cache_dir,
                source_index_cache_dir=src_idx_cache,
                cache_out_path=cache_dir / f"{tid}.json",
                max_trace_files=max_trace_files,
                reuse_existing_cache=reuse_existing_cache,
            ): tid
            for tid, cmeta in sorted(split_cache.items())
        }
        for fut in as_completed(futs):
            rows.append(fut.result())

    rows.sort(key=lambda r: str(r["task_id"]))
    by_repo_stats: dict[str, dict[str, Any]] = {}
    for r in rows:
        repo = str(r["repo"])
        st = by_repo_stats.setdefault(
            repo,
            {"total_tasks": 0, "ok_tasks": 0, "partial_tasks": 0, "unavailable_tasks": 0, "complete_tests_sum": 0, "elapsed_sec_sum": 0.0},
        )
        st["total_tasks"] += 1
        if r["status"] == "ok":
            st["ok_tasks"] += 1
        elif r["status"] == "partial":
            st["partial_tasks"] += 1
        else:
            st["unavailable_tasks"] += 1
        st["complete_tests_sum"] += int(r["complete_test_count"])
        st["elapsed_sec_sum"] = round(st["elapsed_sec_sum"] + float(r["elapsed_seconds"]), 2)

    summary = {
        "schema": "v55-rq4-dynamic-collection-summary-v1",
        "version": V55_RQ4_VERSION,
        "split": split_name,
        "created_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "wall_clock_seconds": round(time.time() - t0, 2),
        "total_tasks": len(rows),
        "ok_tasks": sum(1 for r in rows if r["status"] == "ok"),
        "partial_tasks": sum(1 for r in rows if r["status"] == "partial"),
        "unavailable_tasks": sum(1 for r in rows if r["status"] == "unavailable"),
        "total_complete_test_traces": sum(int(r["complete_test_count"]) for r in rows),
        "labels_accessed": False,
        "test173_accessed": False,
        "by_repo": dict(sorted(by_repo_stats.items())),
        "tasks": rows,
    }
    write_json(output_root / f"{split_name}-dynamic-collection-summary.json", summary)
    return summary


# ============================================================================
# 4-Arm Controlled `Train-197` Offline RQ4 Ablation (`RQ2` vs `RQ3` vs `RQ4`)
# ============================================================================


def _ablation_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    (
        tid,
        cmeta,
        p0_by_model,
        top8_by_model,
        trace_cache_path_str,
        git_cache_dir_str,
        src_cache_dir_str,
    ) = args_tuple

    tdir = Path(cmeta["stage1_task_dir"])
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    idx = build_or_load_source_index(ws, cache_dir=Path(src_cache_dir_str), use_disk_cache=True)

    raw_clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=raw_clues)
    conv_ctx = extract_task_convention_context(task_md, idx, clues=raw_clues, spec=spec)

    # 1. Static 1-4 hop indirect call bridge (RQ3)
    indirect_hits, _ = discover_indirect_call_candidates(
        idx, task_md, clues=raw_clues, spec=spec, max_hops=4, max_candidates=45
    )

    # 2. Pre-task Git co-change history H0 <= base_sha (RQ2)
    grounded_pf = set(spec.grounded_prod_files[:6]) | {
        str(p.get("path")).strip("/")
        for p in raw_clues.explicit_paths
        if p.get("path") and "test" not in str(p.get("path")).lower()
    }
    test_file_sizes = dict(Counter(t_id.split("::", 1)[0] for t_id in idx.tests_by_id))
    repo_slug = str(cmeta["repo"]).replace("/", "__")
    git_dir = Path(git_cache_dir_str) / f"{repo_slug}.git"
    cochange = extract_pre_task_cochange_signals(
        git_dir=git_dir if git_dir.is_dir() else None,
        base_sha=str(cmeta["base_sha"]),
        grounded_prod_files=sorted(grounded_pf),
        test_file_method_counts=test_file_sizes,
    )

    # 3. Pre-task Dynamic Coverage Ledger (RQ4)
    tc_path = Path(trace_cache_path_str)
    if tc_path.is_file():
        raw_tc = read_json(tc_path)
        if raw_tc.get("bundle_manifest_path"):
            dyn_ledger = load_sealed_trace_bundle_ledger(
                bundle_manifest_path=Path(str(raw_tc["bundle_manifest_path"])),
                base_sha=str(cmeta["base_sha"]),
                index=idx,
            )
        else:
            dyn_ledger = TaskDynamicTraceLedger.from_dict(raw_tc)
    else:
        dyn_ledger = make_unavailable_dynamic_ledger(str(cmeta["base_sha"]), "missing_cache")

    # Precompute strict per-model `allowed_test_files` for targeted container traces (0 cross-model P0 coupling!)
    merged_pool: dict[str, dict[str, Any]] = {}
    for m in MODELS:
        for cid, row in (((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}).items():
            rk = int(row.get("unified_pool_rank", 999))
            if cid not in merged_pool or rk < int(merged_pool[cid].get("unified_pool_rank", 999)):
                merged_pool[cid] = row
    agnostic_top15 = set(
        select_pre_task_target_test_files_for_tracing(
            index=idx,
            task_markdown=task_md,
            pool_rows_by_id=merged_pool,
            cochange_file_scores=cochange.file_cochange_scores,
            indirect_hits_by_id=indirect_hits,
            seed_test_ids=(),
            max_files=15,
        )
    )

    dyn_hits_by_model: dict[str, dict[str, DynamicCoverageHit]] = {}
    dyn_diag_by_model: dict[str, dict[str, Any]] = {}
    cand_union: set[str] = set(indirect_hits.keys())

    for m in MODELS:
        p0_m = list(p0_by_model.get(m) or [])
        allowed_files = (
            None
            if dyn_ledger.source_kind == "sealed_full_bundle"
            else (agnostic_top15 | {s.split("::", 1)[0] for s in p0_m if "::" in s})
        )
        dh_m, ddiag_m = discover_dynamic_coverage_candidates(
            index=idx,
            task_markdown=task_md,
            ledger=dyn_ledger,
            canonical_p0=p0_m,
            allowed_test_files=allowed_files,
            clues=raw_clues,
            spec=spec,
        )
        dyn_hits_by_model[m] = dh_m
        dyn_diag_by_model[m] = ddiag_m
        cand_union.update(dh_m.keys())
        rows_m = ((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}
        cand_union.update(
            c for c, _ in sorted(rows_m.items(), key=lambda kv: int(kv[1].get("unified_pool_rank", 999)))[:40]
        )
        cand_union.update(top8_by_model.get(m) or [])

    top_h0_files = set(sorted(cochange.file_cochange_scores, key=lambda k: -cochange.file_cochange_scores[k])[:6])
    if top_h0_files or cochange.method_cochange_counts:
        m_co_keys = set(cochange.method_cochange_counts.keys())
        for cid in idx.tests_by_id:
            fp_c = cid.split("::", 1)[0]
            if fp_c in top_h0_files and test_file_sizes.get(fp_c, 999) <= 35:
                cand_union.add(cid)
            elif m_co_keys:
                lf_c = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
                if f"{fp_c}::{lf_c}" in m_co_keys and test_file_sizes.get(fp_c, 999) < 45:
                    cand_union.add(cid)

    prof_map: dict[str, dict[str, float]] = {}
    for cid in cand_union:
        if cid in idx.tests_by_id:
            p = score_candidate_convention_profile(cid, idx, conv_ctx)
            prof_map[cid] = {**p.axis_a, **p.axis_b}

    per_model_out: dict[str, Any] = {}
    for m in MODELS:
        p0_m = list(p0_by_model.get(m) or [])
        base_top8 = list(top8_by_model.get(m) or [])
        rows_m = dict((((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}))
        dh_m = dyn_hits_by_model[m]

        # Arm 1: Static + History (v5.4.2: RQ2 + RQ3, NO RQ4 dynamic)
        sel_rq23 = select_rq234_two_level_candidates(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_m,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=indirect_hits,
            dynamic_hits_by_id=None,
            conv_profiles_by_id=prof_map,
            menu_max_bytes=DEFAULT_MENU_MAX_BYTES,
        )
        od_rq23, rsn_rq23 = should_attach_on_demand_rq234_menu(
            canonical_p0=p0_m,
            top8_ids=base_top8,
            selection=sel_rq23,
            net_new_api_veto=bool(spec.net_new_api_veto),
            has_inlined_issue=bool(spec.has_inlined_issue),
            cochange_ledger=cochange,
            dynamic_hits_by_id=None,
        )

        # Arm 2: Static + Dynamic ONLY (RQ3 + RQ4, NO H0 Git history — isolates RQ4!)
        sel_rq34 = select_rq234_two_level_candidates(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_m,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=None,
            indirect_hits_by_id=indirect_hits,
            dynamic_hits_by_id=dh_m,
            conv_profiles_by_id=prof_map,
            menu_max_bytes=DEFAULT_MENU_MAX_BYTES,
        )

        # Arm 3: Strictly Additive Layered Static + History + Dynamic (RQ2 + RQ3 + RQ4)
        sel_rq234, od_rq234, rsn_rq234, sel_rq234_od = build_additive_rq234_selection(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_m,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=indirect_hits,
            dynamic_hits_by_id=dh_m,
            conv_profiles_by_id=prof_map,
            base_rq23_selection=sel_rq23,
            arm2_rq34_selection=sel_rq34,
            base_rq23_ondemand_attached=od_rq23,
            base_rq23_ondemand_reason=rsn_rq23,
            net_new_api_veto=bool(spec.net_new_api_veto),
            menu_max_bytes=DEFAULT_MENU_MAX_BYTES,
        )

        per_model_out[m] = {
            "base_top8": base_top8,
            "dyn_diag": dyn_diag_by_model[m],
            "rq23_exposed": sel_rq23.all_exposed_ids,
            "rq23_ondemand_attached": od_rq23,
            "rq23_ondemand_reason": rsn_rq23,
            "rq23_ondemand_exposed": sel_rq23.all_exposed_ids if od_rq23 else base_top8,
            "rq34_exposed": sel_rq34.all_exposed_ids,
            "rq234_exposed": sel_rq234.all_exposed_ids,
            "rq234_menu_bytes": sel_rq234.menu_bytes,
            "rq234_ondemand_attached": od_rq234,
            "rq234_ondemand_reason": rsn_rq234,
            "rq234_ondemand_exposed": sel_rq234_od.all_exposed_ids if od_rq234 else base_top8,
            "dyn_hits": {k: v.to_dict() for k in dh_m for v in [dh_m[k]]},
        }

    return {
        "task_id": tid,
        "dynamic_status": dyn_ledger.collection_status,
        "dynamic_source": dyn_ledger.source_kind,
        "models": per_model_out,
    }


def evaluate_train197_offline_rq4_ablation(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    w6_root: Path = DEFAULT_W6_PURE_STATIC_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    workers: int = 16,
) -> dict[str, Any]:
    """Run 4-Arm Controlled Offline `Train-197` (`156` Pos + `40` Neg) Ablation for RQ4 Dynamic Coverage."""
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)

    p0_by_tid_m: dict[str, dict[str, list[str]]] = defaultdict(dict)
    for m in MODELS:
        sf = DEFAULT_STAGE1_ROOT / m / "native-train-seals.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                p0_by_tid_m[str(r["task_id"])][m] = list(r.get("canonical_p0") or [])

    # Load frozen pure-static Top-8 lists (W6 / v5.3 unified top-8)
    top8_by_tid_m: dict[str, dict[str, list[str]]] = defaultdict(dict)
    top8_jsonl = v53_root / "train197/shared/train197-unified-w6-top8-lists.jsonl"
    if top8_jsonl.is_file():
        for ln in top8_jsonl.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                top8_by_tid_m[str(o["task_id"])][str(o["model"])] = list(o.get("displayed_ids") or [])
    else:
        for m in MODELS:
            pdoc = read_json(w6_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")
            for it in pdoc.get("items") or []:
                top8_by_tid_m[str(it["task_id"])][m] = list(it.get("displayed_candidate_ids") or [])

    trace_cache_dir = output_root / "trace_cache/train197"
    pos_156 = sorted(
        t for t, r in train_cache.items() if r["dataset"] == "train_pos157" and t != "scrapy__scrapy__pr8067"
    )
    neg_40 = sorted(t for t, r in train_cache.items() if "neg" in str(r["dataset"]))

    jobs = [
        (
            tid,
            train_cache[tid],
            p0_by_tid_m[tid],
            top8_by_tid_m[tid],
            str(trace_cache_dir / f"{tid}.json"),
            str(git_cache_dir),
            str(DEFAULT_SOURCE_INDEX_CACHE),
        )
        for tid in sorted(train_cache.keys())
    ]

    res_by_tid: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for r in pool.map(_ablation_task_worker, jobs):
            res_by_tid[str(r["task_id"])] = r

    scorecard_by_model: dict[str, Any] = {}
    for m in MODELS:
        def _eval_arm(get_exposed_fn: Any) -> dict[str, Any]:
            non_p0_gold_total = 0
            non_p0_gold_visible = 0
            prs_with_missed_p0 = 0
            prs_any_missed_visible = 0
            prs_all_gold_visible = 0
            top8_tp_preserved = 0
            top8_tp_total = 0
            rescued_vs_top8: list[dict[str, Any]] = []

            # Exclude >25-gold mega-sweeps in a separate normal-PR slice metric as well
            norm_missed_total = 0
            norm_missed_visible = 0

            for tid in pos_156:
                gold = set(labels_map[tid]["gold_testcases"])
                p0_s = set(p0_by_tid_m[tid].get(m) or [])
                base_t8 = set(res_by_tid[tid]["models"][m]["base_top8"])
                exposed = set(get_exposed_fn(tid))
                vis_all = p0_s | exposed

                missed = gold - p0_s
                t8_tp = missed & base_t8
                top8_tp_total += len(t8_tp)
                top8_tp_preserved += len(t8_tp & exposed)

                non_p0_gold_total += len(missed)
                non_p0_gold_visible += len(missed & exposed)
                if len(gold) <= 25:
                    norm_missed_total += len(missed)
                    norm_missed_visible += len(missed & exposed)

                if missed:
                    prs_with_missed_p0 += 1
                    if missed & exposed:
                        prs_any_missed_visible += 1
                if gold <= vis_all:
                    prs_all_gold_visible += 1

                newly_vis = sorted((missed & exposed) - base_t8)
                if newly_vis:
                    dh_map = res_by_tid[tid]["models"][m]["dyn_hits"]
                    rescued_vs_top8.append(
                        {
                            "task_id": tid,
                            "newly_visible_gold": newly_vis,
                            "dynamic_hits_on_gold": {
                                g: dh_map[g]["summary_tag"] + ":" + dh_map[g]["focal_prod_def"]
                                for g in newly_vis
                                if g in dh_map
                            },
                        }
                    )

            return {
                "pos_tasks": len(pos_156),
                "top8_tp_preservation_pct": round(100.0 * top8_tp_preserved / max(1, top8_tp_total), 2),
                "non_p0_gold_visible_count": non_p0_gold_visible,
                "non_p0_gold_total_count": non_p0_gold_total,
                "normal_pr_le25_non_p0_gold_visible": f"{norm_missed_visible}/{norm_missed_total} ({100.0 * norm_missed_visible / max(1, norm_missed_total):.2f}%)",
                "prs_with_any_missed_gold_visible": f"{prs_any_missed_visible}/{prs_with_missed_p0}",
                "prs_with_100pct_gold_visible": f"{prs_all_gold_visible}/{len(pos_156)} ({100.0 * prs_all_gold_visible / len(pos_156):.2f}%)",
                "newly_rescued_prs_beyond_top8_count": len(rescued_vs_top8),
                "newly_rescued_prs_beyond_top8": rescued_vs_top8,
            }

        arm0 = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["base_top8"])
        arm1_full = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["rq23_exposed"])
        arm2_full = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["rq34_exposed"])
        arm3_full = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["rq234_exposed"])
        arm1_od = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["rq23_ondemand_exposed"])
        arm3_od = _eval_arm(lambda tid: res_by_tid[tid]["models"][m]["rq234_ondemand_exposed"])

        # Count G1/G2/G3 triggers across Pos-156 and Neg-40
        od_reasons_pos = Counter(res_by_tid[t]["models"][m]["rq234_ondemand_reason"] for t in pos_156)
        od_reasons_neg = Counter(res_by_tid[t]["models"][m]["rq234_ondemand_reason"] for t in neg_40)
        g3_delta_pos = [
            t
            for t in pos_156
            if res_by_tid[t]["models"][m]["rq234_ondemand_attached"]
            and not res_by_tid[t]["models"][m]["rq23_ondemand_attached"]
        ]
        g3_delta_neg = [
            t
            for t in neg_40
            if res_by_tid[t]["models"][m]["rq234_ondemand_attached"]
            and not res_by_tid[t]["models"][m]["rq23_ondemand_attached"]
        ]
        max_menu_b = max(int(res_by_tid[t]["models"][m]["rq234_menu_bytes"]) for t in (*pos_156, *neg_40))

        scorecard_by_model[m] = {
            "max_supplementary_menu_bytes": max_menu_b,
            "t9d_menu_budget_ok": max_menu_b <= 1720,
            "ondemand_pos156_reason_counts": dict(od_reasons_pos),
            "ondemand_neg40_reason_counts": dict(od_reasons_neg),
            "new_g3_dynamic_triggered_pos_tasks": g3_delta_pos,
            "new_g3_dynamic_triggered_neg_tasks": g3_delta_neg,
            "arms_always_on_5x6_recall": {
                "Arm0_PureStatic_Top8_RQ3": arm0,
                "Arm1_Static_Plus_History_RQ23": arm1_full,
                "Arm2_Static_Plus_Dynamic_RQ34": arm2_full,
                "Arm3_Full_Static_History_Dynamic_RQ234": arm3_full,
            },
            "arms_ondemand_routed_precision_controlled": {
                "V54_2_OnDemand_Static_History_RQ23": arm1_od,
                "V55_OnDemand_Static_History_Dynamic_RQ234": arm3_od,
            },
        }

    out = {
        "schema": "v55-rq4-train197-offline-ablation-v1",
        "version": V55_RQ4_VERSION,
        "evaluated_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "live_llm_calls": 0,
        "dev63_labels_accessed": False,
        "test173_accessed": False,
        "models": scorecard_by_model,
    }
    write_json(output_root / "train197-rq4-offline-ablation-scorecard.json", out)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline Multi-Repo Dynamic Coverage Extractor & 4-Arm RQ4 Ablation Suite.")
    parser.add_argument("--v53-root", type=Path, default=V53_OUTPUT_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_V55_OUTPUT_ROOT)
    parser.add_argument("--sealed-trace-artifacts", type=Path, default=DEFAULT_SEALED_TRACE_ARTIFACTS)
    parser.add_argument("--git-cache-dir", type=Path, default=DEFAULT_GIT_CACHE_DIR)
    parser.add_argument("--collect-train197", action="store_true")
    parser.add_argument("--collect-dev63", action="store_true")
    parser.add_argument("--evaluate-offline", action="store_true")
    parser.add_argument("--max-workers", type=int, default=8)
    parser.add_argument("--eval-workers", type=int, default=16)
    parser.add_argument("--max-trace-files", type=int, default=15)
    parser.add_argument("--no-reuse-cache", action="store_true")
    args = parser.parse_args(argv)

    ran = False
    if args.collect_train197:
        ran = True
        res = collect_split_dynamic_coverage_cache(
            split_name="train197",
            v53_root=args.v53_root,
            output_root=args.output_root,
            sealed_trace_artifacts_json=args.sealed_trace_artifacts,
            git_cache_dir=args.git_cache_dir,
            max_workers=args.max_workers,
            max_trace_files=args.max_trace_files,
            reuse_existing_cache=not args.no_reuse_cache,
        )
        print(json.dumps({k: v for k, v in res.items() if k != "tasks"}, indent=2, ensure_ascii=False))
    if args.collect_dev63:
        ran = True
        res = collect_split_dynamic_coverage_cache(
            split_name="dev63",
            v53_root=args.v53_root,
            output_root=args.output_root,
            sealed_trace_artifacts_json=args.sealed_trace_artifacts,
            git_cache_dir=args.git_cache_dir,
            max_workers=args.max_workers,
            max_trace_files=args.max_trace_files,
            reuse_existing_cache=not args.no_reuse_cache,
        )
        print(json.dumps({k: v for k, v in res.items() if k != "tasks"}, indent=2, ensure_ascii=False))
    if args.evaluate_offline or not ran:
        res = evaluate_train197_offline_rq4_ablation(
            v53_root=args.v53_root,
            output_root=args.output_root,
            git_cache_dir=args.git_cache_dir,
            workers=args.eval_workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
