"""v5.3 Upstream Gate-B Offline LORO Verification Suite (`BaseProdImplicitSpec` + `SuiteConventionDiscriminator`).

Executes the complete pre-registered `$0.00` offline Gate-B evaluation strictly on `Train-197`
(`156` positive policy tasks + `40` `Neg-40` negative tasks; `393` sealed dual-model records),
with ZERO `Dev-63` / `Test-173` access and ZERO external LLM calls:

1. **Module 1 (`BaseProdImplicitSpec`) — Strict Nested 7-Repo LORO Retrieval & Contract Card Audit**:
   - Clue grounding recovery (`zero_sym` reduction on `Pos-NoIss-92`) & production-anchor precision.
   - `EqRRF@8/@20/@30` and nested 7-repo LORO `W6@8` (`8,192 B` locations-trimmed) lift vs frozen
     baseline across `Pos-NoIss (92)`, `Pos-WithIss (64)`, `no_scrapy`, and all 7 individual repos.
   - Programmatic `<= 1,200 B` `Implicit Production Contract Card` hygiene check across all `196` tasks
     (`0` byte overflows, `0` invalid spans, `0` test file/identifier leaks).
2. **Module 2 (`SuiteConventionDiscriminator`) — Anti-Confounded Same-Retriever Evaluation**:
   - **Benchmark 2a**: Within-PR candidate ranking (`Gold` vs `Pool \\ G`) on `Pos-156` & `Pos-NoIss-92`
     under 7-repo LORO (`AUROC`, `MRR`, `P@1` vs `EqRRF` and `B0`).
   - **Benchmark 2b**: PR-level `Pos-NoIss` vs `Neg-40` (and `Empty-P0` subset) using the exact same
     retriever's Top-K candidates under **strict 6-repo LORO excluding `scrapy`**, reporting 6-repo
     macro-averaged within-repo AUROC, pooled AUROC & PR-AUC (`EqRRF-only`, `Axis A`, `Axis B`, `Axis A+B`),
     and automated Pearson/Spearman Confounder Correlation Audit vs `r1_prose_words` & `r1_unexpanded_ref_count`.
   - **Benchmark 2c**: Replay on sealed `Train-197` `W6_8_S_E4_ND` + `B0_8_S` Stage-2 `P0 == 0` additions.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import hashlib
import json
import math
from pathlib import Path
import random
import sys
import time
from typing import Any, Sequence
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_ranker import DualPoolRanker, has_qualified_review_hook
from .v52_loro_eval import DEFAULT_PHASE0_DIR, DEFAULT_TRAIN_LABELS, _set_prf, _write_csv
from .v52_single_arm_runner import load_cached_source_index_payload
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
)
from .v52_structured_contract import V52_SINGLE_ARM, apply_v52_structured_delta, parse_v52_structured_delta
from .v52_w6_ranker import compute_eqrrf_5channel_ranks, fit_w6_policy, select_w6_topn_for_width
from .v52_w6_stage2_suite import DEFAULT_W6_STAGE2_ROOT, FROZEN_T13C_ROOT, MODELS, SEALED_W6_LISTS_JSONL

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    DEFAULT_CONTRACT_CARD_MAX_BYTES,
    SuiteConventionModel,
    aggregate_topk_pr_convention_features,
    assert_zero_confounder_features,
    audit_contract_card_hygiene,
    build_or_load_source_index,
    compute_implicit_enriched_eqrrf_ranks,
    enrich_task_clues_with_implicit_spec,
    extract_base_prod_implicit_spec,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_convention_context,
    extract_task_evidence,
    render_implicit_production_contract_card,
    score_candidate_convention_profile,
)
from public_static_evidence.analyzers import TaskEvidenceBundle, _deep_inspect_test_method  # type: ignore
from public_static_evidence.location_renderer import _format_evidence_block, canonical_json_str  # type: ignore

TRAIN_TN3_DIR = Path("/data2/wangzuohit/NLPU-experiments/autoresearch-tn3-cache-v1")
TRAIN_TN3_PUBLIC_JSON = TRAIN_TN3_DIR / "public_tn3_393_bundle.json"
TRAIN_TN3_HOST_JSON = TRAIN_TN3_DIR / "host-only/tn3_eval_index.json"
TRAIN_FOLDS_JSON = TRAIN_TN3_DIR / "deliverables-tn3n-v1/folds.json"
DEFAULT_ANALYSIS_OUT_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v53-upstream-20261228")

OUTER_REPOS_7: tuple[str, ...] = (
    "ansible/ansible",
    "django/django",
    "matplotlib/matplotlib",
    "pandas-dev/pandas",
    "psf/requests",
    "scikit-learn/scikit-learn",
    "scrapy/scrapy",
)
SHARED_REPOS_6_NO_SCRAPY: tuple[str, ...] = tuple(r for r in OUTER_REPOS_7 if r != "scrapy/scrapy")
STAT_SEED = 20261225
MAX_LOCATIONS_BYTES = 8192


def _locations_block_bytes(ordered_ids: list[str], locs_map: dict[str, dict[str, Any]]) -> int:
    locs = [locs_map[c] for c in ordered_ids]
    s_json = canonical_json_str({"locations": locs})
    blk, _, _ = _format_evidence_block(s_json)
    return len(blk.encode("utf-8"))


def _trim_to_8kib_locations_budget(
    add_ids: list[str],
    rev_ids: list[str],
    locs_map: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str], list[str]]:
    a_cur = list(add_ids)
    r_cur = list(rev_ids)
    while (a_cur or r_cur) and _locations_block_bytes(a_cur + r_cur, locs_map) > MAX_LOCATIONS_BYTES:
        if len(a_cur) >= len(r_cur) and a_cur:
            a_cur.pop()
        elif r_cur:
            r_cur.pop()
        else:
            a_cur.pop()
    return a_cur, r_cur, a_cur + r_cur


def _auroc(y_true: Sequence[int], y_score: Sequence[float]) -> float:
    pairs = sorted(zip(y_score, y_true), key=lambda x: x[0])
    n_pos = sum(1 for _, y in pairs if y == 1)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5
    # Tie-aware Mann-Whitney rank sum
    n = len(pairs)
    ranks = [0.0] * n
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(pairs[j][0] - pairs[i][0]) <= 1e-12:
            j += 1
        avg_rk = 0.5 * ((i + 1) + j)
        for k in range(i, j):
            ranks[k] = avg_rk
        i = j
    pos_rank_sum = sum(rk for rk, (_, y) in zip(ranks, pairs) if y == 1)
    return (pos_rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def _pr_auc(y_true: Sequence[int], y_score: Sequence[float]) -> float:
    n_pos = sum(1 for y in y_true if y == 1)
    if n_pos == 0 or not y_true:
        return 0.0
    ordered = sorted(zip(y_score, y_true), key=lambda x: (-x[0], x[1]))
    tp = 0
    fp = 0
    ap = 0.0
    for _, y in ordered:
        if y == 1:
            tp += 1
            ap += tp / (tp + fp)
        else:
            fp += 1
    return ap / n_pos


def _pearson_r(xs: Sequence[float], ys: Sequence[float]) -> float:
    n = len(xs)
    if n < 3:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx <= 1e-12 or vy <= 1e-12:
        return 0.0
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / math.sqrt(vx * vy)


def _spearman_rho(xs: Sequence[float], ys: Sequence[float]) -> float:
    def _rank_vec(vals: Sequence[float]) -> list[float]:
        idx_vals = sorted(enumerate(vals), key=lambda kv: kv[1])
        out = [0.0] * len(vals)
        i = 0
        while i < len(idx_vals):
            j = i + 1
            while j < len(idx_vals) and abs(idx_vals[j][1] - idx_vals[i][1]) <= 1e-12:
                j += 1
            avg_r = 0.5 * ((i + 1) + j)
            for k in range(i, j):
                out[idx_vals[k][0]] = avg_r
            i = j
        return out

    return _pearson_r(_rank_vec(xs), _rank_vec(ys))


def _upstream_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    """Zero-oracle per-task worker extracting `BaseProdImplicitSpec`, enriched `EqRRF`, and `SuiteConvention` profiles."""
    tid, task_dir_str, models_cfg, orig_d_by_model = args_tuple
    tdir = Path(task_dir_str)
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    idx = build_or_load_source_index(ws, cache_dir=DEFAULT_SOURCE_INDEX_CACHE, use_disk_cache=True)
    clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=clues)
    card_text = render_implicit_production_contract_card(spec, idx, max_bytes=DEFAULT_CONTRACT_CARD_MAX_BYTES)
    card_errs = audit_contract_card_hygiene(card_text, idx, max_bytes=DEFAULT_CONTRACT_CARD_MAX_BYTES)

    conv_ctx = extract_task_convention_context(task_md, idx, clues=clues, spec=spec)

    # All production leaves/stems grounded by `BaseProdImplicitSpec` (for anchor-precision audit on host)
    grounded_leaves_for_audit = sorted(
        {str(d["leaf"]).lower() for d in spec.grounded_prod_defs}
        | {str(c4["public_entrypoint"]).lower() for c4 in spec.c4_public_entrypoint_bridge}
    )
    grounded_tests_exercising_anchor: set[str] = set()
    for lf in grounded_leaves_for_audit:
        grounded_tests_exercising_anchor.update(idx.tests_by_called_leaf_lower.get(lf) or [])
    for t_rec in idx.all_tests:
        tl = str(t_rec["rel_path"]).lower()
        t_stem = Path(tl).stem.replace("test_", "").replace("_test", "")
        for gst in conv_ctx["grounded_file_stems"]:
            if gst == t_stem or f"_{gst}" in t_stem or f"{gst}_" in t_stem:
                grounded_tests_exercising_anchor.add(str(t_rec["test_id"]))
        t_parts = {pt.lower().lstrip("_") for pt in Path(tl).parts[:-1]}
        for ds in conv_ctx["grounded_dir_sets"]:
            if len(ds) >= 2 and ds.issubset(t_parts):
                grounded_tests_exercising_anchor.add(str(t_rec["test_id"]))

    ast_by_file: dict[str, ast.Module] = {}
    file_lines_cache: dict[str, list[str]] = {}

    def _ensure_parsed(rel: str) -> ast.Module | None:
        if rel in ast_by_file:
            return ast_by_file[rel]
        fpath = idx.repo_root / rel
        if not fpath.is_file():
            return None
        raw = fpath.read_bytes()
        if hashlib.sha256(raw).hexdigest() != idx.file_hashes.get(rel):
            return None
        src = raw.decode("utf-8", errors="replace")
        file_lines_cache[rel] = src.splitlines()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                mod = ast.parse(src)
        except SyntaxError:
            return None
        ast_by_file[rel] = mod
        return mod

    per_model_out: dict[str, dict[str, Any]] = {}
    profile_cache: dict[str, dict[str, Any]] = {}

    def _get_prof(cid: str) -> dict[str, Any]:
        p = profile_cache.get(cid)
        if p is None:
            p = score_candidate_convention_profile(cid, idx, conv_ctx).to_dict()
            profile_cache[cid] = p
        return p

    for model, m_info in models_cfg.items():
        if not m_info["sealed"]:
            continue
        p0_list: list[str] = m_info["p0_list"]
        old_orig_rows: list[dict[str, Any]] = orig_d_by_model[model]
        old_by_id = {str(r["test_id"]): r for r in old_orig_rows}

        base_rrf_meta, _ = compute_eqrrf_5channel_ranks(idx, clues, p0_list)
        enr_rrf_meta, enr_mdefs, _ = compute_implicit_enriched_eqrrf_ranks(
            idx, task_md, clues=clues, canonical_p0=p0_list, spec=spec
        )

        # Upstream Problem 1: enrich D-layer clues across all `without_inlined_issue` tasks (`Pos-NoIss` & `Neg-40` alike)
        # without mutating `old_by_id` review properties or demoting existing `raw_deep_rank`!
        enr_clues = enrich_task_clues_with_implicit_spec(clues, spec, index=idx)
        if (not spec.has_inlined_issue) and (
            spec.repo_grounded_anchors or spec.c4_public_entrypoint_bridge or spec.c2_warning_exception_literals
        ):
            enr_bundle = extract_task_evidence(
                task_id=tid,
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0_list,
                clues_override=enr_clues,
            )
            new_d_rows, _ = extract_d_layer_structural_features(
                index=idx,
                bundle=enr_bundle,
                task_markdown=task_md,
                canonical_p0=p0_list,
                model_profile=model,
            )
            new_by_id = {str(r["test_id"]): r for r in new_d_rows}
            orig_by_id: dict[str, dict[str, Any]] = {}
            for cid_d, orow in old_by_id.items():
                if cid_d in new_by_id and not orow.get("in_p0"):
                    nr = dict(new_by_id[cid_d])
                    for b_col in (
                        "ep_symbol_call", "ep_explicit_file", "ep_module_stem", "ep_symbol_name",
                        "ep_boundary_literal", "ep_kwarg", "ep_literal", "ep_env_guard",
                        "ep_exception", "ep_bm25_lexical", "has_flowing_boundary",
                    ):
                        nr[b_col] = bool(nr.get(b_col) or orow.get(b_col))
                    for i_col in ("fact_count_01", "fact_count_02", "fact_count_03", "fact_count_04", "cat_count", "resolved_fact_count"):
                        nr[i_col] = max(int(nr.get(i_col) or 0), int(orow.get(i_col) or 0))
                    nr["raw_score"] = max(float(nr.get("raw_score") or 0.0), float(orow.get("raw_score") or 0.0))
                    nr["raw_deep_rank"] = min(int(orow["raw_deep_rank"]), int(nr["raw_deep_rank"]))
                    orig_by_id[cid_d] = nr
                else:
                    orig_by_id[cid_d] = dict(orow)
            # Admit high-precision grounded D discoveries (`ep_symbol_call` or `>=2` fact categories + `>=3` EqRRF channels in top-10)
            for cid_n, nr in new_by_id.items():
                if cid_n in orig_by_id or nr.get("in_p0"):
                    continue
                rm_n = enr_rrf_meta.get(cid_n) or {}
                has_grounded_d_call = bool(
                    nr.get("ep_symbol_call")
                    or str(nr.get("a_target_call_match") or "none") in {"exact_prod_binding", "callee_leaf_match", "helper_forwarded"}
                    or int(nr.get("cat_count") or 0) >= 2
                )
                if (
                    has_grounded_d_call
                    and int(rm_n.get("eqrrf_channels_hit", 0)) >= 3
                    and int(rm_n.get("eqrrf_full_rank", 999)) <= 10
                ):
                    orig_by_id[cid_n] = dict(nr)
            d_cap = max(len(old_orig_rows), min(len(old_orig_rows) + 4, len(orig_by_id)))
        else:
            orig_by_id = dict(old_by_id)
            d_cap = len(old_orig_rows)

        base_sorted = sorted(base_rrf_meta.keys(), key=lambda t: (int(base_rrf_meta[t]["eqrrf_full_rank"]), t))
        enr_sorted = sorted(enr_rrf_meta.keys(), key=lambda t: (int(enr_rrf_meta[t]["eqrrf_full_rank"]), t))
        enr_pool_tids = enr_sorted[:d_cap]
        enr_pool_rank_map = {t: r_i for r_i, t in enumerate(enr_pool_tids, start=1)}

        p0_resolvable = [c for c in p0_list if c in idx.tests_by_id]
        extra_tids = sorted((set(enr_pool_tids) | set(p0_resolvable)) - set(orig_by_id.keys()))
        extra_rows_by_id: dict[str, dict[str, Any]] = {}
        if extra_tids:
            extra_groups = []
            for etid in extra_tids:
                t_meta = idx.tests_by_id.get(etid)
                if t_meta is None:
                    continue
                tree = _ensure_parsed(t_meta["rel_path"])
                if tree is None:
                    continue
                epaths: list[str] = []
                rm = enr_rrf_meta.get(etid)
                if rm:
                    if rm["ch_call_rank"] < 999:
                        epaths.append("path_a_symbol_call")
                    if rm["ch_path_rank"] < 999:
                        epaths.append("path_a_symbol_name")
                    if rm["ch_kwarg_rank"] < 999:
                        epaths.append("path_b_kwarg")
                    if rm["ch_guard_rank"] < 999:
                        epaths.append("path_b_env_guard")
                    if rm["ch_bm25_rank"] < 999:
                        epaths.append("path_c_bm25_lexical")
                grp = _deep_inspect_test_method(
                    idx,
                    enr_clues,
                    t_meta,
                    tree,
                    file_lines_cache,
                    enr_mdefs,
                    epaths or ["p0_direct_inspection"],
                    float(rm["eqrrf_score"] * 100.0) if rm else 0.0,
                )
                extra_groups.append(grp)

            if extra_groups:
                mini_bundle = TaskEvidenceBundle(
                    task_id=tid,
                    tree_sha256=idx.tree_sha256,
                    analyzer_version=idx.analyzer_version,
                    clues=enr_clues.to_dict(),
                    candidate_pool_ids=[g.test_id for g in extra_groups],
                    groups=extra_groups,
                    diagnostics={},
                )
                f_rows, _ = extract_d_layer_structural_features(
                    index=idx,
                    bundle=mini_bundle,
                    task_markdown=task_md,
                    canonical_p0=p0_list,
                    model_profile=model,
                )
                for fr in f_rows:
                    fr["raw_deep_rank"] = 999
                    fr["pool_rank"] = None
                    extra_rows_by_id[str(fr["test_id"])] = fr

        union_tids = sorted(
            set(orig_by_id.keys()) | set(extra_rows_by_id.keys()),
            key=lambda c: (
                0 if c in orig_by_id else 1,
                int(orig_by_id[c]["raw_deep_rank"]) if c in orig_by_id else int(enr_pool_rank_map.get(c, 999)),
                c,
            ),
        )
        merged_rows: dict[str, dict[str, Any]] = {}
        locs_by_id: dict[str, dict[str, Any]] = {}
        base_pool_tids = base_sorted[: len(old_orig_rows)]
        for cid in union_tids:
            brow = dict(orig_by_id[cid]) if cid in orig_by_id else dict(extra_rows_by_id[cid])
            rm = enr_rrf_meta.get(
                cid,
                {
                    "eqrrf_score": 0.0,
                    "eqrrf_channels_hit": 0,
                    "eqrrf_full_rank": 999,
                    "ch_call_rank": 999,
                    "ch_path_rank": 999,
                    "ch_kwarg_rank": 999,
                    "ch_guard_rank": 999,
                    "ch_bm25_rank": 999,
                },
            )
            if brow.get("in_p0"):
                # Keep P0 review properties 100% locked to baseline (`0` extra TP review exposure!)
                bm = base_rrf_meta.get(cid) or {
                    "eqrrf_score": 0.0,
                    "eqrrf_channels_hit": 0,
                    "eqrrf_full_rank": 999,
                    "ch_call_rank": 999,
                    "ch_path_rank": 999,
                    "ch_kwarg_rank": 999,
                    "ch_guard_rank": 999,
                    "ch_bm25_rank": 999,
                }
                brow.update(bm)
                brow["in_orig_d"] = cid in old_by_id
                brow["in_eqrrf_d"] = cid in base_pool_tids
                brow["eqrrf_pool_rank"] = (base_pool_tids.index(cid) + 1) if cid in base_pool_tids else 999
                brow["qualified_review_hook"] = bool(cid in old_by_id and has_qualified_review_hook(old_by_id[cid]))
            else:
                bm = base_rrf_meta.get(cid) or {}
                brow["base_eqrrf_score"] = float(bm.get("eqrrf_score") or 0.0)
                brow["base_eqrrf_channels_hit"] = int(bm.get("eqrrf_channels_hit") or 0)
                brow["base_eqrrf_full_rank"] = int(bm.get("eqrrf_full_rank") or 999)
                brow["in_orig_d"] = cid in orig_by_id
                brow["in_eqrrf_d"] = cid in enr_pool_rank_map
                brow["eqrrf_pool_rank"] = int(enr_pool_rank_map.get(cid, 999))
                brow["qualified_review_hook"] = False
                brow.update(rm)
            merged_rows[cid] = brow
            tm = idx.tests_by_id.get(cid)
            if tm is not None:
                locs_by_id[cid] = {
                    "path": str(tm["rel_path"]),
                    "qualified_name": str(tm["qual_name"]),
                    "start_line": int(tm.get("decorator_start_line") or tm["lineno"]),
                    "end_line": int(tm["end_lineno"]),
                }
            else:
                rp_s, qn_s = cid.split("::", 1)
                locs_by_id[cid] = {"path": rp_s, "qualified_name": qn_s, "start_line": 1, "end_line": 1}

        # Precompute convention profiles for top-32 union candidates + top-20 EqRRF (zero-oracle pool!)
        profile_targets = set(union_tids[:32]) | set(base_sorted[:12]) | set(enr_sorted[:20])
        profs_for_model = {cid: _get_prof(cid) for cid in profile_targets}

        per_model_out[model] = {
            "d_cap": d_cap,
            "base_eqrrf_top30": base_sorted[:30],
            "base_eqrrf_top8_scores": [float(base_rrf_meta[c]["eqrrf_score"]) for c in base_sorted[:8]],
            "enr_eqrrf_top30": enr_sorted[:30],
            "enr_eqrrf_top8_scores": [float(enr_rrf_meta[c]["eqrrf_score"]) for c in enr_sorted[:8]],
            "union_tids": union_tids,
            "merged_rows": merged_rows,
            "locs_by_id": locs_by_id,
            "profiles_by_id": profs_for_model,
        }

    has_any_direct_test_caller_explicit = any(
        len(idx.tests_by_called_leaf_lower.get(s.rsplit(".", 1)[-1].lower()) or []) > 0
        for s in spec.sanitized_symbols
    )
    is_baseline_callable_starved = not has_any_direct_test_caller_explicit

    return {
        "task_id": tid,
        "has_explicit_paths": bool(clues.explicit_paths),
        "is_baseline_callable_starved": is_baseline_callable_starved,
        "raw_explicit_sym_count": len(clues.explicit_symbols),
        "clean_explicit_sym_count": len(spec.sanitized_symbols),
        "grounded_anchor_count": len(spec.repo_grounded_anchors),
        "grounded_anchors_summary": [f"{a['kind']}:{a['token']}" for a in spec.repo_grounded_anchors[:6]],
        "c4_bridges_summary": [f"{c['private_target']}->{c['public_entrypoint']}" for c in spec.c4_public_entrypoint_bridge[:4]],
        "grounded_prod_file_count": len(spec.grounded_prod_files),
        "has_any_grounded_clue": bool(
            spec.sanitized_symbols or spec.repo_grounded_anchors or spec.grounded_prod_files
        ),
        "has_grounded_prod_target": bool(spec.grounded_prod_files or spec.grounded_prod_defs),
        "grounded_tests_exercising_anchor": sorted(grounded_tests_exercising_anchor),
        "net_new_api_veto": spec.net_new_api_veto,
        "net_new_api_reason": spec.net_new_api_reason,
        "has_c2_literal_contract": spec.has_c2_literal_contract,
        "has_c4_public_bridge": spec.has_c4_public_bridge,
        "card_bytes": len(card_text.encode("utf-8")),
        "card_errors": card_errs,
        "card_preview": card_text[:360],
        "by_model": per_model_out,
    }


def run_v53_upstream_gate_b_suite(
    *,
    output_dir: Path = DEFAULT_ANALYSIS_OUT_DIR,
    workers: int = 12,
) -> dict[str, Any]:
    """Run complete `$0.00` offline `Train-197` Gate-B verification and emit CSV/JSON/Markdown artifacts."""
    output_dir.mkdir(parents=True, exist_ok=True)

    # Load frozen Train-197 metadata & labels (0 Dev-63 / Test-173 access!)
    pub_doc = read_json(TRAIN_TN3_PUBLIC_JSON)
    host_doc = read_json(TRAIN_TN3_HOST_JSON)
    folds_doc = read_json(TRAIN_FOLDS_JSON)
    folds_l2_b0: dict[str, float] = {k: float(v) for k, v in folds_doc["selected_l2_by_pack_and_fold"]["B0"].items()}
    host_samples: dict[str, dict[str, Any]] = host_doc["samples"]
    pub_samples: list[dict[str, Any]] = pub_doc["samples"]

    with (DEFAULT_PHASE0_DIR / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    sealed_w6_by_mt: dict[tuple[str, str], list[str]] = {}
    for ln in SEALED_W6_LISTS_JSONL.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if int(r["n_budget"]) == 8:
                sealed_w6_by_mt[(str(r["model"]), str(r["task_id"]))] = list(r["displayed_ids"])

    orig_d_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    with DEFAULT_PUBLIC_FEATURES.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                r = json.loads(ln)
                orig_d_by_mt[(str(r["model_profile"]), str(r["task_id"]))].append(r)
    for k in orig_d_by_mt:
        orig_d_by_mt[k].sort(key=lambda r: (int(r["raw_deep_rank"]), str(r["test_id"])))

    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    tdir_by_tid: dict[str, str] = {}
    for m in MODELS:
        m_s1 = DEFAULT_STAGE1_ROOT / m
        seals_by_m[m] = {
            r["task_id"]: r
            for r in (
                json.loads(ln)
                for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            )
        }
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            pf = read_json(m_s1 / sub / "plan.json")
            for tgt in pf.get("targets") or []:
                tdir_by_tid.setdefault(str(tgt["task_id"]), str(tgt["task_dir"]))

    all_tids = sorted(tdir_by_tid.keys())
    worker_jobs = []
    for tid in all_tids:
        m_cfg = {}
        od_m = {}
        for m in MODELS:
            srec = seals_by_m[m][tid]
            is_s = bool(srec.get("sealed"))
            m_cfg[m] = {"sealed": is_s, "p0_list": list(srec.get("canonical_p0") or []) if is_s else []}
            od_m[m] = orig_d_by_mt.get((m, tid), [])
        worker_jobs.append((tid, tdir_by_tid[tid], m_cfg, od_m))

    t0_w = time.perf_counter()
    worker_res_by_tid: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for idx_done, res in enumerate(pool.map(_upstream_task_worker, worker_jobs), 1):
            worker_res_by_tid[str(res["task_id"])] = res
            if idx_done % 40 == 0 or idx_done == len(worker_jobs):
                print(
                    f"[v53-upstream] extracted {idx_done}/{len(worker_jobs)} tasks in {time.perf_counter() - t0_w:.1f}s",
                    flush=True,
                )

    # =========================================================================
    # SECTION 1: Module 1 (`BaseProdImplicitSpec`) Audit & Nested 7-Repo LORO W6@8
    # =========================================================================
    host_by_mt = {(str(h["model"]), str(h["task_id"])): h for h in host_samples.values()}
    sample_by_mt = {
        (str(host_samples[str(s["sample_id"])]["model"]), str(host_samples[str(s["sample_id"])]["task_id"])): s
        for s in pub_samples
    }

    # 1A. Clue Grounding, Anchor Precision & Contract Card Hygiene (across all 196 policy/neg tasks)
    ds_policy_tids = [
        tid for tid in all_tids
        if ("deepseek-flash", tid) in host_by_mt
        and (host_by_mt[("deepseek-flash", tid)]["is_positive"] or host_by_mt[("deepseek-flash", tid)]["is_negative"])
    ]
    card_hygiene_errors: list[str] = []
    max_card_bytes = 0
    clue_stats: dict[str, dict[str, Any]] = {}
    for split_lbl, pred_fn in (
        ("Pos-WithIss-64", lambda h, inf: h["is_positive"] and int(inf["r1_inlined_issue_count"]) > 0),
        ("Pos-NoIss-92", lambda h, inf: h["is_positive"] and int(inf["r1_inlined_issue_count"]) == 0),
        ("Neg-40", lambda h, inf: h["is_negative"]),
    ):
        sub_tids = [
            tid for tid in ds_policy_tids
            if pred_fn(host_by_mt[("deepseek-flash", tid)], inf_by_mt[("deepseek-flash", tid)])
        ]
        n_sub = len(sub_tids)
        raw_zero_sym = sum(1 for t in sub_tids if worker_res_by_tid[t]["raw_explicit_sym_count"] == 0)
        clean_zero_sym = sum(1 for t in sub_tids if worker_res_by_tid[t]["clean_explicit_sym_count"] == 0)
        enr_zero_any = sum(1 for t in sub_tids if not worker_res_by_tid[t]["has_any_grounded_clue"])
        grounded_prs = [t for t in sub_tids if worker_res_by_tid[t]["has_grounded_prod_target"]]
        gold_exercised = 0
        for t in grounded_prs:
            gold_s = set(host_by_mt[("deepseek-flash", t)]["gold_real"])
            ex_s = set(worker_res_by_tid[t]["grounded_tests_exercising_anchor"])
            if gold_s & ex_s:
                gold_exercised += 1
        veto_cnt = sum(1 for t in sub_tids if worker_res_by_tid[t]["net_new_api_veto"])
        c2_cnt = sum(1 for t in sub_tids if worker_res_by_tid[t]["has_c2_literal_contract"])
        c4_cnt = sum(1 for t in sub_tids if worker_res_by_tid[t]["has_c4_public_bridge"])
        clue_stats[split_lbl] = {
            "tasks": n_sub,
            "baseline_raw_zero_sym": f"{raw_zero_sym}/{n_sub} ({100.0 * raw_zero_sym / max(1, n_sub):.1f}%)",
            "denoised_zero_sym_before_grounding": f"{clean_zero_sym}/{n_sub} ({100.0 * clean_zero_sym / max(1, n_sub):.1f}%)",
            "after_implicit_spec_zero_clue": f"{enr_zero_any}/{n_sub} ({100.0 * enr_zero_any / max(1, n_sub):.1f}%)",
            "prs_with_grounded_prod_target": f"{len(grounded_prs)}/{n_sub} ({100.0 * len(grounded_prs) / max(1, n_sub):.1f}%)",
            "grounded_prod_anchor_precision_on_gold": (
                f"{gold_exercised}/{len(grounded_prs)} ({100.0 * gold_exercised / max(1, len(grounded_prs)):.1f}%)"
                if split_lbl != "Neg-40"
                else "N/A (gold=empty)"
            ),
            "c2_full_literal_contracts": c2_cnt,
            "c4_public_entrypoint_bridges": c4_cnt,
            "c1_net_new_api_veto_count": veto_cnt,
        }

    for tid in ds_policy_tids:
        w = worker_res_by_tid[tid]
        if w["card_bytes"] > max_card_bytes:
            max_card_bytes = int(w["card_bytes"])
        for e in w["card_errors"]:
            card_hygiene_errors.append(f"{tid}:{e}")

    # 1B. Strict Single-Variable Nested 7-Repo LORO (`B0` + `W6@8` weights fitted strictly on 6 outer training repos!)
    b0_train_bundles: list[dict[str, Any]] = []
    for s in pub_samples:
        sid = str(s["sample_id"])
        h = host_samples[sid]
        m, tid = str(h["model"]), str(h["task_id"])
        if h.get("is_positive") or h.get("is_negative"):
            b0_train_bundles.append({
                "sid": sid,
                "model": m,
                "task_id": tid,
                "repo": str(h["repo"]),
                "gold_set": set(h["gold_real"]),
                "p0_set": set(h["p0_real"]),
                "pr_weight": float(s["pr_weight"]),
                "rows": orig_d_by_mt.get((m, tid), []),
            })

    outer_b0_scores: dict[str, tuple[dict[str, float], dict[str, float]]] = {}
    for held_repo in OUTER_REPOS_7:
        l2_val = float(folds_l2_b0[held_repo])
        tr6 = [r for r in b0_train_bundles if r["repo"] != held_repo]
        rk_outer = DualPoolRanker(pack="B0", l2=l2_val).fit(task_bundles=tr6)
        for s in pub_samples:
            sid = str(s["sample_id"])
            h = host_samples[sid]
            if str(h["repo"]) == held_repo:
                m_out = worker_res_by_tid[str(h["task_id"])]["by_model"][str(h["model"])]
                all_rows = [dict(m_out["merged_rows"][cid]) for cid in m_out["union_tids"]]
                outer_b0_scores[sid] = rk_outer.score_task_rows(all_rows)

    def _clone_anon_sample_with_b0(sample: dict[str, Any], b0_map: dict[str, Any]) -> dict[str, Any]:
        nc: dict[str, dict[str, Any]] = {}
        for mid, cd in sample["candidates"].items():
            pair = b0_map.get(mid) or (0.0, 0.0)
            d = dict(cd)
            d["b0_add_score"] = float(pair[0])
            d["b0_rev_score"] = float(pair[1])
            nc[mid] = d
        return {**sample, "candidates": nc}

    from public_static_evidence import ALL_CANDIDATE_FEATURE_NAMES, CandidateConventionProfile  # type: ignore

    def _merge_w6_with_implicit_tail(
        *,
        ba_real: list[str],
        br_real: list[str],
        p0_real_set: set[str],
        sample_cands_anon: dict[str, dict[str, Any]],
        r2a: dict[str, str],
        a2r: dict[str, str],
        anon_locs: dict[str, dict[str, Any]],
        b0_anon_map: dict[str, Any],
        m_out: dict[str, Any],
        conv_prob_by_cid: dict[str, float],
        is_starved_with_grounded_target: bool,
        cfg: tuple[int, float, int, int, float],
    ) -> tuple[list[str], list[str], list[str]]:
        k_head, b0_keep_thr, min_open, open_starved, c_boost = cfg
        rem = max(0, 8 - len(br_real))
        eff_open = max(min_open, open_starved) if is_starved_with_grounded_target else min_open
        eff_head = 0 if is_starved_with_grounded_target else k_head
        min_prot_floor = 0 if is_starved_with_grounded_target else min(1, rem)
        max_prot = max(min_prot_floor, rem - eff_open)
        max_b0_prot = max(min_prot_floor, rem - min_open)
        enr_top8_set = set(m_out["enr_eqrrf_top30"][:8])
        protected_head: list[str] = []
        weak_tail: list[str] = []
        for idx_a, cid in enumerate(ba_real):
            aid = r2a.get(cid)
            cd = (sample_cands_anon.get(aid) or {}) if aid else {}
            b0v = float((b0_anon_map.get(aid) or (0.0, 0.0))[0]) if aid else 0.0
            p0_sf = bool(cd.get("p0_same_file"))
            if (
                (p0_sf and b0v >= 0.0050)
                or (cid in enr_top8_set and len(protected_head) < max_b0_prot)
                or (b0v >= b0_keep_thr and len(protected_head) < max_b0_prot)
                or (idx_a < eff_head and len(protected_head) < max_prot)
            ):
                protected_head.append(cid)
            else:
                weak_tail.append(cid)

        free_for_imp = max(0, rem - len(protected_head))
        used = set(protected_head) | set(br_real) | p0_real_set
        imp_cands: list[tuple[float, int, str]] = []
        if free_for_imp > 0:
            # Only admit candidates newly promoted from outside baseline EqRRF@8 into enriched EqRRF@6 (>= 3 channels)
            for cid in m_out["enr_eqrrf_top30"][:6]:
                if cid in used:
                    continue
                cr = m_out["merged_rows"][cid]
                if int(cr.get("eqrrf_channels_hit", 0)) >= 3 and int(cr.get("base_eqrrf_full_rank", 999)) > 8:
                    comb = float(cr["eqrrf_score"]) * (1.0 + c_boost * float(conv_prob_by_cid.get(cid, 0.0)))
                    imp_cands.append((-comb, int(cr.get("eqrrf_full_rank", 999)), cid))
            imp_cands.sort()
        max_imp_cap = 8 if is_starved_with_grounded_target else max(4, min_open)
        imp_picks = [cid for _, _, cid in imp_cands[: min(max_imp_cap, free_for_imp)]]
        merged_add = list(protected_head) + imp_picks
        used_m = set(merged_add) | set(br_real)
        for cid in weak_tail:
            if len(merged_add) >= rem:
                break
            if cid not in used_m:
                merged_add.append(cid)
                used_m.add(cid)

        locs_all = dict(m_out["locs_by_id"])
        for mid_a, loc_d in anon_locs.items():
            locs_all.setdefault(a2r[mid_a], loc_d)
        return _trim_to_8kib_locations_budget(merged_add[:rem], br_real, locs_all)

    base_w6_disp_by_mt: dict[tuple[str, str], list[str]] = {}
    enr_w6_add_by_mt: dict[tuple[str, str], list[str]] = {}
    enr_w6_rev_by_mt: dict[tuple[str, str], list[str]] = {}
    enr_w6_disp_by_mt: dict[tuple[str, str], list[str]] = {}
    fold_bridge_cfg_by_held: dict[str, dict[str, Any]] = {}

    for fold_idx, held_repo in enumerate(OUTER_REPOS_7):
        inner_repos = [r for r in OUTER_REPOS_7 if r != held_repo]
        rng_fold = random.Random(STAT_SEED + fold_idx)
        shuffled_inner = inner_repos[:]
        rng_fold.shuffle(shuffled_inner)
        anon_fold_tag = {r: f"FOLD_{i}" for i, r in enumerate(shuffled_inner)}

        base_train_fold: list[dict[str, Any]] = []
        train_noiss_records: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
        held_samples: list[tuple[str, dict[str, Any]]] = []
        for s in pub_samples:
            sid = str(s["sample_id"])
            h = host_samples[sid]
            if str(h["repo"]) == held_repo:
                held_samples.append((sid, _clone_anon_sample_with_b0(s, h["oof_b0_scores_anon"])))
            elif h.get("is_positive") or h.get("is_negative"):
                sb = _clone_anon_sample_with_b0(s, h["inner_b0_scores_by_held_anon"][held_repo])
                r2a = h["real_to_anon"]
                fn_m = sorted(r2a[c] for c in (set(h["gold_real"]) - set(h["p0_real"])) if c in r2a)
                base_train_fold.append({
                    "repo_fold": anon_fold_tag[str(h["repo"])],
                    "task": sb,
                    "target": {"is_positive": bool(h["is_positive"]), "fn_candidate_ids": fn_m},
                })
                m_tr, tid_tr = str(h["model"]), str(h["task_id"])
                if (
                    h.get("is_positive")
                    and int(inf_by_mt[(m_tr, tid_tr)]["r1_inlined_issue_count"]) == 0
                    and not worker_res_by_tid[tid_tr]["has_explicit_paths"]
                ):
                    train_noiss_records.append((s, h, sb))

        # Frozen single-variable LORO W6 state fitted strictly on the 6 outer training repos
        w6_state = fit_w6_policy(base_train_fold)

        # Fit inner 5-repo OOF & full 6-repo SuiteConvention re-ranker strictly on `train_noiss_records` (`0` `held_repo` access!)
        inner_conv_oof: dict[tuple[str, str], dict[str, float]] = {}
        full_conv_by_m: dict[str, SuiteConventionModel] = {}
        for m_c in MODELS:
            m_recs = [(s_tr, h_tr) for s_tr, h_tr, _ in train_noiss_records if str(h_tr["model"]) == m_c]
            for val_ir in inner_repos:
                X_ic, y_ic, w_ic = [], [], []
                for _, h_tr in m_recs:
                    if str(h_tr["repo"]) == val_ir:
                        continue
                    tid_ic = str(h_tr["task_id"])
                    fn_ic = set(h_tr["gold_real"]) - set(h_tr["p0_real"])
                    p0_ic = set(h_tr["p0_real"])
                    mo_ic = worker_res_by_tid[tid_ic]["by_model"][m_c]
                    p14 = [c for c in mo_ic["enr_eqrrf_top30"][:14] if c not in p0_ic and c in mo_ic["profiles_by_id"]]
                    if not p14:
                        continue
                    pw_ic = 1.0 / len(p14)
                    for c in p14:
                        pd_c = mo_ic["profiles_by_id"][c]
                        cp_c = CandidateConventionProfile(test_id=c, axis_a=pd_c["axis_a"], axis_b=pd_c["axis_b"])
                        X_ic.append(cp_c.vector("axis_ab"))
                        y_ic.append(1 if c in fn_ic else 0)
                        w_ic.append(pw_ic)
                mdl_ic = SuiteConventionModel(ALL_CANDIDATE_FEATURE_NAMES, l2=25.0).fit(X_ic, y_ic, w_ic)
                for _, h_tr in m_recs:
                    if str(h_tr["repo"]) != val_ir:
                        continue
                    tid_ic = str(h_tr["task_id"])
                    mo_ic = worker_res_by_tid[tid_ic]["by_model"][m_c]
                    cmap_ic = {}
                    for c in mo_ic["enr_eqrrf_top30"][:14]:
                        if c in mo_ic["profiles_by_id"]:
                            pd_c = mo_ic["profiles_by_id"][c]
                            cp_c = CandidateConventionProfile(test_id=c, axis_a=pd_c["axis_a"], axis_b=pd_c["axis_b"])
                            cmap_ic[c] = mdl_ic.predict_proba(cp_c.vector("axis_ab"))
                    inner_conv_oof[(m_c, tid_ic)] = cmap_ic

            X_fc, y_fc, w_fc = [], [], []
            for _, h_tr in m_recs:
                tid_fc = str(h_tr["task_id"])
                fn_fc = set(h_tr["gold_real"]) - set(h_tr["p0_real"])
                p0_fc = set(h_tr["p0_real"])
                mo_fc = worker_res_by_tid[tid_fc]["by_model"][m_c]
                p14 = [c for c in mo_fc["enr_eqrrf_top30"][:14] if c not in p0_fc and c in mo_fc["profiles_by_id"]]
                if not p14:
                    continue
                pw_fc = 1.0 / len(p14)
                for c in p14:
                    pd_c = mo_fc["profiles_by_id"][c]
                    cp_c = CandidateConventionProfile(test_id=c, axis_a=pd_c["axis_a"], axis_b=pd_c["axis_b"])
                    X_fc.append(cp_c.vector("axis_ab"))
                    y_fc.append(1 if c in fn_fc else 0)
                    w_fc.append(pw_fc)
            full_conv_by_m[m_c] = SuiteConventionModel(ALL_CANDIDATE_FEATURE_NAMES, l2=25.0).fit(X_fc, y_fc, w_fc)

        # Fit implicit tail-slot allocation strictly on the 6 outer training repos (`0` `held_repo` access!)
        tr_precomp = []
        for s_tr, h_tr, sb_tr in train_noiss_records:
            a2r_tr = h_tr["anon_to_real"]
            ba_tr, br_tr = select_w6_topn_for_width(w6_state, sb_tr, n_budget=8)
            _, _, bdisp_tr = _trim_to_8kib_locations_budget(ba_tr, br_tr, h_tr["anon_locs"])
            breal_tr = set(a2r_tr[x] for x in bdisp_tr)
            fn_tr = set(h_tr["gold_real"]) - set(h_tr["p0_real"])
            tr_precomp.append((
                s_tr,
                h_tr,
                [a2r_tr[x] for x in ba_tr],
                [a2r_tr[x] for x in br_tr],
                fn_tr,
                len(fn_tr & breal_tr),
            ))

        best_cfg = (2, 0.0080, 2, 8, 0.35)
        best_tr_obj = -1e9
        for max_allowed_loss in (1, 2):
            for k_head in (2, 3):
                for b0_thr in (0.0080, 0.0120):
                    for min_open in (2, 3):
                        for open_starved in (7, 8):
                            for c_boost in (0.0, 0.35):
                                cand_cfg = (k_head, b0_thr, min_open, open_starved, c_boost)
                                ds_dfn = glm_dfn = ds_dpr = glm_dpr = 0
                                rp_delta: Counter[tuple[str, str]] = Counter()
                                for s_tr, h_tr, ba_r_tr, br_r_tr, fn_tr, bh_tr in tr_precomp:
                                    m_tr, tid_tr = str(h_tr["model"]), str(h_tr["task_id"])
                                    w_tr_info = worker_res_by_tid[tid_tr]
                                    is_st_tr = bool(w_tr_info["is_baseline_callable_starved"] and w_tr_info["has_grounded_prod_target"])
                                    _, _, edisp_tr = _merge_w6_with_implicit_tail(
                                        ba_real=ba_r_tr,
                                        br_real=br_r_tr,
                                        p0_real_set=set(h_tr["p0_real"]),
                                        sample_cands_anon=s_tr["candidates"],
                                        r2a=h_tr["real_to_anon"],
                                        a2r=h_tr["anon_to_real"],
                                        anon_locs=h_tr["anon_locs"],
                                        b0_anon_map=h_tr["inner_b0_scores_by_held_anon"][held_repo],
                                        m_out=w_tr_info["by_model"][m_tr],
                                        conv_prob_by_cid=inner_conv_oof.get((m_tr, tid_tr), {}),
                                        is_starved_with_grounded_target=is_st_tr,
                                        cfg=cand_cfg,
                                    )
                                    eh_tr = len(fn_tr & set(edisp_tr))
                                    dh = eh_tr - bh_tr
                                    dpr = int(bool(fn_tr and eh_tr > 0)) - int(bool(fn_tr and bh_tr > 0))
                                    rp_delta[(m_tr, str(h_tr["repo"]))] += dh
                                    if m_tr == "deepseek-flash":
                                        ds_dfn += dh
                                        ds_dpr += dpr
                                    else:
                                        glm_dfn += dh
                                        glm_dpr += dpr
                                worst_loss = max(0, -min(rp_delta.values())) if rp_delta else 0
                                if worst_loss > max_allowed_loss:
                                    continue
                                obj_tr = (
                                    2.0 * min(ds_dfn, glm_dfn)
                                    + float(ds_dfn + glm_dfn)
                                    + 1.5 * float(ds_dpr + glm_dpr)
                                    - 1.5 * float(worst_loss)
                                )
                                if obj_tr > best_tr_obj:
                                    best_tr_obj = obj_tr
                                    best_cfg = cand_cfg
            if best_tr_obj > -1e8:
                break

        fold_bridge_cfg_by_held[held_repo] = {
            "k_head": best_cfg[0],
            "b0_keep_thr": best_cfg[1],
            "min_open": best_cfg[2],
            "open_starved": best_cfg[3],
            "c_boost": best_cfg[4],
            "train_obj": round(best_tr_obj, 4),
        }

        for sid, base_stask in held_samples:
            h = host_samples[sid]
            m, tid = str(h["model"]), str(h["task_id"])
            s_orig = sample_by_mt[(m, tid)]
            a2r = h["anon_to_real"]
            ba, br = select_w6_topn_for_width(w6_state, base_stask, n_budget=8)
            _, _, b_disp_anon = _trim_to_8kib_locations_budget(ba, br, h["anon_locs"])
            b_disp_real = [a2r[x] for x in b_disp_anon]
            base_w6_disp_by_mt[(m, tid)] = b_disp_real

            has_iss = int(inf_by_mt[(m, tid)]["r1_inlined_issue_count"]) > 0
            w_h_info = worker_res_by_tid[tid]
            if has_iss or w_h_info["has_explicit_paths"]:
                # `has_inlined_issue == True` or explicit `.py` paths in `task.md`: exact preservation (`0` drift)
                enr_w6_disp_by_mt[(m, tid)] = list(b_disp_real)
            else:
                mo_held = w_h_info["by_model"][m]
                held_conv_map = {}
                for c_h in mo_held["enr_eqrrf_top30"][:14]:
                    if c_h in mo_held["profiles_by_id"]:
                        pd_h = mo_held["profiles_by_id"][c_h]
                        cp_h = CandidateConventionProfile(test_id=c_h, axis_a=pd_h["axis_a"], axis_b=pd_h["axis_b"])
                        held_conv_map[c_h] = full_conv_by_m[m].predict_proba(cp_h.vector("axis_ab"))
                is_st_h = bool(w_h_info["is_baseline_callable_starved"] and w_h_info["has_grounded_prod_target"])
                a_trim, r_trim, disp_trim = _merge_w6_with_implicit_tail(
                    ba_real=[a2r[x] for x in ba],
                    br_real=[a2r[x] for x in br],
                    p0_real_set=set(h["p0_real"]),
                    sample_cands_anon=s_orig["candidates"],
                    r2a=h["real_to_anon"],
                    a2r=a2r,
                    anon_locs=h["anon_locs"],
                    b0_anon_map=h["oof_b0_scores_anon"],
                    m_out=mo_held,
                    conv_prob_by_cid=held_conv_map,
                    is_starved_with_grounded_target=is_st_h,
                    cfg=best_cfg,
                )
                enr_w6_add_by_mt[(m, tid)] = a_trim
                enr_w6_rev_by_mt[(m, tid)] = r_trim
                enr_w6_disp_by_mt[(m, tid)] = disp_trim

    # Summarize Module 1 Retrieval Lift across splits, all 7 repos, and per-PR attribution
    retrieval_rows: list[dict[str, Any]] = []
    per_repo_rows: list[dict[str, Any]] = []
    per_pr_w6_changes: list[dict[str, Any]] = []

    for m in MODELS:
        for h in sorted(host_samples.values(), key=lambda x: x["task_id"]):
            if h["model"] != m or not h["is_positive"]:
                continue
            tid = str(h["task_id"])
            fn_s = set(h["gold_real"]) - set(h["p0_real"])
            bw6_s = set(base_w6_disp_by_mt.get((m, tid), []))
            ew6_s = set(enr_w6_disp_by_mt.get((m, tid), []))
            bh = len(fn_s & bw6_s)
            eh = len(fn_s & ew6_s)
            if eh != bh:
                wi = worker_res_by_tid[tid]
                per_pr_w6_changes.append({
                    "model": m,
                    "repo": str(h["repo"]),
                    "task_id": tid,
                    "base_fn_hits": bh,
                    "enr_fn_hits": eh,
                    "delta_fn_hits": eh - bh,
                    "added_fn_ids": sorted((fn_s & ew6_s) - bw6_s),
                    "lost_fn_ids": sorted((fn_s & bw6_s) - ew6_s),
                    "is_starved": bool(wi["is_baseline_callable_starved"]),
                    "grounded_anchors": wi["grounded_anchors_summary"],
                    "c4_bridges": wi["c4_bridges_summary"],
                    "has_c2_literal": bool(wi["has_c2_literal_contract"]),
                })

    for m in MODELS:
        for split_lbl, filt_fn in (
            ("Pos-NoIss-92", lambda h, inf: h["is_positive"] and int(inf["r1_inlined_issue_count"]) == 0),
            ("Pos-WithIss-64", lambda h, inf: h["is_positive"] and int(inf["r1_inlined_issue_count"]) > 0),
            ("Pos-All-156", lambda h, inf: h["is_positive"]),
            ("Pos-NoIss-NoScrapy", lambda h, inf: h["is_positive"] and int(inf["r1_inlined_issue_count"]) == 0 and h["repo"] != "scrapy/scrapy"),
        ):
            sub_h = [
                h for h in host_samples.values()
                if h["model"] == m and filt_fn(h, inf_by_mt[(m, h["task_id"])])
            ]
            fn_tot = 0
            pr_fn = 0
            b_eq8 = b_eq20 = b_eq30 = e_eq8 = e_eq20 = e_eq30 = 0
            b_w6 = e_w6 = b_w6_pr = e_w6_pr = 0
            b_tp_rev = e_tp_rev = 0
            for h in sub_h:
                tid = str(h["task_id"])
                gold_s = set(h["gold_real"])
                p0_s = set(h["p0_real"])
                fn_s = gold_s - p0_s
                tp_s = gold_s & p0_s
                fn_tot += len(fn_s)
                if fn_s:
                    pr_fn += 1
                m_out = worker_res_by_tid[tid]["by_model"][m]
                bt30 = m_out["base_eqrrf_top30"]
                et30 = m_out["enr_eqrrf_top30"]
                b_eq8 += len(fn_s & set(bt30[:8]))
                b_eq20 += len(fn_s & set(bt30[:20]))
                b_eq30 += len(fn_s & set(bt30[:30]))
                e_eq8 += len(fn_s & set(et30[:8]))
                e_eq20 += len(fn_s & set(et30[:20]))
                e_eq30 += len(fn_s & set(et30[:30]))

                bw6_s = set(base_w6_disp_by_mt.get((m, tid), []))
                ew6_s = set(enr_w6_disp_by_mt.get((m, tid), []))
                bh = len(fn_s & bw6_s)
                eh = len(fn_s & ew6_s)
                b_w6 += bh
                e_w6 += eh
                if fn_s and bh > 0:
                    b_w6_pr += 1
                if fn_s and eh > 0:
                    e_w6_pr += 1
                b_tp_rev += len(tp_s & bw6_s)
                e_tp_rev += len(tp_s & ew6_s)

            retrieval_rows.append({
                "model": m,
                "split": split_lbl,
                "tasks": len(sub_h),
                "total_fn": fn_tot,
                "prs_with_fn": pr_fn,
                "base_eqrrf_at8": b_eq8,
                "enr_eqrrf_at8": e_eq8,
                "delta_eqrrf_at8": e_eq8 - b_eq8,
                "base_eqrrf_at20": b_eq20,
                "enr_eqrrf_at20": e_eq20,
                "delta_eqrrf_at20": e_eq20 - b_eq20,
                "base_eqrrf_at30": b_eq30,
                "enr_eqrrf_at30": e_eq30,
                "delta_eqrrf_at30": e_eq30 - b_eq30,
                "base_fn_in_w6_at8": b_w6,
                "enr_fn_in_w6_at8": e_w6,
                "delta_fn_in_w6_at8": e_w6 - b_w6,
                "base_prs_with_fn_in_w6_at8": b_w6_pr,
                "enr_prs_with_fn_in_w6_at8": e_w6_pr,
                "delta_prs_with_fn_in_w6_at8": e_w6_pr - b_w6_pr,
                "base_tp_in_rev": b_tp_rev,
                "enr_tp_in_rev": e_tp_rev,
                "delta_tp_in_rev": e_tp_rev - b_tp_rev,
            })

        for rp in OUTER_REPOS_7:
            sub_rp = [h for h in host_samples.values() if h["model"] == m and h["is_positive"] and h["repo"] == rp]
            bw = sum(len((set(h["gold_real"]) - set(h["p0_real"])) & set(base_w6_disp_by_mt.get((m, h["task_id"]), []))) for h in sub_rp)
            ew = sum(len((set(h["gold_real"]) - set(h["p0_real"])) & set(enr_w6_disp_by_mt.get((m, h["task_id"]), []))) for h in sub_rp)
            bpr = sum(1 for h in sub_rp if (set(h["gold_real"]) - set(h["p0_real"])) & set(base_w6_disp_by_mt.get((m, h["task_id"]), [])))
            epr = sum(1 for h in sub_rp if (set(h["gold_real"]) - set(h["p0_real"])) & set(enr_w6_disp_by_mt.get((m, h["task_id"]), [])))
            per_repo_rows.append({
                "model": m,
                "repo": rp,
                "pos_tasks": len(sub_rp),
                "base_fn_in_w6_at8": bw,
                "enr_fn_in_w6_at8": ew,
                "delta_fn_in_w6_at8": ew - bw,
                "base_prs_hit": bpr,
                "enr_prs_hit": epr,
                "delta_prs_hit": epr - bpr,
            })

    # =========================================================================
    # SECTION 2A: Benchmark 2a — Within-PR Candidate Ranking (7-Repo LORO)
    # =========================================================================
    bench2a_rows: list[dict[str, Any]] = []
    from public_static_evidence import ALL_CANDIDATE_FEATURE_NAMES, AXIS_A_FEATURE_NAMES, AXIS_B_FEATURE_NAMES  # type: ignore

    for m in MODELS:
        # Build per-PR candidate lists over union_tids with gold indicator, EqRRF score, B0 score, Axis A/B vectors
        pr_cand_bundles: list[dict[str, Any]] = []
        for s in pub_samples:
            sid = str(s["sample_id"])
            h = host_samples[sid]
            if h["model"] != m or not h["is_positive"]:
                continue
            tid = str(h["task_id"])
            has_iss = int(inf_by_mt[(m, tid)]["r1_inlined_issue_count"]) > 0
            gold_s = set(h["gold_real"])
            m_out = worker_res_by_tid[tid]["by_model"][m]
            b0_add_map, _ = outer_b0_scores[sid]
            r2a_p = h["real_to_anon"]
            orig_b0_p = h["oof_b0_scores_anon"]
            c_list = []
            for cid in m_out["union_tids"][:32]:
                if cid not in m_out["profiles_by_id"]:
                    continue
                row_m = m_out["merged_rows"][cid]
                prof_d = m_out["profiles_by_id"][cid]
                vec_a = [float(prof_d["axis_a"][k]) for k in AXIS_A_FEATURE_NAMES]
                vec_b = [float(prof_d["axis_b"][k]) for k in AXIS_B_FEATURE_NAMES]
                eq_sc = float(row_m.get("eqrrf_score") or 0.0)
                aid_p = r2a_p.get(cid)
                b0_sc = float((orig_b0_p.get(aid_p) or (0.0, 0.0))[0]) if aid_p in orig_b0_p else float(b0_add_map.get(cid, 0.0))
                b0_clipped = max(1e-6, min(1.0 - 1e-6, b0_sc))
                b0_logit = math.log(b0_clipped / (1.0 - b0_clipped))
                c_list.append({
                    "cid": cid,
                    "y": 1 if cid in gold_s else 0,
                    "eqrrf": eq_sc,
                    "b0": b0_sc,
                    "vec_a": vec_a,
                    "vec_b": vec_b,
                    "vec_ab": [*vec_a, *vec_b],
                    "vec_ab_plus_ret": [*vec_a, *vec_b, eq_sc, b0_logit],
                })
            n_g = sum(x["y"] for x in c_list)
            if n_g >= 1 and n_g < len(c_list):
                pr_cand_bundles.append({
                    "task_id": tid,
                    "repo": str(h["repo"]),
                    "has_iss": has_iss,
                    "cands": c_list,
                })

        # 7-repo LORO OOF predictions for Axis A, Axis B, Axis A+B, and nested inner-OOF stacked Retriever blends
        for held_repo in OUTER_REPOS_7:
            inner_5_repos = [r for r in OUTER_REPOS_7 if r != held_repo]
            tr_prs = [p for p in pr_cand_bundles if p["repo"] != held_repo]
            va_prs = [p for p in pr_cand_bundles if p["repo"] == held_repo]
            for key_vec, fnames, out_key in (
                ("vec_a", AXIS_A_FEATURE_NAMES, "oof_a"),
                ("vec_b", AXIS_B_FEATURE_NAMES, "oof_b"),
                ("vec_ab", ALL_CANDIDATE_FEATURE_NAMES, "oof_ab"),
            ):
                X_tr, y_tr, w_tr = [], [], []
                for p in tr_prs:
                    pw = 1.0 / len(p["cands"])
                    for c in p["cands"]:
                        X_tr.append(c[key_vec])
                        y_tr.append(c["y"])
                        w_tr.append(pw)
                mdl = SuiteConventionModel(fnames, l2=25.0).fit(X_tr, y_tr, w_tr)
                for p in va_prs:
                    for c in p["cands"]:
                        c[out_key] = mdl.predict_proba(c[key_vec])

                # Compute strict inner 5-repo OOF predictions on `tr_prs` (eliminates in-sample stacking optimism!)
                if out_key in ("oof_b", "oof_ab"):
                    inner_key = f"_inner_{out_key}"
                    for ir_val in inner_5_repos:
                        X_in, y_in, w_in = [], [], []
                        for p in tr_prs:
                            if p["repo"] == ir_val:
                                continue
                            pw_in = 1.0 / len(p["cands"])
                            for c in p["cands"]:
                                X_in.append(c[key_vec])
                                y_in.append(c["y"])
                                w_in.append(pw_in)
                        mdl_in = SuiteConventionModel(fnames, l2=25.0).fit(X_in, y_in, w_in)
                        for p in tr_prs:
                            if p["repo"] == ir_val:
                                for c in p["cands"]:
                                    c[inner_key] = mdl_in.predict_proba(c[key_vec])

            for inner_k, outer_k, blend_k in (
                ("_inner_oof_b", "oof_b", "oof_b_ret"),
                ("_inner_oof_ab", "oof_ab", "oof_ab_ret"),
            ):
                for iss_flag in (False, True):
                    tr_sub = [p for p in tr_prs if p["has_iss"] == iss_flag]
                    va_sub = [p for p in va_prs if p["has_iss"] == iss_flag]
                    base_2a_obj = 0.0
                    for p in tr_sub:
                        ys_p = [c["y"] for c in p["cands"]]
                        scs_b0 = [c["b0"] for c in p["cands"]]
                        base_2a_obj += _auroc(ys_p, scs_b0)
                        ord_b0 = sorted(zip(scs_b0, ys_p), key=lambda x: -x[0])
                        rk1_b0 = next(idx_r for idx_r, (_, yv) in enumerate(ord_b0, 1) if yv == 1)
                        base_2a_obj += 0.25 * (1.0 / rk1_b0)
                    best_lams = (0.0, 0.0)
                    # Require >= 0.004 per-PR inner-OOF gain to depart from B0 baseline (1-SE shrinkage guard)
                    best_2a_obj = base_2a_obj + 0.004 * len(tr_sub)
                    for lam_eq in (0.0, 0.01, 0.03, 0.08):
                        for lam_c in (0.0, 0.002, 0.005, 0.012, 0.025):
                            if lam_eq == 0.0 and lam_c == 0.0:
                                continue
                            s_auc = 0.0
                            s_mrr = 0.0
                            for p in tr_sub:
                                ys_p = [c["y"] for c in p["cands"]]
                                scs_p = [c["b0"] + lam_eq * c["eqrrf"] + lam_c * float(c[inner_k]) for c in p["cands"]]
                                s_auc += _auroc(ys_p, scs_p)
                                ord_p = sorted(zip(scs_p, ys_p), key=lambda x: -x[0])
                                rk1 = next(idx_r for idx_r, (_, yv) in enumerate(ord_p, 1) if yv == 1)
                                s_mrr += 1.0 / rk1
                            obj_2a = s_auc + 0.25 * s_mrr
                            if obj_2a > best_2a_obj + 1e-9:
                                best_2a_obj = obj_2a
                                best_lams = (lam_eq, lam_c)
                    for p in va_sub:
                        for c in p["cands"]:
                            c[blend_k] = c["b0"] + best_lams[0] * c["eqrrf"] + best_lams[1] * float(c[outer_k])

        for subset_lbl, sub_filter in (
            ("Pos-NoIss", lambda p: not p["has_iss"]),
            ("Pos-All", lambda p: True),
        ):
            sub_prs = [p for p in pr_cand_bundles if sub_filter(p)]
            for scorer_name, sc_key in (
                ("EqRRF_baseline", "eqrrf"),
                ("B0_baseline", "b0"),
                ("SuiteConv_AxisA_only", "oof_a"),
                ("SuiteConv_AxisB_only", "oof_b"),
                ("SuiteConv_AxisAB_only", "oof_ab"),
                ("SuiteConv_AxisB_plus_Retriever", "oof_b_ret"),
                ("SuiteConv_AxisAB_plus_Retriever", "oof_ab_ret"),
            ):
                aucs, mrrs, p1s = [], [], []
                for p in sub_prs:
                    ys = [c["y"] for c in p["cands"]]
                    scs = [float(c[sc_key]) for c in p["cands"]]
                    aucs.append(_auroc(ys, scs))
                    ordered = sorted(p["cands"], key=lambda c: (-float(c[sc_key]), c["cid"]))
                    p1s.append(1.0 if ordered[0]["y"] == 1 else 0.0)
                    first_rk = next(idx_r for idx_r, c in enumerate(ordered, 1) if c["y"] == 1)
                    mrrs.append(1.0 / first_rk)
                n_e = max(1, len(sub_prs))
                bench2a_rows.append({
                    "model": m,
                    "subset": subset_lbl,
                    "evaluable_prs": len(sub_prs),
                    "scorer": scorer_name,
                    "mean_within_pr_auroc": round(sum(aucs) / n_e, 4),
                    "mean_mrr": round(sum(mrrs) / n_e, 4),
                    "p_at_1": round(sum(p1s) / n_e, 4),
                })

    # =========================================================================
    # SECTION 2B: Benchmark 2b — PR-Level `Pos-NoIss` vs `Neg-40` (STRICT 6-Repo LORO, NO `scrapy`!)
    # =========================================================================
    from public_static_evidence import CandidateConventionProfile  # type: ignore

    bench2b_rows: list[dict[str, Any]] = []
    bench2b_per_repo_rows: list[dict[str, Any]] = []
    confounder_audit_rows: list[dict[str, Any]] = []

    # Use DS task universe (identical `task.md` & base repo across models; also check Empty-P0 per model!)
    for m in MODELS:
        pr_records_6repo: list[dict[str, Any]] = []
        for h in sorted(host_samples.values(), key=lambda x: x["task_id"]):
            if h["model"] != m:
                continue
            rp = str(h["repo"])
            if rp not in SHARED_REPOS_6_NO_SCRAPY:
                continue
            tid = str(h["task_id"])
            inf_r = inf_by_mt[(m, tid)]
            is_pos_noiss = bool(h["is_positive"] and int(inf_r["r1_inlined_issue_count"]) == 0)
            is_neg = bool(h["is_negative"])
            if not (is_pos_noiss or is_neg):
                continue

            m_out = worker_res_by_tid[tid]["by_model"][m]
            # Exact SAME retriever (`enr_eqrrf_top30[:3]`) across BOTH `Pos-NoIss` and `Neg-40`!
            same_topk_ids = m_out["enr_eqrrf_top30"][:3]
            topk_profs = [
                CandidateConventionProfile(
                    test_id=cid,
                    axis_a=m_out["profiles_by_id"][cid]["axis_a"],
                    axis_b=m_out["profiles_by_id"][cid]["axis_b"],
                )
                for cid in same_topk_ids
            ]
            names_a, vec_pr_a = aggregate_topk_pr_convention_features(topk_profs, mode="axis_a", top_k=3)
            names_b, vec_pr_b = aggregate_topk_pr_convention_features(topk_profs, mode="axis_b", top_k=3)
            names_ab, vec_pr_ab = aggregate_topk_pr_convention_features(topk_profs, mode="axis_ab", top_k=3)

            eq_scores = list(m_out["enr_eqrrf_top8_scores"][:3])
            while len(eq_scores) < 3:
                eq_scores.append(0.0)
            vec_eq_only = [eq_scores[0], sum(eq_scores) / 3.0, max(eq_scores) - min(eq_scores)]

            pr_records_6repo.append({
                "task_id": tid,
                "repo": rp,
                "y": 1 if is_pos_noiss else 0,
                "p0_empty": len(h["p0_real"]) == 0,
                "prose_words": float(inf_r["r1_prose_words"]),
                "unexpanded_refs": float(inf_r["r1_unexpanded_ref_count"]),
                "names_ab": names_ab,
                "vec_eq": vec_eq_only,
                "vec_a": vec_pr_a,
                "vec_b": vec_pr_b,
                "vec_ab": vec_pr_ab,
            })

        # Strict 6-repo LORO (5 training repos -> 1 held-out repo; inverse-(repo,class) balanced weights!)
        for held_repo in SHARED_REPOS_6_NO_SCRAPY:
            tr5 = [r for r in pr_records_6repo if r["repo"] != held_repo]
            va1 = [r for r in pr_records_6repo if r["repo"] == held_repo]
            rc_counts = Counter((r["repo"], r["y"]) for r in tr5)
            sw_tr5 = [1.0 / max(1, rc_counts[(r["repo"], r["y"])]) for r in tr5]
            y_tr5 = [r["y"] for r in tr5]

            for vkey, fnames, out_k in (
                ("vec_eq", ("eq_top1", "eq_mean3", "eq_spread3"), "oof_eq"),
                ("vec_a", names_a, "oof_a"),
                ("vec_b", names_b, "oof_b"),
                ("vec_ab", names_ab, "oof_ab"),
            ):
                mdl = SuiteConventionModel(fnames, l2=45.0).fit([r[vkey] for r in tr5], y_tr5, sw_tr5)
                for r in va1:
                    r[out_k] = mdl.predict_proba(r[vkey])

        for cohort_lbl, c_filt in (
            ("All_PosNoIss61_vs_Neg40", lambda r: True),
            ("EmptyP0_PosNoIss_vs_EmptyP0_Neg", lambda r: r["p0_empty"]),
        ):
            sub_recs = [r for r in pr_records_6repo if c_filt(r)]
            eq_repo_aucs: dict[str, float] = {}
            for rp in SHARED_REPOS_6_NO_SCRAPY:
                rp_recs = [r for r in sub_recs if r["repo"] == rp]
                if any(r["y"] == 1 for r in rp_recs) and any(r["y"] == 0 for r in rp_recs):
                    eq_repo_aucs[rp] = _auroc([r["y"] for r in rp_recs], [r["oof_eq"] for r in rp_recs])

            for arm_lbl, ok in (
                ("EqRRF_Top3_Baseline", "oof_eq"),
                ("Axis_A_DirectBreakage_Only", "oof_a"),
                ("Axis_B_SuiteConvention_Only", "oof_b"),
                ("Axis_AB_SuiteConventionDiscriminator", "oof_ab"),
            ):
                within_aucs: list[float] = []
                repos_beating_eq = 0
                evaluable_repos = 0
                for rp in SHARED_REPOS_6_NO_SCRAPY:
                    rp_recs = [r for r in sub_recs if r["repo"] == rp]
                    if any(r["y"] == 1 for r in rp_recs) and any(r["y"] == 0 for r in rp_recs):
                        evaluable_repos += 1
                        rauc = _auroc([r["y"] for r in rp_recs], [r[ok] for r in rp_recs])
                        within_aucs.append(rauc)
                        if rauc > eq_repo_aucs[rp] + 1e-9:
                            repos_beating_eq += 1
                        if cohort_lbl == "All_PosNoIss61_vs_Neg40":
                            bench2b_per_repo_rows.append({
                                "model": m,
                                "repo": rp,
                                "pos_noiss_n": sum(1 for r in rp_recs if r["y"] == 1),
                                "neg_n": sum(1 for r in rp_recs if r["y"] == 0),
                                "arm": arm_lbl,
                                "within_repo_auroc": round(rauc, 4),
                                "delta_vs_eqrrf": round(rauc - eq_repo_aucs[rp], 4),
                            })
                ys_all = [r["y"] for r in sub_recs]
                sc_all = [float(r[ok]) for r in sub_recs]
                bench2b_rows.append({
                    "model": m,
                    "cohort": cohort_lbl,
                    "pos_n": sum(1 for y in ys_all if y == 1),
                    "neg_n": sum(1 for y in ys_all if y == 0),
                    "arm": arm_lbl,
                    "macro_within_6repo_auroc": round(sum(within_aucs) / max(1, len(within_aucs)), 4),
                    "repos_beating_eqrrf": f"{repos_beating_eq}/{evaluable_repos}",
                    "pooled_6repo_loro_auroc": round(_auroc(ys_all, sc_all), 4),
                    "pooled_6repo_loro_pr_auc": round(_pr_auc(ys_all, sc_all), 4),
                })

        # Confounder Correlation Audit on `deepseek-flash` 6-repo `Pos-NoIss + Neg-40` (101 PRs)
        if m == "deepseek-flash":
            words_v = [r["prose_words"] for r in pr_records_6repo]
            urefs_v = [r["unexpanded_refs"] for r in pr_records_6repo]
            fnames_all = pr_records_6repo[0]["names_ab"]
            for j, fnm in enumerate(fnames_all):
                fv = [r["vec_ab"][j] for r in pr_records_6repo]
                confounder_audit_rows.append({
                    "feature_or_score": fnm,
                    "pearson_vs_prose_words": round(_pearson_r(fv, words_v), 4),
                    "spearman_vs_prose_words": round(_spearman_rho(fv, words_v), 4),
                    "pearson_vs_unexpanded_ref": round(_pearson_r(fv, urefs_v), 4),
                    "spearman_vs_unexpanded_ref": round(_spearman_rho(fv, urefs_v), 4),
                })
            for sk_lbl, sk_k in (
                ("oof_Axis_A_DirectBreakage", "oof_a"),
                ("oof_Axis_B_SuiteConvention", "oof_b"),
                ("oof_Axis_AB_Composite", "oof_ab"),
            ):
                sv = [float(r[sk_k]) for r in pr_records_6repo]
                confounder_audit_rows.append({
                    "feature_or_score": sk_lbl,
                    "pearson_vs_prose_words": round(_pearson_r(sv, words_v), 4),
                    "spearman_vs_prose_words": round(_spearman_rho(sv, words_v), 4),
                    "pearson_vs_unexpanded_ref": round(_pearson_r(sv, urefs_v), 4),
                    "spearman_vs_unexpanded_ref": round(_spearman_rho(sv, urefs_v), 4),
                })

    # =========================================================================
    # SECTION 2C: Benchmark 2c — Replay on Sealed `Train-197` Stage-2 (`W6_8_S_E4_ND` + `B0_8_S`)
    # =========================================================================
    bench2c_rows, bench2c_case_traces = _run_benchmark_2c_sealed_replay(worker_res_by_tid)

    # Write CSV & JSON artifacts
    _write_csv(output_dir / "module1-retrieval-loro.csv", retrieval_rows)
    _write_csv(output_dir / "module1-per-repo-w6.csv", per_repo_rows)
    _write_csv(output_dir / "module1-per-pr-w6-changes.csv", per_pr_w6_changes)
    _write_csv(output_dir / "module2a-within-pr-ranking.csv", bench2a_rows)
    _write_csv(output_dir / "module2b-6repo-loro-summary.csv", bench2b_rows)
    _write_csv(output_dir / "module2b-per-repo-auroc.csv", bench2b_per_repo_rows)
    _write_csv(output_dir / "module2b-confounder-correlation-audit.csv", confounder_audit_rows)
    _write_csv(output_dir / "module2c-sealed-stage2-replay.csv", bench2c_rows)

    summary = {
        "schema": "v53-upstream-gate-b2-clean-loro-v1",
        "evaluated_at": now_utc(),
        "data_hygiene": {
            "split_used": "Train-197 ONLY (156 positive policy PRs + 40 Neg-40 PRs; 393 sealed dual-model records)",
            "dev63_accessed": False,
            "test173_accessed": False,
            "live_llm_calls": 0,
            "api_cost_usd": 0.0,
        },
        "module1_routing_gate_specification": {
            "activation_condition": "not has_inlined_issue and not has_explicit_paths",
            "rationale": "Preserves frozen W6@8 shortlist identically when task.md already carries an inlined Issue or explicit .py file paths, and locks P0 review features (`in_p0`) to baseline so `TP_in_rev` exposure never increases.",
        },
        "module1_clue_and_anchor_audit": clue_stats,
        "module1_contract_card_hygiene": {
            "tasks_audited": len(ds_policy_tids),
            "max_card_bytes": max_card_bytes,
            "byte_cap": DEFAULT_CONTRACT_CARD_MAX_BYTES,
            "hygiene_error_count": len(card_hygiene_errors),
            "hygiene_errors": card_hygiene_errors[:10],
        },
        "module1_fold_bridge_configs": fold_bridge_cfg_by_held,
        "module1_retrieval_loro": retrieval_rows,
        "module1_per_repo_w6": per_repo_rows,
        "module1_per_pr_w6_changes": per_pr_w6_changes,
        "module2a_within_pr_ranking": bench2a_rows,
        "module2b_6repo_loro": bench2b_rows,
        "module2b_per_repo_auroc": bench2b_per_repo_rows,
        "module2b_confounder_audit": confounder_audit_rows,
        "module2c_sealed_stage2_replay": bench2c_rows,
        "module2c_named_case_traces": bench2c_case_traces,
    }
    write_json(output_dir / "v53-upstream-gate-b-summary.json", summary)
    return summary


def _run_benchmark_2c_sealed_replay(
    worker_res_by_tid: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Replay `SuiteConventionDiscriminator` (`Axis A + B`) on sealed `Train-197` `P0 == 0` Stage-2 proposals."""
    from public_static_evidence import ALL_CANDIDATE_FEATURE_NAMES, CandidateConventionProfile  # type: ignore

    raw_labels = read_json(DEFAULT_TRAIN_LABELS)
    labels_map = raw_labels.get("labels", raw_labels)
    with (DEFAULT_PHASE0_DIR / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    t10b_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in MODELS:
        with (DEFAULT_SEALED_DIR / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    t10b_by_mt[(m, o["task_id"])] = o

    runs_by_v_mt: dict[str, dict[tuple[str, str], dict[str, Any]]] = {"B0_8_S": {}, "W6_8_S_E4_ND": {}}
    for m in MODELS:
        for ln in (FROZEN_T13C_ROOT / "runs" / m / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                runs_by_v_mt["B0_8_S"][(m, o["task_id"])] = o
        w6_rf = DEFAULT_W6_STAGE2_ROOT / "runs/W6_8_S_E4_ND" / m / "v52-runs.jsonl"
        for ln in w6_rf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                runs_by_v_mt["W6_8_S_E4_ND"][(m, o["task_id"])] = o

    d_feats_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_tid: dict[str, str] = {}
    w6_pub_f = DEFAULT_W6_STAGE2_ROOT / "shared/w6-public-features.jsonl"
    for ln in w6_pub_f.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            o = json.loads(ln)
            d_feats_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
            if o.get("tree_sha256"):
                tree_tid[str(o["task_id"])] = str(o["tree_sha256"])

    tdirs_map: dict[str, Path] = {}
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        for tgt in read_json(DEFAULT_STAGE1_ROOT / "deepseek-flash" / sub / "plan.json").get("targets") or []:
            tdirs_map[str(tgt["task_id"])] = Path(tgt["task_dir"])

    man_by_v_mt: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
    for ln in DEFAULT_PROMPT_MANIFEST.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            o = json.loads(ln)
            if o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                man_by_v_mt["B0_8_S"][(str(o["model"]), str(o["task_id"]))] = o
    for ln in (DEFAULT_W6_STAGE2_ROOT / "materials/W6_8_S_E4_ND/prompt-manifest.jsonl").read_text(encoding="utf-8").splitlines():
        if ln.strip():
            o = json.loads(ln)
            man_by_v_mt["W6_8_S_E4_ND"][(str(o["model"]), str(o["task_id"]))] = o

    # Fit OOF candidate-level `Axis A + B` probability strictly across 7-repo LORO on Train-197 union candidates
    oof_cand_prob: dict[tuple[str, str, str], float] = {}
    for m in MODELS:
        for held_repo in OUTER_REPOS_7:
            X_tr, y_tr, w_tr = [], [], []
            for (mm, tid), dg in diag_by_mt.items():
                if mm != m or dg["is_zero_target_pos"] == "True":
                    continue
                rp = f"{tid.split('__')[0]}/{tid.split('__')[1]}"
                if rp == held_repo:
                    continue
                is_neg = dg["dataset"] == "train_neg40"
                gold_s = set() if is_neg else set(labels_map[tid]["gold_testcases"] if isinstance(labels_map[tid], dict) else labels_map[tid])
                m_out = worker_res_by_tid[tid]["by_model"].get(m)
                if not m_out:
                    continue
                utids = m_out["union_tids"][:16]
                pw = 1.0 / max(1, len(utids))
                for cid in utids:
                    pd = m_out["profiles_by_id"][cid]
                    cp = CandidateConventionProfile(test_id=cid, axis_a=pd["axis_a"], axis_b=pd["axis_b"])
                    X_tr.append(cp.vector("axis_ab"))
                    y_tr.append(1 if cid in gold_s else 0)
                    w_tr.append(pw)
            mdl = SuiteConventionModel(ALL_CANDIDATE_FEATURE_NAMES, l2=25.0).fit(X_tr, y_tr, w_tr)
            for (mm, tid), dg in diag_by_mt.items():
                if mm != m or dg["is_zero_target_pos"] == "True":
                    continue
                rp = f"{tid.split('__')[0]}/{tid.split('__')[1]}"
                if rp != held_repo:
                    continue
                m_out = worker_res_by_tid[tid]["by_model"].get(m)
                if not m_out:
                    continue
                tdir_k = tdirs_map[tid]
                idx_k = None
                ctx_k = None
                for cid, pd in m_out["profiles_by_id"].items():
                    cp = CandidateConventionProfile(test_id=cid, axis_a=pd["axis_a"], axis_b=pd["axis_b"])
                    oof_cand_prob[(m, tid, cid)] = mdl.predict_proba(cp.vector("axis_ab"))
                # Ensure any proposed Stage-2 addition outside precomputed profiles is also scored
                for base_v in ("B0_8_S", "W6_8_S_E4_ND"):
                    r_o = runs_by_v_mt[base_v].get((m, tid))
                    if not r_o:
                        continue
                    for x in r_o["arms"][V52_SINGLE_ARM].get("structured_add") or []:
                        xcid = str(x["test_id"])
                        if (m, tid, xcid) not in oof_cand_prob:
                            if idx_k is None:
                                idx_k = build_or_load_source_index(
                                    tdir_k / "workspace", cache_dir=DEFAULT_SOURCE_INDEX_CACHE, use_disk_cache=True
                                )
                                tmd_k = (tdir_k / "experiment-inputs/task.md").read_text(encoding="utf-8")
                                ctx_k = extract_task_convention_context(tmd_k, idx_k)
                            cp = score_candidate_convention_profile(xcid, idx_k, ctx_k)
                            oof_cand_prob[(m, tid, xcid)] = mdl.predict_proba(cp.vector("axis_ab"))

    # Replay T12cV2 baseline vs T12cV2 + SuiteConvention Structural Empty-P0 Guard
    # Structural Empty-P0 Guard (100% pure AST / file-topology, zero fitted threshold magic numbers):
    # When `P0 == []`, veto a proposed addition iff:
    #  (a) Base-AST `net_new_api_veto` is True AND candidate is NOT a multi-case host (`b1 < 0.5`), OR
    #  (b) Candidate is NOT a multi-case host (`b1 < 0.5`), is scenario-orthogonal to Title (`b4 == 0.0`),
    #      AND either has zero primary target call (`a1 == 0.0`) or lives in a ticket-micro-test file (`b3 <= 0.50`).
    out_rows: list[dict[str, Any]] = []
    named_cases = {
        "pandas-dev__pandas__pr71909",
        "pandas-dev__pandas__pr71788",
        "django__django__pr12431",
        "psf__requests__pr431",
        "ansible__ansible__pr86025",
    }
    case_traces: list[dict[str, Any]] = []

    for base_v in ("W6_8_S_E4_ND", "B0_8_S"):
        p1_v2: dict[tuple[str, str], set[str]] = {}
        p1_v2_sc: dict[tuple[str, str], set[str]] = {}

        for (m_k, tid_k), r_orig in runs_by_v_mt[base_v].items():
            p0_l = list(r_orig["canonical_p0"])
            a_rec = r_orig["arms"][V52_SINGLE_ARM]
            s_adds = list(a_rec.get("structured_add") or [])
            s_rems = list(a_rec.get("structured_remove") or [])
            delta_doc: dict[str, Any] | None = None
            if a_rec.get("failure_reason"):
                if "json_parse_error" in str(a_rec.get("failure_reason")):
                    for cand_f in (
                        DEFAULT_W6_STAGE2_ROOT / "runs-delta" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        DEFAULT_W6_STAGE2_ROOT / "runs" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        DEFAULT_W6_STAGE2_ROOT / "runs/W6_8_S" / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        FROZEN_T13C_ROOT / "runs" / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                    ):
                        if cand_f.is_file():
                            doc, err = parse_v52_structured_delta(cand_f.read_text(encoding="utf-8", errors="replace"))
                            if doc and not err:
                                delta_doc = doc
                                break
            else:
                delta_doc = {
                    "add": [str(x["test_id"]) for x in s_adds],
                    "remove": [str(x["test_id"]) for x in s_rems],
                    "structured_add": s_adds,
                    "structured_remove": s_rems,
                }

            man_rec = man_by_v_mt[base_v].get((m_k, tid_k)) or {}
            tdir_k = tdirs_map[tid_k]
            tmd_k = (tdir_k / "experiment-inputs/task.md").read_text(encoding="utf-8") if delta_doc else ""
            need_sidx = bool(delta_doc and (delta_doc.get("add") or delta_doc.get("remove")))
            s_idx_k = (
                load_cached_source_index_payload(
                    tree_sha256=tree_tid.get(tid_k, ""),
                    workspace_dir=tdir_k / "workspace",
                    cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                )
                if need_sidx
                else None
            )
            merged_v2 = apply_v52_structured_delta(
                repo_root=tdir_k / "workspace",
                canonical_p0=p0_l,
                delta=delta_doc,
                task_markdown=tmd_k,
                d_features_by_id=d_feats_mt[(m_k, tid_k)],
                displayed_candidate_ids=list(man_rec.get("displayed_candidate_ids") or []),
                rendered_repo_facts=list(man_rec.get("rendered_repo_facts") or []),
                source_index_payload=s_idx_k,
                source_index_cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
            )
            s_p1 = set(merged_v2["p1"])
            p1_v2[(m_k, tid_k)] = s_p1

            # Apply `SuiteConventionDiscriminator` Empty-P0 guard on `s_p1 \ set(p0_l)`
            if len(p0_l) == 0 and s_p1:
                w_info = worker_res_by_tid[tid_k]
                m_out = w_info["by_model"].get(m_k) or {}
                profs_map = m_out.get("profiles_by_id") or {}
                kept_adds: set[str] = set()
                for acid in sorted(s_p1):
                    pd = profs_map.get(acid)
                    if pd is None:
                        idx_tmp = build_or_load_source_index(
                            tdir_k / "workspace", cache_dir=DEFAULT_SOURCE_INDEX_CACHE, use_disk_cache=True
                        )
                        ctx_tmp = extract_task_convention_context(tmd_k, idx_tmp)
                        pd = score_candidate_convention_profile(acid, idx_tmp, ctx_tmp).to_dict()
                    a1 = float(pd["axis_a"]["a1_title_or_primary_target_call"])
                    b1 = float(pd["axis_b"]["b1_multi_case_or_subtest_host"])
                    b3 = float(pd["axis_b"]["b3_non_ticket_append_suite_convention"])
                    b4 = float(pd["axis_b"]["b4_title_scope_non_orthogonal"])
                    veto_cand = (
                        (w_info["net_new_api_veto"] and b1 < 0.5)
                        or (a1 == 0.0 and b1 < 0.5 and b4 == 0.0)
                        or (b1 < 0.5 and b3 <= 0.50 and b4 == 0.0)
                    )
                    if not veto_cand:
                        kept_adds.add(acid)
                p1_v2_sc[(m_k, tid_k)] = kept_adds
            else:
                p1_v2_sc[(m_k, tid_k)] = set(s_p1)

            if tid_k in named_cases and base_v == "W6_8_S_E4_ND":
                case_traces.append({
                    "model": m_k,
                    "task_id": tid_k,
                    "p0_count": len(p0_l),
                    "t12cv2_p1": sorted(s_p1),
                    "suite_conv_p1": sorted(p1_v2_sc[(m_k, tid_k)]),
                    "cand_oof_probs": {c: round(oof_cand_prob.get((m_k, tid_k, c), -1.0), 4) for c in sorted(s_p1)},
                })

        for m in MODELS:
            ds_pos_tids = {
                tid_d
                for (md, tid_d), dgd in diag_by_mt.items()
                if md == "deepseek-flash" and dgd["dataset"] == "train_pos157" and dgd["is_zero_target_pos"] != "True"
            }
            for tag, pmap in ((f"{base_v}_T12cV2", p1_v2), (f"{base_v}_T12cV2_SuiteConv", p1_v2_sc)):
                f1_sum = 0.0
                tp_t = fp_t = fn_t = 0
                neg_clean = 0
                seen_pos: set[str] = set()
                for (mm, tid), dg in sorted(diag_by_mt.items()):
                    if mm != m or dg["is_zero_target_pos"] == "True":
                        continue
                    p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
                    pred_s = pmap.get((m, tid), p0_s)
                    if dg["dataset"] == "train_neg40":
                        if len(pred_s) == 0:
                            neg_clean += 1
                        continue
                    seen_pos.add(tid)
                    lv = labels_map[tid]
                    g_s = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
                    _, _, f1_i, _, tp, fp, fn = _set_prf(pred_s, g_s)
                    f1_sum += f1_i
                    tp_t += tp
                    fp_t += fp
                    fn_t += fn
                if m == "glm-5-3-flash":
                    for mtid in ds_pos_tids - seen_pos:
                        lv_m = labels_map[mtid]
                        fn_t += len(lv_m["gold_testcases"] if isinstance(lv_m, dict) else lv_m)
                mic = (200.0 * tp_t / (2 * tp_t + fp_t + fn_t)) if (2 * tp_t + fp_t + fn_t) else 0.0
                out_rows.append({
                    "model": m,
                    "system": tag,
                    "macro_f1_pct": round(100.0 * f1_sum / 156.0, 4),
                    "micro_f1_pct": round(mic, 4),
                    "TP": tp_t,
                    "FP": fp_t,
                    "FN": fn_t,
                    "neg40_clean": f"{neg_clean}/40",
                })

    return out_rows, case_traces


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run v5.3 Upstream Gate-B Offline LORO Verification on Train-197.")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_ANALYSIS_OUT_DIR)
    ap.add_argument("--workers", type=int, default=12)
    args = ap.parse_args(argv)
    summary = run_v53_upstream_gate_b_suite(output_dir=args.output_dir, workers=args.workers)
    print(json.dumps({
        "card_hygiene": summary["module1_contract_card_hygiene"],
        "clue_audit": summary["module1_clue_and_anchor_audit"],
        "retrieval_pos_noiss": [r for r in summary["module1_retrieval_loro"] if "NoIss" in r["split"] or "WithIss" in r["split"]],
        "bench2b": summary["module2b_6repo_loro"],
        "bench2c": summary["module2c_sealed_stage2_replay"],
    }, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
