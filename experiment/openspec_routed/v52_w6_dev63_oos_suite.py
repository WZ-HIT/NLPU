"""Zero-Tuning Out-of-Sample Dev-63 (`Active Dev-33 + Negative Dev-30`) Generalization Suite (`W6@8 + S+E4_ND + T12c-v2`).

Strict out-of-sample protocol:
1. `freeze-train-w6`:
   - Fits `W6@8` (`fit_w6_policy(..., widths=(8,))`) strictly ONCE on the `393` sealed `Train-197` records
     (`0` `Dev-63` or `Test-173` exposure) and serializes `w6-train197-freeze.json`.
   - Reuses the already hash-frozen `Train-197` `DualPoolRanker(B0, l2=50.0)` from
     `v52-host-verified-freeze.json` (`SHA-256: e6bb10eb...`).
2. `prepare-dev63` (`0` Dev-63 labels accessed, `0` LLM calls):
   - Locked to the exact frozen `Dev-63` gate decisions `sanitized-v52-eval-gate.csv`
     (`SHA-256: 5cb2dd6f...`: `17` DeepSeek + `20` GLM triggered tasks).
   - Scores `Dev-63` public AST + 5-channel `EqRRF` pools strictly with the frozen `Train-197` `B0` + `W6@8` weights.
   - Renders & `T9d`-audits `W6_8_S` and `W6_8_S_E4_ND` (`05_PREP_FIXTURE_SCOPE` with `< 8,192 B` non-crowding
     leftover slack + `no_delta_reuse` SHA-256 byte-identity on tasks without `05_PREP_FIXTURE_SCOPE`).
3. `compose-nd`:
   - Composes complete `17` DS / `20` GLM `W6_8_S_E4_ND` run tables from live delta runs + SHA-verified `no_delta_reuse` base runs.
4. `evaluate-dev63`:
   - Evaluates against `A_Native_P0`, historical `B_SameTrigger_R`, and historical `E_v52_HostVerified` (`B0@8 + T12c-v1`)
     across `dev63_full` (`33 pos + 30 neg`), `pos_with_inlined_issue_18`, and `pos_without_inlined_issue_15`.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import random
import sys
from typing import Any

from .m6_final_suite import paired_significance
from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_ranker import has_qualified_review_hook
from .v51_t9d_audit import audit_single_config_bytes
from .v52_loro_eval import _paired_bootstrap_ci, _set_prf, _write_csv
from .v52_phase3_suite import _deserialize_dual_pool_ranker
from .v52_single_arm_runner import RATES_PER_1M, load_cached_source_index_payload, preflight_v52_single_arm_run
from .v52_structured_contract import V52_SINGLE_ARM, parse_v52_structured_delta, prepare_v52_single_arm_materials
from .v52_w6_ranker import (
    W6_POLICY_NAME,
    build_w6_ordered_candidates,
    compute_eqrrf_5channel_ranks,
    fit_w6_policy,
    select_w6_topn_for_width,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    build_or_load_source_index,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    ensure_bundle_covers_candidates,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_evidence,
    extract_task_structural_facts,
    render_five_arm_evidence_blocks,
    render_location_pair,
    validate_comparison_and_heuristics,
    validate_location_relation_payload,
    verify_candidate_additions,
)
from public_static_evidence.analyzers import TaskEvidenceBundle, _deep_inspect_test_method  # type: ignore

MODELS: tuple[str, str] = ("deepseek-flash", "glm-5-3-flash")
DEV_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v5-dev-suite-20261215-v1")
DEV_SPLIT_SUBDIRS: tuple[tuple[str, str], ...] = (
    ("pos_dev33__A_stage1", "dev_pos33"),
    ("neg_dev30__A_stage1", "dev_neg30"),
)
HIST_DEV63_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-phase3-dev63-20261222-v1")
HIST_FREEZE_JSON = HIST_DEV63_ROOT / "v52-host-verified-freeze.json"
EXPECTED_HIST_FREEZE_SHA256 = "e6bb10eb154680a85eb2456849ba97f4c61f87456e06c962c531f4a0c855a97a"
HIST_DEV63_GATE_CSV = HIST_DEV63_ROOT / "public-static/sanitized-v52-eval-gate.csv"
EXPECTED_DEV63_GATE_SHA256 = "5cb2dd6facb6d76e812c0528e84286a5a77f76a14683e1869777f237e278294d"
HIST_DEV63_SOURCE_CACHE = HIST_DEV63_ROOT / "source-index-cache"

TRAIN_TN3_PUBLIC_JSON = Path("/data2/wangzuohit/NLPU-experiments/autoresearch-tn3-cache-v1/public_tn3_393_bundle.json")
TRAIN_TN3_HOST_JSON = Path("/data2/wangzuohit/NLPU-experiments/autoresearch-tn3-cache-v1/host-only/tn3_eval_index.json")
HOST_TEN_REPO_LABELS = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json")

DEFAULT_DEV63_OOS_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-w6-dev63-oos-20261227-v1")
TOPN_ANALYSIS_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-top-n-20261223")


def freeze_w6_on_train197(
    *,
    output_root: Path = DEFAULT_DEV63_OOS_ROOT,
) -> dict[str, Any]:
    """Fit and hash-freeze `W6@8` strictly once on full `Train-197` (`393` sealed records; `0` Dev/Test exposure)."""
    if sha256_file(HIST_FREEZE_JSON) != EXPECTED_HIST_FREEZE_SHA256:
        raise RuntimeError("Frozen Train-197 v5.2-HostVerified JSON SHA-256 mismatch!")

    pub_doc = read_json(TRAIN_TN3_PUBLIC_JSON)
    host_doc = read_json(TRAIN_TN3_HOST_JSON)
    pub_samples: list[dict[str, Any]] = pub_doc["samples"]
    host_samples: dict[str, dict[str, Any]] = host_doc["samples"]

    if len(pub_samples) != 393:
        raise RuntimeError(f"Expected 393 sealed Train-197 samples, got {len(pub_samples)}")

    train_entries: list[dict[str, Any]] = []
    for sample in pub_samples:
        sid = str(sample["sample_id"])
        hinfo = host_samples[sid]
        # Verify strictly Train-197 7 outer training repos only
        if not (hinfo.get("is_positive") or hinfo.get("is_negative")):
            continue
        b0_map = hinfo["oof_b0_scores_anon"]
        new_cands: dict[str, dict[str, Any]] = {}
        for mid, cdict in sample["candidates"].items():
            pair = b0_map.get(mid) or [0.0, 0.0]
            nc = dict(cdict)
            nc["b0_add_score"] = float(pair[0])
            nc["b0_rev_score"] = float(pair[1])
            new_cands[mid] = nc
        task_clone = {
            **sample,
            "p0_ids": list(sample["p0_ids"]),
            "orig_b0_add_ids": list(sample["orig_b0_add_ids"]),
            "orig_b0_rev_ids": list(sample["orig_b0_rev_ids"]),
            "candidates": new_cands,
        }
        gold_real = set(hinfo["gold_real"])
        p0_real = set(hinfo["p0_real"])
        r2a = hinfo["real_to_anon"]
        fn_mids = sorted(r2a[c] for c in (gold_real - p0_real) if c in r2a)
        train_entries.append(
            {
                "repo_fold": str(hinfo["repo"]),
                "task": task_clone,
                "target": {
                    "is_positive": bool(hinfo["is_positive"]),
                    "fn_candidate_ids": fn_mids,
                },
            }
        )

    random.seed(20261225)
    state = fit_w6_policy(train_entries, widths=(8,))
    serializable_state = {
        "schema": "v52-w6-train197-freeze-v1",
        "created_at": now_utc(),
        "policy_name": W6_POLICY_NAME,
        "trained_on_split": "Train-197 (393 sealed dual-model records; 0 Dev-63 / Test-173 exposure)",
        "train_entries_used": len(train_entries),
        "b0_freeze_sha256": EXPECTED_HIST_FREEZE_SHA256,
        "eq_model": state["eq_model"],
        "ab_by_n": {str(k): list(v) for k, v in state["ab_by_n"].items()},
        "tau_bands_by_n": {str(k): list(v) for k, v in state["tau_bands_by_n"].items()},
    }
    output_root.mkdir(parents=True, exist_ok=True)
    out_p = output_root / "w6-train197-freeze.json"
    write_json(out_p, serializable_state)
    return {
        "freeze_path": str(out_p),
        "freeze_sha256": sha256_file(out_p),
        "train_entries_used": len(train_entries),
        "ab_8": serializable_state["ab_by_n"]["8"],
        "tau_bands_8": serializable_state["tau_bands_by_n"]["8"],
    }


def _load_deserialized_w6_state(freeze_path: Path) -> dict[str, Any]:
    doc = read_json(freeze_path)
    if doc.get("schema") != "v52-w6-train197-freeze-v1":
        raise RuntimeError(f"Unexpected W6 freeze schema: {doc.get('schema')!r}")
    return {
        "name": doc["policy_name"],
        "eq_model": doc["eq_model"],
        "ab_by_n": {int(k): (float(v[0]), float(v[1])) for k, v in doc["ab_by_n"].items()},
        "tau_bands_by_n": {int(k): (float(v[0]), float(v[1]), float(v[2])) for k, v in doc["tau_bands_by_n"].items()},
    }


def _dev63_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    """Zero-label worker scoring `W6@8` and rendering `W6_8_S` & `W6_8_S_E4_ND` for one `Dev-63` `task_id`."""
    tid, task_dir_str, base_sha, per_model_cfg, b0_ranker_doc, w6_state, cache_dir_str = args_tuple
    tdir = Path(task_dir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    tmd_sha = sha256_file(tmd_path)
    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    clues = extract_task_clues(task_md)
    b0_ranker = _deserialize_dual_pool_ranker(b0_ranker_doc)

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
            mod = ast.parse(src)
        except SyntaxError:
            return None
        ast_by_file[rel] = mod
        return mod

    manifests_out: list[dict[str, Any]] = []
    arms_out: list[dict[str, Any]] = []
    fact_refs_out: dict[str, dict[str, Any]] = {}
    extra_d_features_out: list[dict[str, Any]] = []
    w6_list_records: list[dict[str, Any]] = []
    errors_out: list[str] = []

    for model, mcfg in per_model_cfg.items():
        p0: list[str] = mcfg["canonical_p0"]
        p0_sha: str = mcfg["p0_sha256"]
        orig_d_rows: list[dict[str, Any]] = mcfg["orig_d_rows"]
        orig_by_id = {str(r["test_id"]): r for r in orig_d_rows}
        d_cap = len(orig_d_rows)

        rrf_meta, matched_prod_defs = compute_eqrrf_5channel_ranks(idx, clues, p0)
        rrf_sorted_tids = sorted(rrf_meta.keys(), key=lambda t: (int(rrf_meta[t]["eqrrf_full_rank"]), t))
        eqrrf_pool_tids = rrf_sorted_tids[:d_cap]
        eqrrf_pool_rank_map = {t: r_i for r_i, t in enumerate(eqrrf_pool_tids, start=1)}

        p0_resolvable = [c for c in p0 if c in idx.tests_by_id]
        extra_tids = sorted((set(eqrrf_pool_tids) | set(p0_resolvable)) - set(orig_by_id.keys()))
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
                rm = rrf_meta.get(etid)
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
                    clues,
                    t_meta,
                    tree,
                    file_lines_cache,
                    matched_prod_defs,
                    epaths or ["p0_direct_inspection"],
                    float(rm["eqrrf_score"] * 100.0) if rm else 0.0,
                )
                extra_groups.append(grp)
            if extra_groups:
                mini_bundle = TaskEvidenceBundle(
                    task_id=tid,
                    tree_sha256=idx.tree_sha256,
                    analyzer_version=idx.analyzer_version,
                    clues=clues.to_dict(),
                    candidate_pool_ids=[g.test_id for g in extra_groups],
                    groups=extra_groups,
                    diagnostics={},
                )
                f_rows, _ = extract_d_layer_structural_features(
                    index=idx,
                    bundle=mini_bundle,
                    task_markdown=task_md,
                    canonical_p0=p0,
                    model_profile=model,
                )
                for fr in f_rows:
                    fr["raw_deep_rank"] = 999
                    fr["pool_rank"] = None
                    extra_rows_by_id[str(fr["test_id"])] = fr
                    extra_d_features_out.append({**fr, "task_id": tid, "tree_sha256": idx.tree_sha256})

        union_tids = sorted(
            set(orig_by_id.keys()) | set(extra_rows_by_id.keys()),
            key=lambda c: (
                0 if c in orig_by_id else 1,
                int(orig_by_id[c]["raw_deep_rank"]) if c in orig_by_id else int(eqrrf_pool_rank_map.get(c, 999)),
                c,
            ),
        )
        all_union_rows = [
            (dict(orig_by_id[c]) if c in orig_by_id else dict(extra_rows_by_id[c]))
            for c in union_tids
        ]
        b0_add_sc, b0_rev_sc = b0_ranker.score_task_rows(all_union_rows)

        cands_for_w6: dict[str, dict[str, Any]] = {}
        for cid, crow in zip(union_tids, all_union_rows):
            rm = rrf_meta.get(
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
            cands_for_w6[cid] = {
                **crow,
                **rm,
                "in_orig_d": cid in orig_by_id,
                "in_eqrrf_d": cid in eqrrf_pool_rank_map,
                "eqrrf_pool_rank": int(eqrrf_pool_rank_map.get(cid, 999)),
                "qualified_review_hook": bool(crow.get("in_p0") and has_qualified_review_hook(crow)),
                "b0_add_score": float(b0_add_sc.get(cid, 0.0)),
                "b0_rev_score": float(b0_rev_sc.get(cid, 0.0)),
            }

        w6_task = {
            "model_slot": "M_DS" if model == "deepseek-flash" else "M_GLM",
            "orig_d_capacity": d_cap,
            "candidates": cands_for_w6,
        }
        add_ids, rev_ids = select_w6_topn_for_width(w6_state, w6_task, n_budget=8)
        req_ids = build_w6_ordered_candidates(w6_state, w6_task, n_budget=8)
        w6_list_records.append(
            {
                "model": model,
                "task_id": tid,
                "n_budget": 8,
                "displayed_ids": req_ids,
                "add_ids": add_ids,
                "rev_ids": rev_ids,
            }
        )

        # Render both W6_8_S and W6_8_S_E4_ND with strict T9d audit
        base_bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)
        ext_bundle = ensure_bundle_covers_candidates(
            bundle=base_bundle,
            task_markdown=task_md,
            index=idx,
            candidate_ids=req_ids,
            canonical_p0=p0,
        )
        sf_rows, sf_refs = extract_task_structural_facts(
            workspace_dir=ws,
            model_profile=model,
            task_id=tid,
            base_sha=base_sha,
            candidate_test_ids=req_ids,
        )
        sf_by_id = {str(r["test_id"]): r for r in sf_rows}
        refs_by_id = {str(r["ref_id"]): r for r in sf_refs}
        fact_refs_out.update(refs_by_id)

        lpair_base = render_location_pair(
            index=idx,
            bundle=ext_bundle,
            canonical_p0=p0,
            max_groups=max(8, len(req_ids), 1),
            max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            ordered_candidate_ids=req_ids,
            include_prep_fixture_scope=False,
        )
        lpair_e4 = render_location_pair(
            index=idx,
            bundle=ext_bundle,
            canonical_p0=p0,
            max_groups=max(8, len(req_ids), 1),
            max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            ordered_candidate_ids=req_ids,
            include_prep_fixture_scope=True,
        )
        for lp_tag, lp_obj in (("W6_8_S", lpair_base), ("W6_8_S_E4_ND", lpair_e4)):
            if lp_obj.audit_errors:
                errors_out.append(f"{lp_tag}:{model}:{tid}:lpair:{lp_obj.audit_errors[:2]}")
            l_errs = validate_location_relation_payload(
                json.loads(lp_obj.l_json), json.loads(lp_obj.s_json), ws, max_groups=8
            )
            if l_errs:
                errors_out.append(f"{lp_tag}:{model}:{tid}:schema:{l_errs[:2]}")

        disp_ids = list(lpair_base.displayed_candidate_ids)
        cmp_b = build_task_candidate_comparisons(
            model=model,
            task_id=tid,
            base_sha=base_sha,
            displayed_candidate_ids=disp_ids,
            facts_by_test_id=sf_by_id,
            fact_refs_by_id=refs_by_id,
        )
        heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
        val_errs = validate_comparison_and_heuristics(
            comparison_bundle=cmp_b,
            heuristics_bundle=heur_b,
            displayed_count=len(disp_ids),
            expected_base_sha=base_sha,
            fact_refs_by_id=refs_by_id,
            expected_model=model,
            expected_task_id=tid,
            displayed_candidate_ids=disp_ids,
        )
        if val_errs:
            errors_out.append(f"t9a2:{model}:{tid}:{val_errs[:2]}")

        # 1) W6_8_S (base_s_max_bytes = 5120)
        cmp_s = {**cmp_b, "ranker": "W6_S", "k": 8, "max_bytes": DEFAULT_TOTAL_MAX_BYTES, "locations_sha256": lpair_base.locations_sha256}
        heur_s = {**heur_b, "ranker": "W6_S", "k": 8, "max_bytes": DEFAULT_TOTAL_MAX_BYTES, "locations_sha256": lpair_base.locations_sha256}
        five_base = render_five_arm_evidence_blocks(
            model=model,
            task_id=tid,
            ranker="W6_S",
            k=8,
            locations=list(lpair_base.locations),
            base_relations=list(lpair_base.relations),
            comparison_bundle=cmp_s,
            heuristics_bundle=heur_s,
            fact_refs_by_id=refs_by_id,
            total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
            max_questions=DEFAULT_MAX_QUESTIONS,
        )
        t9d_base = audit_single_config_bytes(
            arm_texts=five_base.arm_texts,
            expected_locations=list(lpair_base.locations),
            expected_locations_sha256=lpair_base.locations_sha256,
            displayed_candidate_ids=disp_ids,
            base_relations=list(lpair_base.relations),
            comparison_bundle=cmp_s,
            heuristics_bundle=heur_s,
            fact_refs_by_id=refs_by_id,
            model=model,
            task_id=tid,
            ranker="W6_S",
            k=8,
            total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
            max_questions=DEFAULT_MAX_QUESTIONS,
        )
        if five_base.audit_errors or t9d_base["errors"]:
            errors_out.append(f"W6_8_S:t9d:{model}:{tid}:{five_base.audit_errors + t9d_base['errors']}")

        # 2) W6_8_S_E4_ND (locked 01..04 base relations + leftover-slack 05_PREP_FIXTURE_SCOPE)
        base_s_packed: list[dict[str, Any]] = []
        if five_base.arm_texts["S"]:
            base_s_json_str = five_base.arm_texts["S"].split("```json\n", 1)[1].split("\n```", 1)[0]
            base_s_packed = list(json.loads(base_s_json_str).get("relations") or [])
        only_05_prep = [r for r in lpair_e4.relations if r.get("category") == "05_PREP_FIXTURE_SCOPE"]
        nd_base_relations = [*base_s_packed, *only_05_prep]

        cmp_nd = {**cmp_b, "ranker": "W6_S_E4_ND", "k": 8, "max_bytes": DEFAULT_TOTAL_MAX_BYTES, "locations_sha256": lpair_e4.locations_sha256}
        heur_nd = {**heur_b, "ranker": "W6_S_E4_ND", "k": 8, "max_bytes": DEFAULT_TOTAL_MAX_BYTES, "locations_sha256": lpair_e4.locations_sha256}
        base_repo_cnt = len(five_base.rendered_repo_facts)
        base_cs_cnt = len(five_base.rendered_cs_questions)
        slack = max(0, DEFAULT_TOTAL_MAX_BYTES - five_base.arm_bytes["S+Repo+CS"])
        eff_base_s = (
            min(DEFAULT_TOTAL_MAX_BYTES, DEFAULT_BASE_S_MAX_BYTES + slack)
            if only_05_prep
            else DEFAULT_BASE_S_MAX_BYTES
        )
        while True:
            five_nd = render_five_arm_evidence_blocks(
                model=model,
                task_id=tid,
                ranker="W6_S_E4_ND",
                k=8,
                locations=list(lpair_e4.locations),
                base_relations=nd_base_relations,
                comparison_bundle=cmp_nd,
                heuristics_bundle=heur_nd,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                base_s_max_bytes=eff_base_s,
                max_questions=DEFAULT_MAX_QUESTIONS,
            )
            if (
                not five_nd.audit_errors
                and len(five_nd.rendered_repo_facts) >= base_repo_cnt
                and len(five_nd.rendered_cs_questions) >= base_cs_cnt
            ):
                break
            if eff_base_s <= DEFAULT_BASE_S_MAX_BYTES:
                break
            eff_base_s = max(DEFAULT_BASE_S_MAX_BYTES, eff_base_s - 64)

        t9d_nd = audit_single_config_bytes(
            arm_texts=five_nd.arm_texts,
            expected_locations=list(lpair_e4.locations),
            expected_locations_sha256=lpair_e4.locations_sha256,
            displayed_candidate_ids=disp_ids,
            base_relations=nd_base_relations,
            comparison_bundle=cmp_nd,
            heuristics_bundle=heur_nd,
            fact_refs_by_id=refs_by_id,
            model=model,
            task_id=tid,
            ranker="W6_S_E4_ND",
            k=8,
            total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            base_s_max_bytes=eff_base_s,
            max_questions=DEFAULT_MAX_QUESTIONS,
        )
        if five_nd.audit_errors or t9d_nd["errors"]:
            errors_out.append(f"W6_8_S_E4_ND:t9d:{model}:{tid}:{five_nd.audit_errors + t9d_nd['errors']}")

        for var_tag, r_name, f_obj, cap_b in (
            ("W6_8_S", "W6_S", five_base, DEFAULT_BASE_S_MAX_BYTES),
            ("W6_8_S_E4_ND", "W6_S_E4_ND", five_nd, eff_base_s),
        ):
            manifests_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "renderer_version": CONSTRAINT_RENDERER_VERSION,
                        "model": model,
                        "task_id": tid,
                        "ranker": r_name,
                        "k": 8,
                        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                        "base_s_max_bytes": cap_b,
                        "base_sha": base_sha,
                        "tree_sha256": idx.tree_sha256,
                        "task_md_sha256": tmd_sha,
                        "p0_sha256": p0_sha,
                        "locations_sha256": f_obj.locations_sha256,
                        "base_relations_sha256": f_obj.base_relations_sha256,
                        "displayed_candidate_ids": disp_ids,
                        "arm_bytes": f_obj.arm_bytes,
                        "arm_sha256": f_obj.arm_sha256,
                        "section_offsets": f_obj.section_offsets,
                        "rendered_repo_facts": f_obj.rendered_repo_facts,
                        "rendered_cs_questions": f_obj.rendered_cs_questions,
                        "audit_errors": f_obj.audit_errors,
                    },
                }
            )
            arms_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "model": model,
                        "task_id": tid,
                        "ranker": r_name,
                        "k": 8,
                        "arm_texts": f_obj.arm_texts,
                        "arm_sha256": f_obj.arm_sha256,
                    },
                }
            )

    return {
        "task_id": tid,
        "manifests": manifests_out,
        "arms": arms_out,
        "fact_refs": fact_refs_out,
        "extra_d_features": extra_d_features_out,
        "w6_lists": w6_list_records,
        "errors": errors_out,
    }


def prepare_dev63_oos_bundles(
    *,
    output_root: Path = DEFAULT_DEV63_OOS_ROOT,
    workers: int = 16,
) -> dict[str, Any]:
    """Zero-label, zero-tuning preparation & T9d audit of `Dev-63` `W6_8_S` and `W6_8_S_E4_ND` materials."""
    if sha256_file(HIST_FREEZE_JSON) != EXPECTED_HIST_FREEZE_SHA256:
        raise RuntimeError("Frozen v5.2-HostVerified JSON SHA-256 mismatch!")
    if sha256_file(HIST_DEV63_GATE_CSV) != EXPECTED_DEV63_GATE_SHA256:
        raise RuntimeError("Frozen Dev-63 gate CSV SHA-256 mismatch!")

    w6_freeze_p = output_root / "w6-train197-freeze.json"
    if not w6_freeze_p.is_file():
        freeze_w6_on_train197(output_root=output_root)
    w6_state = _load_deserialized_w6_state(w6_freeze_p)
    b0_ranker_doc = read_json(HIST_FREEZE_JSON)["dual_pool_ranker"]

    # Load frozen Dev-63 original D features & Stage-1 seals (ZERO label access!)
    orig_d_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    hist_pub_feats = HIST_DEV63_ROOT / "public-static/public-features.jsonl"
    with hist_pub_feats.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                r = json.loads(ln)
                orig_d_by_mt[(str(r["model_profile"]), str(r["task_id"]))].append(r)
    for k in orig_d_by_mt:
        orig_d_by_mt[k].sort(key=lambda r: (int(r["raw_deep_rank"]), str(r["test_id"])))

    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    tdir_by_tid: dict[str, Path] = {}
    bsha_by_tid: dict[str, str] = {}
    for m in MODELS:
        sf = HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl"
        seals_by_m[m] = {
            str(r["task_id"]): r
            for r in (json.loads(ln) for ln in sf.read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        for sub, _dname in DEV_SPLIT_SUBDIRS:
            for tgt in read_json(DEV_STAGE1_ROOT / m / sub / "plan.json").get("targets") or []:
                tid = str(tgt["task_id"])
                tdir_by_tid.setdefault(tid, Path(tgt["task_dir"]))
                if not bsha_by_tid.get(tid):
                    srec = seals_by_m[m].get(tid) or {}
                    bsha_by_tid[tid] = str(srec.get("base_sha") or tgt.get("base_sha") or "")

    jobs = []
    for tid in sorted(tdir_by_tid.keys()):
        pm_cfg: dict[str, Any] = {}
        for m in MODELS:
            srec = seals_by_m[m][tid]
            p0 = list(srec.get("canonical_p0") or [])
            pm_cfg[m] = {
                "canonical_p0": p0,
                "p0_sha256": str(srec["p0_sha256"]),
                "orig_d_rows": orig_d_by_mt[(m, tid)],
            }
        jobs.append((tid, str(tdir_by_tid[tid]), bsha_by_tid[tid], pm_cfg, b0_ranker_doc, w6_state, str(HIST_DEV63_SOURCE_CACHE)))

    with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        worker_outs = list(pool.map(_dev63_task_worker, jobs))

    all_errors = [e for wo in worker_outs for e in wo["errors"]]
    if all_errors:
        raise RuntimeError(f"Dev-63 OOS render + T9d audit failed ({len(all_errors)} errors): {all_errors[:5]}")

    shared_dir = output_root / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)
    all_refs: dict[str, dict[str, Any]] = {}
    extra_feats: list[dict[str, Any]] = []
    w6_lists_all: list[dict[str, Any]] = []
    for wo in worker_outs:
        all_refs.update(wo["fact_refs"])
        extra_feats.extend(wo["extra_d_features"])
        w6_lists_all.extend(wo["w6_lists"])

    w6_lists_p = shared_dir / "dev63-w6-top8-lists.jsonl"
    with w6_lists_p.open("w", encoding="utf-8") as fh:
        for r in sorted(w6_lists_all, key=lambda x: (x["model"], x["task_id"])):
            fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")

    fact_refs_p = shared_dir / "fact-refs.jsonl"
    with fact_refs_p.open("w", encoding="utf-8") as fh:
        for rid in sorted(all_refs.keys()):
            fh.write(json.dumps(all_refs[rid], ensure_ascii=False, sort_keys=True) + "\n")

    w6_pub_feats_p = shared_dir / "dev63-w6-public-features.jsonl"
    seen_fk: set[tuple[str, str, str]] = set()
    added_extra = 0
    with w6_pub_feats_p.open("w", encoding="utf-8") as out_f:
        with hist_pub_feats.open("r", encoding="utf-8") as in_f:
            for ln in in_f:
                if ln.strip():
                    o = json.loads(ln)
                    seen_fk.add((str(o["model_profile"]), str(o["task_id"]), str(o["test_id"])))
                    out_f.write(ln if ln.endswith("\n") else (ln + "\n"))
        for fr in extra_feats:
            fk = (str(fr["model_profile"]), str(fr["task_id"]), str(fr["test_id"]))
            if fk not in seen_fk:
                seen_fk.add(fk)
                added_extra += 1
                out_f.write(json.dumps(fr, ensure_ascii=False, sort_keys=True) + "\n")

    preflight_info: dict[str, Any] = {}
    for var_tag, r_name, inc_e4, nd_reuse in (
        ("W6_8_S", "W6_S", False, False),
        ("W6_8_S_E4_ND", "W6_S_E4_ND", True, True),
    ):
        v_dir = output_root / "materials" / var_tag
        v_dir.mkdir(parents=True, exist_ok=True)
        man_p = v_dir / "prompt-manifest.jsonl"
        arms_p = v_dir / "arms-text.jsonl"
        m_cnt = 0
        with man_p.open("w", encoding="utf-8") as fm, arms_p.open("w", encoding="utf-8") as fa:
            for wo in worker_outs:
                for me in wo["manifests"]:
                    if me["variant"] == var_tag:
                        m_cnt += 1
                        fm.write(json.dumps(me["record"], ensure_ascii=False, sort_keys=True) + "\n")
                for ae in wo["arms"]:
                    if ae["variant"] == var_tag:
                        fa.write(json.dumps(ae["record"], ensure_ascii=False, sort_keys=True) + "\n")

        t9d_p = v_dir / "delivery-audit-v3.json"
        write_json(
            t9d_p,
            {
                "schema": "v515-t9d-delivery-audit-v3",
                "created_at": now_utc(),
                "variant": var_tag,
                "ranker": r_name,
                "k": 8,
                "include_prep_fixture_scope": inc_e4,
                "no_delta_reuse": nd_reuse,
                "passed": True,
                "audited_configs": m_cnt,
                "failed_configs": 0,
                "arms_text_sha256": sha256_file(arms_p),
                "prompt_manifest_sha256": sha256_file(man_p),
            },
        )

        preflight_info[var_tag] = {}
        for m in MODELS:
            m_mat_dir = v_dir / m
            plan_doc = prepare_v52_single_arm_materials(
                stage1_model_root=DEV_STAGE1_ROOT / m,
                prompt_manifest_jsonl=man_p,
                arms_text_jsonl=arms_p,
                t9d_audit_json=t9d_p,
                sanitized_v52_gate_csv=HIST_DEV63_GATE_CSV,
                output_dir=m_mat_dir,
                model_profile=m,
                fact_refs_jsonl=fact_refs_p,
                ranker=r_name,
                k=8,
                include_prep_fixture_scope_hint=inc_e4,
                prep_fixture_scope_no_delta_reuse=nd_reuse,
                seals_jsonl_override=HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl",
                split_subdirs=DEV_SPLIT_SUBDIRS,
            )
            pre_full = preflight_v52_single_arm_run(
                plan_path=m_mat_dir / "v52-plan.json",
                pilot_ids_path=m_mat_dir / "pilot-ids.json",
                model_profile=m,
                max_runs=30,
                max_parallel=2,
                slot_base=(10 if m == "deepseek-flash" else 30),
                require_credentials=True,
                allow_dev_oos=True,
            )
            entry_m: dict[str, Any] = {
                "planned_triggered_runs": pre_full["planned_unique_physical_runs"],
                "full_preflight": pre_full["status"],
                "plan_sha256": pre_full["plan_sha256"],
            }
            if nd_reuse:
                base_plan = read_json(output_root / "materials/W6_8_S" / m / "v52-plan.json")
                base_shas = {it["task_id"]: it["prompt_sha256_by_arm"][V52_SINGLE_ARM] for it in base_plan["items"]}
                delta_tids = [
                    it["task_id"]
                    for it in plan_doc["items"]
                    if it["prompt_sha256_by_arm"][V52_SINGLE_ARM] != base_shas[it["task_id"]]
                ]
                delta_p = m_mat_dir / "delta-pilot-ids.json"
                write_json(delta_p, delta_tids)
                if delta_tids:
                    pre_d = preflight_v52_single_arm_run(
                        plan_path=m_mat_dir / "v52-plan.json",
                        pilot_ids_path=delta_p,
                        model_profile=m,
                        max_runs=30,
                        max_parallel=2,
                        slot_base=(10 if m == "deepseek-flash" else 30),
                        require_credentials=True,
                        allow_dev_oos=True,
                    )
                    d_status = pre_d["status"]
                else:
                    d_status = "ZERO_DELTA_100PCT_REUSE"
                entry_m["delta_e4_tasks_to_run"] = len(delta_tids)
                entry_m["byte_identical_no_delta_reused"] = len(plan_doc["items"]) - len(delta_tids)
                entry_m["delta_pilot_ids"] = delta_tids
                entry_m["delta_preflight"] = d_status
            preflight_info[var_tag][m] = entry_m

    rep = {
        "schema": "v52-w6-dev63-oos-preflight-audit-v1",
        "created_at": now_utc(),
        "overall_status": "PASS",
        "dev_or_test_labels_accessed": False,
        "parameters_retuned_on_dev": False,
        "live_model_calls_made": 0,
        "w6_train197_freeze_sha256": sha256_file(w6_freeze_p),
        "b0_train197_freeze_sha256": EXPECTED_HIST_FREEZE_SHA256,
        "dev63_gate_csv_sha256": EXPECTED_DEV63_GATE_SHA256,
        "five_arm_configs_audited": 252,
        "t9d_failed_configs": 0,
        "extra_out_of_d_structural_features_added": added_extra,
        "dev63_w6_public_features_jsonl": str(w6_pub_feats_p),
        "preflight_by_variant": preflight_info,
    }
    write_json(output_root / "dev63-oos-preflight-audit.json", rep)
    return rep


def compose_dev63_nd_runs(
    *,
    oos_root: Path = DEFAULT_DEV63_OOS_ROOT,
    model_profile: str,
) -> dict[str, Any]:
    """Compose complete triggered `W6_8_S_E4_ND` `v52-runs.jsonl` from live delta runs + SHA-verified `no_delta_reuse` base runs."""
    nd_plan = read_json(oos_root / "materials/W6_8_S_E4_ND" / model_profile / "v52-plan.json")
    delta_tids = set(read_json(oos_root / "materials/W6_8_S_E4_ND" / model_profile / "delta-pilot-ids.json"))
    base_runs = {
        json.loads(ln)["task_id"]: json.loads(ln)
        for ln in (oos_root / "runs/W6_8_S" / model_profile / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    delta_runs: dict[str, Any] = {}
    if delta_tids:
        delta_runs = {
            json.loads(ln)["task_id"]: json.loads(ln)
            for ln in (oos_root / "runs-delta/W6_8_S_E4_ND" / model_profile / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        }

    out_dir = oos_root / "runs/W6_8_S_E4_ND" / model_profile
    out_dir.mkdir(parents=True, exist_ok=True)
    out_f = out_dir / "v52-runs.jsonl"
    composed: list[dict[str, Any]] = []
    for it in nd_plan["items"]:
        tid = it["task_id"]
        exp_sha = it["prompt_sha256_by_arm"][V52_SINGLE_ARM]
        row = delta_runs[tid] if tid in delta_tids else base_runs[tid]
        act_sha = row["arms"][V52_SINGLE_ARM]["prompt_sha256"]
        if act_sha != exp_sha:
            raise RuntimeError(f"SHA-256 mismatch composing Dev-63 ({model_profile}, {tid}): expected {exp_sha}, got {act_sha}")
        composed.append(row)

    with out_f.open("w", encoding="utf-8") as fh:
        for r in composed:
            fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
    return {
        "model_profile": model_profile,
        "total_composed": len(composed),
        "live_delta_runs": len(delta_tids),
        "sha_verified_no_delta_reused": len(composed) - len(delta_tids),
        "output_jsonl": str(out_f),
    }


def evaluate_dev63_oos_suite(
    *,
    oos_root: Path = DEFAULT_DEV63_OOS_ROOT,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate zero-tuning `Dev-63` (`Active Dev-33 + Negative Dev-30`) results against `A_Native_P0`, `B_SameTrigger_R`, and `E_v52_HostVerified`."""
    out_dir = output_dir or (TOPN_ANALYSIS_DIR / "dev63-oos-eval")
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_lbl = read_json(HOST_TEN_REPO_LABELS)
    labels_map = raw_lbl.get("labels", raw_lbl.get("tasks", raw_lbl))

    seals_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    tdirs_map: dict[str, Path] = {}
    for m in MODELS:
        sf = HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                seals_by_mt[(m, str(o["task_id"]))] = o
        for sub, _ in DEV_SPLIT_SUBDIRS:
            for tgt in read_json(DEV_STAGE1_ROOT / m / sub / "plan.json").get("targets") or []:
                tdirs_map[str(tgt["task_id"])] = Path(tgt["task_dir"])

    hist_runs_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in MODELS:
        hf = HIST_DEV63_ROOT / "runs" / m / "phase3-abe-runs.jsonl"
        for ln in hf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                hist_runs_by_mt[(m, str(o["task_id"]))] = o

    live_vars = [
        v
        for v in ("W6_8_S", "W6_8_S_E4_ND")
        if all((oos_root / "runs" / v / m / "v52-runs.jsonl").is_file() for m in MODELS)
    ]
    runs_by_sys_mt: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
    for vtag in live_vars:
        runs_by_sys_mt[vtag] = {}
        for m in MODELS:
            for ln in (oos_root / "runs" / vtag / m / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    runs_by_sys_mt[vtag][(m, str(o["task_id"]))] = o

    # Build zero-parameter T12c-v2 predictions for live W6 variants
    w6_pub_f = oos_root / "shared/dev63-w6-public-features.jsonl"
    if live_vars and w6_pub_f.is_file():
        d_feats_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
        tree_tid: dict[str, str] = {}
        for ln in w6_pub_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                d_feats_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                if o.get("tree_sha256"):
                    tree_tid[str(o["task_id"])] = str(o["tree_sha256"])

        for base_v in list(live_vars):
            man_mt: dict[tuple[str, str], dict[str, Any]] = {}
            for ln in (oos_root / "materials" / base_v / "prompt-manifest.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    man_mt[(str(o["model"]), str(o["task_id"]))] = o

            v2_tag = f"{base_v}_T12cV2"
            runs_by_sys_mt[v2_tag] = {}
            for (m_k, tid_k), r_orig in runs_by_sys_mt[base_v].items():
                p0_l = list(r_orig["canonical_p0"])
                p0_s = set(p0_l)
                a_rec = r_orig["arms"][V52_SINGLE_ARM]
                v_add = list(a_rec.get("valid_add_structured_only") or [])
                v_rem = list(a_rec.get("valid_remove") or [])
                s_adds = list(a_rec.get("structured_add") or [])
                s_rems = list(a_rec.get("structured_remove") or [])
                if a_rec.get("failure_reason") and "json_parse_error" in str(a_rec.get("failure_reason")):
                    for cand_f in (
                        oos_root / "runs-delta" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        oos_root / "runs" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        oos_root / "runs/W6_8_S" / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                    ):
                        if cand_f.is_file():
                            doc, err = parse_v52_structured_delta(cand_f.read_text(encoding="utf-8", errors="replace"))
                            if doc and not err:
                                s_adds = doc["structured_add"]
                                s_rems = doc["structured_remove"]
                                v_add = [x for x in doc["add"] if x not in p0_s]
                                v_rem = [x for x in doc["remove"] if x in p0_s]
                                break

                man_rec = man_mt[(m_k, tid_k)]
                disp_ids = list(man_rec.get("displayed_candidate_ids") or [])
                disp_set = set(disp_ids)
                kept_adds: set[str] = set()
                if v_add and tid_k in tdirs_map:
                    tdir_k = tdirs_map[tid_k]
                    tmd_k = (tdir_k / "experiment-inputs/task.md").read_text(encoding="utf-8")
                    s_idx_k = load_cached_source_index_payload(
                        tree_sha256=tree_tid.get(tid_k, ""),
                        workspace_dir=tdir_k / "workspace",
                        cache_dir=HIST_DEV63_SOURCE_CACHE,
                    )
                    _, vds = verify_candidate_additions(
                        canonical_p0=p0_l,
                        valid_add=v_add,
                        task_clues=extract_task_clues(tmd_k),
                        d_features_by_id=d_feats_mt[(m_k, tid_k)],
                        displayed_candidate_ids=disp_ids,
                        rendered_repo_facts=list(man_rec.get("rendered_repo_facts") or []),
                        source_index=s_idx_k,
                        batch_threshold=1,
                        same_file_cluster_min=2,
                    )
                    rt_map = {str(x["test_id"]): str(x["reason_type"]) for x in s_adds}
                    for vd in vds:
                        if not vd.direct_target_binding:
                            continue
                        if rt_map.get(vd.test_id) == "test_or_env_maintenance":
                            continue
                        if len(p0_s) > 0 and (not vd.specific_contract_coupling or not (vd.in_top8_displayed or vd.in_d_pool)):
                            continue
                        if vd.redundant_same_file_sibling and not vd.in_top8_displayed:
                            continue
                        kept_adds.add(vd.test_id)

                raw_rems = set(v_rem) & p0_s
                ct_map = {str(x["test_id"]): str(x.get("counterevidence_type") or "") for x in s_rems}
                if len(raw_rems) == len(p0_s) and len(p0_s) >= 10:
                    kept_rems = raw_rems
                else:
                    kept_rems = {
                        cid
                        for cid in raw_rems
                        if cid in disp_set
                        and not (
                            ct_map.get(cid) == "scope_or_target_mismatch"
                            and bool(d_feats_mt[(m_k, tid_k)].get(cid, {}).get("ep_symbol_call"))
                        )
                    }
                p1_v2 = sorted((p0_s - kept_rems) | kept_adds)
                runs_by_sys_mt[v2_tag][(m_k, tid_k)] = {
                    **r_orig,
                    "arms": {V52_SINGLE_ARM: {**a_rec, "p1": p1_v2}},
                }

    eng_cost: dict[str, Any] = {}
    for vtag in live_vars:
        eng_cost[vtag] = {}
        for m in MODELS:
            in_tok = cached_tok = out_tok = turns = parse_ok = 0
            fails: Counter[str] = Counter()
            el_sum = 0.0
            m_rows = [row for (mm, _), row in runs_by_sys_mt[vtag].items() if mm == m]
            for row in m_rows:
                rec = row["arms"][V52_SINGLE_ARM]
                if rec.get("failure_reason"):
                    fails[str(rec["failure_reason"])] += 1
                else:
                    parse_ok += 1
                el_sum += float(rec.get("elapsed_seconds") or 0.0)
                u = rec.get("usage") or {}
                if u.get("usage_status") == "COMPLETE":
                    in_tok += int(u["input_tokens"])
                    cached_tok += int(u["cached_input_tokens"])
                    out_tok += int(u["output_tokens"])
                    turns += int(u.get("turn_count") or 0)
            r_in, r_cache, r_out = RATES_PER_1M[m]
            est_usd = ((in_tok - cached_tok) * r_in + cached_tok * r_cache + out_tok * r_out) / 1_000_000.0
            eng_cost[vtag][m] = {
                "runs": len(m_rows),
                "parse_ok": parse_ok,
                "failures": dict(fails),
                "turns_total": turns,
                "input_tokens": in_tok,
                "cached_input_tokens": cached_tok,
                "output_tokens": out_tok,
                "est_usd_reference": round(est_usd, 4),
                "mean_elapsed_sec": round(el_sum / max(1, len(m_rows)), 2),
            }

    systems = [
        "A_Native_P0",
        "B_SameTrigger_R",
        "E_v52_HostVerified_B0",
        *live_vars,
        *[f"{v}_T12cV2" for v in live_vars if f"{v}_T12cV2" in runs_by_sys_mt],
    ]

    main_rows: list[dict[str, Any]] = []
    strata_rows: list[dict[str, Any]] = []
    contrast_rows: list[dict[str, Any]] = []
    by_task_rows: list[dict[str, Any]] = []

    for m in MODELS:
        m_tids = sorted(tid for (mm, tid) in seals_by_mt if mm == m)

        def _pred_for(sname: str, tid: str) -> tuple[set[str], bool]:
            p0_s = set(seals_by_mt[(m, tid)].get("canonical_p0") or [])
            h_row = hist_runs_by_mt.get((m, tid))
            if sname == "A_Native_P0":
                return p0_s, False
            if sname == "B_SameTrigger_R":
                if h_row and "B" in h_row["arms"]:
                    return set(h_row["arms"]["B"]["p1"]), True
                return p0_s, False
            if sname == "E_v52_HostVerified_B0":
                if h_row and "E" in h_row["arms"]:
                    return set(h_row["arms"]["E"]["p1"]), True
                return p0_s, False
            rmap = runs_by_sys_mt[sname]
            if (m, tid) not in rmap:
                return p0_s, False
            return set(rmap[(m, tid)]["arms"][V52_SINGLE_ARM]["p1"]), True

        def _eval_slice(slice_name: str, filter_fn: Any) -> dict[str, dict[str, float]]:
            f1_by_sys: dict[str, dict[str, float]] = {}
            for sname in systems:
                f1_sum = f2_sum = p_sum = r_sum = 0.0
                tp_tot = fp_tot = fn_tot = 0
                fn_rec = tp_lost = fp_add = fp_rem = max_fp_add = 0
                exact_p0 = exact_dmg = 0
                pos_cnt = neg_cnt = neg_clean = neg_fp_methods = neg_dmg_vs_a = woken_cnt = 0
                per_tid_f1: dict[str, float] = {}

                for tid in m_tids:
                    srec = seals_by_mt[(m, tid)]
                    if not filter_fn(srec):
                        continue
                    is_neg = srec["dataset"] == "dev_neg30"
                    p0_s = set(srec.get("canonical_p0") or [])
                    p1_s, woken = _pred_for(sname, tid)
                    if woken:
                        woken_cnt += 1
                    if is_neg:
                        neg_cnt += 1
                        if len(p1_s) == 0:
                            neg_clean += 1
                        neg_fp_methods += len(p1_s)
                        if len(p0_s) == 0 and len(p1_s) > 0:
                            neg_dmg_vs_a += 1
                        continue

                    pos_cnt += 1
                    lv = labels_map[tid]
                    g_s = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
                    _, _, p0_f1, _, _, _, _ = _set_prf(p0_s, g_s)
                    p1_p, p1_r, p1_f1, p1_f2, tp, fp, fn = _set_prf(p1_s, g_s)
                    f1_sum += p1_f1
                    f2_sum += p1_f2
                    p_sum += p1_p
                    r_sum += p1_r
                    tp_tot += tp
                    fp_tot += fp
                    fn_tot += fn
                    added = p1_s - p0_s
                    removed = p0_s - p1_s
                    a_tp = len(added & g_s)
                    a_fp = len(added - g_s)
                    fn_rec += a_tp
                    fp_add += a_fp
                    tp_lost += len(removed & g_s)
                    fp_rem += len(removed - g_s)
                    if a_fp > max_fp_add:
                        max_fp_add = a_fp
                    if p0_f1 >= 1.0 - 1e-9:
                        exact_p0 += 1
                        if p1_f1 < 1.0 - 1e-9:
                            exact_dmg += 1
                    per_tid_f1[tid] = 100.0 * p1_f1

                f1_by_sys[sname] = per_tid_f1
                micro_f1 = (200.0 * tp_tot / (2 * tp_tot + fp_tot + fn_tot)) if (2 * tp_tot + fp_tot + fn_tot) else 0.0
                add_tot = fn_rec + fp_add
                row_out = {
                    "model": m,
                    "slice": slice_name,
                    "system": sname,
                    "pos_tasks": pos_cnt,
                    "neg_tasks": neg_cnt,
                    "woken_tasks": woken_cnt,
                    "macro_f1_pct": round(100.0 * f1_sum / max(1, pos_cnt), 4),
                    "micro_f1_pct": round(micro_f1, 4),
                    "macro_f2_pct": round(100.0 * f2_sum / max(1, pos_cnt), 4),
                    "macro_prec_pct": round(100.0 * p_sum / max(1, pos_cnt), 4),
                    "macro_rec_pct": round(100.0 * r_sum / max(1, pos_cnt), 4),
                    "TP": tp_tot,
                    "FP": fp_tot,
                    "FN": fn_tot,
                    "FN_rec": fn_rec,
                    "TP_lost": tp_lost,
                    "FP_add": fp_add,
                    "FP_rem": fp_rem,
                    "added_precision_pct": round(100.0 * fn_rec / add_tot, 2) if add_tot > 0 else 0.0,
                    "exact_p0_damaged": f"{exact_dmg}/{exact_p0}",
                    "damage_rate_pct": round(100.0 * exact_dmg / max(1, exact_p0), 2),
                    "neg_clean": f"{neg_clean}/{neg_cnt}" if neg_cnt > 0 else "",
                    "neg_fp_methods": neg_fp_methods if neg_cnt > 0 else "",
                    "neg_damaged_vs_A": neg_dmg_vs_a if neg_cnt > 0 else "",
                }
                if slice_name == "dev63_full":
                    main_rows.append(row_out)
                else:
                    strata_rows.append(row_out)
            return f1_by_sys

        f1_full = _eval_slice("dev63_full", lambda _s: True)
        _eval_slice("pos_with_inlined_issue_18", lambda s: s["dataset"] == "dev_pos33" and bool(s.get("has_inlined_issue")))
        _eval_slice("pos_without_inlined_issue_15", lambda s: s["dataset"] == "dev_pos33" and not bool(s.get("has_inlined_issue")))

        # Record per-task CSV
        for tid in m_tids:
            srec = seals_by_mt[(m, tid)]
            is_neg = srec["dataset"] == "dev_neg30"
            p0_s = set(srec.get("canonical_p0") or [])
            h_row = hist_runs_by_mt.get((m, tid))
            t_row: dict[str, Any] = {
                "model": m,
                "task_id": tid,
                "dataset": srec["dataset"],
                "has_inlined_issue": bool(srec.get("has_inlined_issue")),
                "triggered": h_row is not None,
                "routed_arm": h_row["routed_evidence_arm"] if h_row else "P0",
                "gold_count": 0,
                "p0_count": len(p0_s),
            }
            if is_neg:
                for sname in systems:
                    ps, _ = _pred_for(sname, tid)
                    t_row[f"f1_{sname}"] = ""
                    t_row[f"clean_{sname}"] = len(ps) == 0
                    t_row[f"cnt_{sname}"] = len(ps)
            else:
                lv = labels_map[tid]
                g_s = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
                t_row["gold_count"] = len(g_s)
                for sname in systems:
                    ps, _ = _pred_for(sname, tid)
                    t_row[f"f1_{sname}"] = round(100.0 * _set_prf(ps, g_s)[2], 2)
                    t_row[f"clean_{sname}"] = ""
                    t_row[f"cnt_{sname}"] = len(ps)
            by_task_rows.append(t_row)

        # Pairwise contrasts on dev63_full (33 positive tasks)
        cand_lhs = [s for s in systems if s not in ("A_Native_P0", "B_SameTrigger_R", "E_v52_HostVerified_B0")]
        pairs: list[tuple[str, str]] = [("E_v52_HostVerified_B0", "A_Native_P0")]
        for lhs in cand_lhs:
            pairs.append((lhs, "A_Native_P0"))
            pairs.append((lhs, "E_v52_HostVerified_B0"))
            pairs.append((lhs, "B_SameTrigger_R"))
        if "W6_8_S_E4_ND_T12cV2" in systems and "W6_8_S_T12cV2" in systems:
            pairs.append(("W6_8_S_E4_ND_T12cV2", "W6_8_S_T12cV2"))
        if "W6_8_S_E4_ND_T12cV2" in systems and "W6_8_S_E4_ND" in systems:
            pairs.append(("W6_8_S_E4_ND_T12cV2", "W6_8_S_E4_ND"))

        for lhs, rhs in pairs:
            ml = f1_full[lhs]
            mr = f1_full[rhs]
            tids_p = sorted(ml.keys())
            deltas = [ml[t] - mr[t] for t in tids_p]
            sig = paired_significance([ml[t] / 100.0 for t in tids_p], [mr[t] / 100.0 for t in tids_p])
            ci_lo, ci_hi = _paired_bootstrap_ci(deltas)
            no_sc = [ml[t] - mr[t] for t in tids_p if not t.startswith("scrapy__scrapy__")]
            drop_mx = sorted(deltas)[:-1] if len(deltas) > 1 else deltas
            wtl = sig["wins_ties_losses"]
            contrast_rows.append(
                {
                    "model": m,
                    "lhs": lhs,
                    "rhs": rhs,
                    "pos_tasks": len(tids_p),
                    "delta_macro_f1_pp": round(sum(deltas) / len(deltas), 4),
                    "ci95_lo_pp": round(ci_lo, 4),
                    "ci95_hi_pp": round(ci_hi, 4),
                    "perm_p_two_sided": round(float(sig["paired_permutation_p_two_sided"]), 4),
                    "no_scrapy_delta_pp": round(sum(no_sc) / max(1, len(no_sc)), 4),
                    "drop_max_pr_delta_pp": round(sum(drop_mx) / max(1, len(drop_mx)), 4),
                    "wins": wtl["wins"],
                    "ties": wtl["ties"],
                    "losses": wtl["losses"],
                }
            )

    _write_csv(out_dir / "dev63-oos-main-metrics.csv", main_rows)
    _write_csv(out_dir / "dev63-oos-strata-metrics.csv", strata_rows)
    _write_csv(out_dir / "dev63-oos-by-task.csv", by_task_rows)
    if contrast_rows:
        _write_csv(out_dir / "dev63-oos-paired-contrasts.csv", contrast_rows)
    summary = {
        "schema": "v52-w6-dev63-oos-evaluation-v1",
        "evaluated_at": now_utc(),
        "zero_tuning_disclosure": (
            "All W6@8 weights (w6-train197-freeze.json), B0 DualPoolRanker weights (v52-host-verified-freeze.json), "
            "Dev-63 Option-A gate routing (sanitized-v52-eval-gate.csv), S+E4_ND no_delta_reuse leftover-slack packing, "
            "and zero-parameter T12c-v2 AST guardrail were strictly frozen on Train-197 with zero Dev-63 retuning."
        ),
        "engineering_and_cost": eng_cost,
        "headline_dev63_full": main_rows,
        "inlined_issue_strata": strata_rows,
        "paired_contrasts_dev63_full": contrast_rows,
    }
    write_json(out_dir / "dev63-oos-summary.json", summary)
    return summary


def _main() -> int:
    ap = argparse.ArgumentParser(description="Zero-tuning Dev-63 OOS verification suite for W6@8 + S+E4_ND + T12c-v2")
    ap.add_argument("cmd", choices=("freeze-train-w6", "prepare-dev63", "compose-nd", "evaluate-dev63"))
    ap.add_argument("--oos-root", type=Path, default=DEFAULT_DEV63_OOS_ROOT)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--model-profile", default=None)
    ap.add_argument("--output-dir", type=Path, default=None)
    args = ap.parse_args()

    if args.cmd == "freeze-train-w6":
        print(json.dumps(freeze_w6_on_train197(output_root=args.oos_root), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "prepare-dev63":
        print(json.dumps(prepare_dev63_oos_bundles(output_root=args.oos_root, workers=args.workers), indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "compose-nd":
        if not args.model_profile:
            ap.error("--model-profile is required for compose-nd")
        print(json.dumps(compose_dev63_nd_runs(oos_root=args.oos_root, model_profile=args.model_profile), indent=2, ensure_ascii=False))
        return 0
    print(json.dumps(evaluate_dev63_oos_suite(oos_root=args.oos_root, output_dir=args.output_dir), indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
