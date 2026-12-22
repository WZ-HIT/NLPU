"""v5.2 Phase 3 (`T14a / T14b`): Method hash-freeze, unseen-split static preflight, and `A / B / E` runner.

Freezes `v5.2-HostVerified` strictly once on `Train-197` (`393` dual-model tasks; ZERO `Dev / Test`
label access) and prepares/executes locked `A (Native P0) / B (Same-Trigger Free Review) / E (v5.2-HostVerified)`
evaluations on unseen splits (`Dev-63`, `Test-173`, or fresh holdout):

1. `freeze_v52_host_verified_on_train`:
   - Fits `DualPoolRanker(pack="B0", l2=50.0)` once on full `Train-197`.
   - Fits `FrozenReviewGate` + per-entry `C2 (k=8, b40)` thresholds `(thr_empty, thr_add, thr_review)` on `Train-197`.
   - Fits `CalibratedC2PlusT12aGate` on full `Train-197` under `R3_DualLayer_v52` + `T12c`.
   - Serializes all weights, empirical reference distributions, thresholds, and rule versions to
     `v52-host-verified-freeze.json`.
2. `prepare_v52_phase3_split_preflight`:
   - Strictly zero-label, zero-live-call offline pipeline for any unseen Stage-1 sealed split (`Dev-63` etc.):
     canonicalizes `P0` -> extracts `D`-layer AST features & `T8` structural facts -> scores with frozen `B0`
     ranker -> renders `8 KiB` `k=8` locations/relations -> builds `T9a.2` comparisons/heuristics -> renders
     `T9b.2` `Q0` evidence blocks with full visible-span audit -> extracts `v52` tri-dimensional state features
     with `T11d` anti-leakage check -> applies frozen `G_C2_Plus_T12a` + `R3_DualLayer_v52` -> writes byte-locked
     Stage-2 `arm_B` (`R`) and `arm_E` (`routed_arm`) prompts + `v52-phase3-plan.json` + cost breakdown.
3. `execute_v52_phase3_abe`:
   - Fail-closed (`--authorize-live-models` required) isolated Codex Docker Stage-2 runner for `B` and `E`
     (supporting `neg_arms=("E",)` or `neg_arms=("B", "E")`), applying `T12c` method-level static AST
     necessity verification to `E` while keeping `B` as pure free review (`R`).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
import contextlib
import csv
import hashlib
import json
from pathlib import Path
import queue
import random
import re
import sys
import threading
from typing import Any

from .model_profiles import resolve_model_profile, resolve_secret_file
from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v52_feature_audit import FORBIDDEN_COLUMN_SUBSTRINGS, FORBIDDEN_EXACT_COLUMNS
from .v51_gate_ablation import _eval_task_with_entry_thresholds, _select_per_entry_thresholds_on_train
from .v51_oracle_analysis import _set_metrics, compute_five_oracles
from .v51_pair_runner import (
    ArmExecutorFn,
    _acquire_runner_lock,
    _atomic_write_json,
    _default_container_arm_executor,
    _is_strict_int,
    _normalize_usage,
    _prepare_stage2_runtime_bundle,
    _validate_slot_range,
    check_stage2_runtime,
)
from .v51_paired_stage2 import (
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
    _FORBIDDEN_GATE_HOST_COLUMNS,
    _get_git_head_sha,
    apply_stage2_delta,
    parse_stage2_delta,
    render_stage2_five_arm_prompt_with_offsets,
)
from .v51_ranker import DualPoolRanker, L2LogisticModel, mix_ranked_candidates
from .v51_review_gate import FrozenReviewGate, compute_task_gate_raw_scores
from .v52_loro_eval import DEFAULT_PHASE0_DIR, DEFAULT_TRAIN_LABELS, _set_prf
from .v52_selective_policy import (
    CalibratedC2PlusT12aGate,
    fit_c2_plus_t12a_gate_on_train_fold,
    select_evidence_arm,
)
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
    V52_FEATURE_SCHEMA_VERSION,
    extract_single_task_inference_features,
    load_cached_source_index_payload,
    parse_public_task_markdown,
)
from .v52_structured_contract import (
    ALLOWED_ROUTED_EVIDENCE_ARMS,
    _repair_invalid_json_backslashes_in_strings,
    _source_index_to_dict,
)

BATCH_DIR = BENCH / "batch"
PUBLIC_V5_SRC = BATCH_DIR / "public_v5"
for _p in (str(BATCH_DIR), str(BENCH), str(PUBLIC_V5_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as id_res  # type: ignore
from public_static_evidence import (  # type: ignore
    ADDITION_VERIFIER_VERSION,
    ANALYZER_VERSION,
    COMPARISON_RULE_VERSION,
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    FACT_RULE_VERSION,
    FEATURE_RULE_VERSION,
    HEURISTICS_RULE_VERSION,
    audit_visible_spans_from_utf8_bytes,
    build_or_load_source_index,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_evidence,
    extract_task_structural_facts,
    render_five_arm_evidence_blocks,
    render_location_pair,
    validate_comparison_and_heuristics,
    verify_candidate_additions,
)

V52_FREEZE_SCHEMA = "v52-host-verified-freeze-v1"
V52_PHASE3_PLAN_SCHEMA = "v52-phase3-abe-plan-v1"
V52_PHASE3_EVIDENCE_MODE = "v52-host-verified-q0-lightweight-v1"
PHASE3_ARMS: tuple[str, ...] = ("B", "E")

# Historical Train-197 Stage-2 physical run reference cost & token averages (from sealed T10b + T13c)
REFERENCE_USD_PER_RUN: dict[str, dict[str, float]] = {
    "deepseek-flash": {"B": 0.0115, "E": 0.0145},
    "glm-5-3-flash": {"B": 0.0215, "E": 0.0255},
}


def _serialize_logistic_model(m: L2LogisticModel) -> dict[str, Any]:
    return {
        "l2": m.l2,
        "max_iter": m.max_iter,
        "tol": m.tol,
        "means": list(m.means),
        "stds": list(m.stds),
        "weights": list(m.weights),
        "degenerate_prob": m.degenerate_prob,
    }


def _deserialize_dual_pool_ranker(doc: dict[str, Any]) -> DualPoolRanker:
    rk = DualPoolRanker(pack=str(doc["pack"]), l2=float(doc["l2"]))
    for attr, key in (("add_model", "add_model"), ("review_model", "review_model")):
        src = doc[key]
        mdl: L2LogisticModel = getattr(rk, attr)
        mdl.l2 = float(src["l2"])
        mdl.max_iter = int(src["max_iter"])
        mdl.tol = float(src["tol"])
        mdl.means = [float(x) for x in src["means"]]
        mdl.stds = [float(x) for x in src["stds"]]
        mdl.weights = [float(x) for x in src["weights"]]
        mdl.degenerate_prob = None if src["degenerate_prob"] is None else float(src["degenerate_prob"])
    return rk


def parse_lightweight_delta_with_backslash_guard(raw_text: str) -> tuple[dict[str, Any] | None, str | None, bool]:
    """Parse lightweight Stage-2 JSON delta `{"add": [...], "remove": [...]}` with invalid-backslash fallback."""
    delta, err = parse_stage2_delta(raw_text)
    if delta is not None:
        return delta, None, False
    if err and "escape" in err.lower():
        txt = (raw_text or "").strip()
        m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, re.DOTALL)
        cand = m.group(1) if m else txt
        if not cand.startswith("{"):
            s = cand.find("{")
            e = cand.rfind("}")
            if s >= 0 and e > s:
                cand = cand[s : e + 1]
        repaired = _repair_invalid_json_backslashes_in_strings(cand)
        delta2, err2 = parse_stage2_delta(repaired)
        if delta2 is not None:
            return delta2, None, True
        return None, err2, False
    return None, err, False


def freeze_v52_host_verified_on_train(
    *,
    output_freeze_json: Path,
    train_public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    train_stage1_root: Path = DEFAULT_STAGE1_ROOT,
    train_labels_json: Path = DEFAULT_TRAIN_LABELS,
    train_phase0_dir: Path = DEFAULT_PHASE0_DIR,
    train_sealed_t10b_dir: Path = DEFAULT_SEALED_DIR,
    train_prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    train_source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    models: tuple[str, ...] = ("deepseek-flash", "glm-5-3-flash"),
    ranker_pack: str = "B0",
    ranker_l2: float = 50.0,
    width_k: int = 8,
    c2_budget: float = 0.40,
) -> dict[str, Any]:
    """Fit and hash-freeze all `v5.2-HostVerified` parameters strictly once on full `Train-197` (`0` Dev/Test exposure)."""
    audit_path = train_phase0_dir / "t11d-feature-audit.json"
    if not audit_path.is_file() or read_json(audit_path).get("overall_status") != "PASS":
        raise RuntimeError(f"Refusing to freeze v5.2 without passed T11d audit: {audit_path}")

    raw_lbl = read_json(train_labels_json)
    labels_map = raw_lbl.get("labels", raw_lbl)

    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    tree_by_tid: dict[str, str] = {}
    with train_public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                r = json.loads(ln)
                mt = (str(r["model_profile"]), str(r["task_id"]))
                feats_by_mt[mt].append(r)
                if r.get("tree_sha256"):
                    tree_by_tid[mt[1]] = str(r["tree_sha256"])

    seals_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    splits_by_mt: dict[tuple[str, str], str] = {}
    s1_tdir_by_mt: dict[tuple[str, str], Path] = {}
    sealed_models_per_tid: Counter[str] = Counter()

    for m in models:
        m_s1 = train_stage1_root / m
        for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                if rec.get("sealed") is True:
                    seals_by_mt[(m, str(rec["task_id"]))] = rec
                    sealed_models_per_tid[str(rec["task_id"])] += 1
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            for tgt in read_json(m_s1 / sub / "plan.json").get("targets") or []:
                splits_by_mt[(m, str(tgt["task_id"]))] = sname
                s1_tdir_by_mt[(m, str(tgt["task_id"]))] = Path(tgt["task_dir"])

    # 1. Fit DualPoolRanker(B0, l2=50.0) on all 393 sealed Train-197 tasks
    train_bundles: list[dict[str, Any]] = []
    for (m, tid), srec in sorted(seals_by_mt.items()):
        sname = splits_by_mt[(m, tid)]
        p0_set = set(srec.get("canonical_p0") or [])
        if sname == "train_pos157":
            lv = labels_map.get(tid)
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
        else:
            g_set = set()
        pr_w = 1.0 / max(1, sealed_models_per_tid[tid])
        train_bundles.append({
            "model": m,
            "task_id": tid,
            "dataset": sname,
            "rows": feats_by_mt[(m, tid)],
            "p0_set": p0_set,
            "gold_set": g_set,
            "pr_weight": pr_w,
        })

    ranker = DualPoolRanker(pack=ranker_pack, l2=ranker_l2).fit(task_bundles=train_bundles)

    # 2. Fit FrozenReviewGate + per-entry C2 (k=8, b40) thresholds on full Train-197
    # Use the 8 KiB displayed_candidate_ids from Train prompt_manifest (or mix_ranked_candidates fallback)
    man_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    with train_prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if str(o.get("ranker")) == ranker_pack and int(o.get("k") or 0) == width_k:
                    man_by_mt[(str(o["model"]), str(o["task_id"]))] = o

    c2_train_items: list[dict[str, Any]] = []
    gate_recs_train: list[dict[str, Any]] = []
    for tb in train_bundles:
        m, tid = tb["model"], tb["task_id"]
        rows = tb["rows"]
        rows_by_id = {str(r["test_id"]): r for r in rows}
        add_s, rev_s = ranker.score_task_rows(rows)
        mixed = mix_ranked_candidates(task_rows=rows, add_scores=add_s, review_scores=rev_s, k=width_k)
        # Note: verify displayed candidates against 8 KiB budget
        disp_ids = [r["test_id"] for r in mixed]
        disp_rows = [rows_by_id[cid] for cid in disp_ids if cid in rows_by_id]
        g_rec = compute_task_gate_raw_scores(
            displayed_rows=disp_rows,
            p0_is_empty=(len(tb["p0_set"]) == 0),
            add_scores=add_s,
            review_scores=rev_s,
        )
        gate_recs_train.append(g_rec)
        if tb["gold_set"]:
            bf1 = _set_metrics(tb["p0_set"], tb["gold_set"])[3]
            jf1 = _set_metrics(compute_five_oracles(tb["p0_set"], tb["gold_set"], disp_ids)["Joint"], tb["gold_set"])[3]
            djf1 = jf1 - bf1
        else:
            djf1 = 0.0
        c2_train_items.append({
            "model": m,
            "task_id": tid,
            "gate_rec": g_rec,
            "pr_weight": tb["pr_weight"],
            "delta_joint_f1": djf1,
            "is_neg_empty": (tb["dataset"] == "train_neg40" and len(tb["p0_set"]) == 0),
        })

    base_gate = FrozenReviewGate().fit(gate_recs_train)
    base_thr = float(base_gate.budget_thresholds[c2_budget])
    thr_empty, thr_add, thr_review = _select_per_entry_thresholds_on_train(
        train_items=c2_train_items,
        ref_empty=base_gate.ref_empty,
        ref_add=base_gate.ref_add,
        ref_review=base_gate.ref_review,
        base_unified_thr=base_thr,
        budget=c2_budget,
    )

    # 3. Fit CalibratedC2PlusT12aGate on full Train-197 under R3_DualLayer_v52 + T12c
    with (train_phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}
    with (train_phase0_dir / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    paired_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in models:
        with (train_sealed_t10b_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    paired_by_mt[(m, o["task_id"])] = o

    batch_tids = {
        tid
        for (m, tid), pr in paired_by_mt.items()
        for aobj in pr["arms"].values()
        if len(aobj.get("valid_add") or []) >= 3 and not aobj.get("fallback_to_p0")
    }
    pred_ver: dict[tuple[str, str, str], set[str]] = {}
    for (m, tid), pr in paired_by_mt.items():
        p0_s = set(pr.get("canonical_p0") or [])
        pred_ver[(m, tid, "P0")] = p0_s
        for aname, aobj in pr["arms"].items():
            pred_ver[(m, tid, aname)] = set(aobj.get("p1") or [])

    for tid in sorted(batch_tids):
        m_ref = "deepseek-flash" if ("deepseek-flash", tid) in s1_tdir_by_mt else "glm-5-3-flash"
        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_by_tid.get(tid, ""),
            workspace_dir=s1_tdir_by_mt[(m_ref, tid)] / "workspace",
            cache_dir=train_source_index_cache_dir,
        )
        for m in models:
            if (m, tid) not in paired_by_mt:
                continue
            pr = paired_by_mt[(m, tid)]
            p0_l = list(pr.get("canonical_p0") or [])
            tmd = (s1_tdir_by_mt[(m, tid)] / "experiment-inputs/task.md").read_text(encoding="utf-8")
            clues = extract_task_clues(tmd)
            d_map = {str(r["test_id"]): r for r in feats_by_mt[(m, tid)]}
            man = man_by_mt.get((m, tid)) or {}
            for aname, aobj in pr["arms"].items():
                v_add = list(aobj.get("valid_add") or [])
                if len(v_add) >= 3 and not aobj.get("fallback_to_p0"):
                    ver_add, _ = verify_candidate_additions(
                        canonical_p0=p0_l,
                        valid_add=v_add,
                        task_clues=clues,
                        d_features_by_id=d_map,
                        displayed_candidate_ids=list(man.get("displayed_candidate_ids") or []),
                        rendered_repo_facts=list(man.get("rendered_repo_facts") or []),
                        source_index=s_idx,
                    )
                    pred_ver[(m, tid, aname)] = (set(p0_l) | set(ver_add)) - set(aobj.get("valid_remove") or [])

    full_train_records: list[dict[str, Any]] = []
    for (m, tid), feat in sorted(inf_by_mt.items()):
        dg = diag_by_mt[(m, tid)]
        is_neg = dg["dataset"] == "train_neg40"
        is_zero = dg["is_zero_target_pos"] == "True"
        g_set: set[str] = set()
        if not is_neg:
            lv = labels_map[tid]
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
        f1_by_arm: dict[str, float] = {}
        neg_clean_by_arm: dict[str, int] = {}
        for a in ("P0", "R", "L", "S", "S+Repo", "S+Repo+CS"):
            ps = pred_ver[(m, tid, a)]
            f1_by_arm[a] = 0.0 if is_neg else _set_prf(ps, g_set)[2]
            neg_clean_by_arm[a] = (1 if len(ps) == 0 else 0) if is_neg else 0
        full_train_records.append({
            "model": m,
            "task_id": tid,
            "repo": feat["repo"],
            "feat": feat,
            "c2_triggered": (dg["c2_triggered"] == "True"),
            "is_neg": is_neg,
            "is_zero_target": is_zero,
            "f1_p0": f1_by_arm["P0"],
            "f1_by_arm": f1_by_arm,
            "neg_clean_p0": neg_clean_by_arm["P0"],
            "neg_clean_by_arm": neg_clean_by_arm,
        })

    t12a_gate = fit_c2_plus_t12a_gate_on_train_fold(
        train_records=full_train_records,
        router_name="R3_DualLayer_v52",
    )

    freeze_doc = {
        "schema": V52_FREEZE_SCHEMA,
        "method_name": "v5.2-HostVerified",
        "frozen_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "fitted_solely_on": "Train-197 (157 train_pos + 40 train_neg across deepseek-flash & glm-5-3-flash; 393 sealed records)",
        "dev_or_test_labels_accessed": False,
        "live_model_calls_made": 0,
        "component_versions": {
            "analyzer_version": ANALYZER_VERSION,
            "feature_rule_version": FEATURE_RULE_VERSION,
            "fact_rule_version": FACT_RULE_VERSION,
            "comparison_rule_version": COMPARISON_RULE_VERSION,
            "heuristics_rule_version": HEURISTICS_RULE_VERSION,
            "constraint_renderer_version": CONSTRAINT_RENDERER_VERSION,
            "v52_state_feature_schema": V52_FEATURE_SCHEMA_VERSION,
            "addition_verifier_version": ADDITION_VERIFIER_VERSION,
            "stage2_prompt_contract": "five-arm-q0-v1-lightweight-delta",
        },
        "train_provenance_sha256": {
            "train_public_features_sha256": sha256_file(train_public_features_jsonl),
            "train_prompt_manifest_sha256": sha256_file(train_prompt_manifest_jsonl),
            "train_t11d_audit_sha256": sha256_file(audit_path),
        },
        "dual_pool_ranker": {
            "pack": ranker_pack,
            "l2": ranker_l2,
            "width_k": width_k,
            "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
            "add_model": _serialize_logistic_model(ranker.add_model),
            "review_model": _serialize_logistic_model(ranker.review_model),
        },
        "c2_entry_gate": {
            "budget": c2_budget,
            "base_unified_threshold": base_thr,
            "thr_empty": thr_empty,
            "thr_add": thr_add,
            "thr_review": thr_review,
            "ref_empty": base_gate.ref_empty,
            "ref_add": base_gate.ref_add,
            "ref_review": base_gate.ref_review,
        },
        "v52_tri_state_gate": {
            "gate_type": "G_C2_Plus_T12a",
            "empty_auth_threshold": t12a_gate.empty_auth_threshold,
            "single_guard_threshold": t12a_gate.single_guard_threshold,
            "enable_p2_nonempty_rescue": t12a_gate.enable_p2_nonempty_rescue,
            "enable_1b_bugfix_rescue": t12a_gate.enable_1b_bugfix_rescue,
        },
        "v52_evidence_router": {
            "router_name": "R3_DualLayer_v52",
            "question_policy": "Q0",
        },
        "t12c_addition_verifier": {
            "enabled_for_arm_E": True,
            "enabled_for_arm_B": False,
            "batch_threshold": 3,
            "same_file_cluster_min": 3,
            "min_batch_necessity_score": 1.0,
            "suppress_redundant_same_file_cluster": True,
        },
        "stage2_runtime_budget": {
            "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
            "reminder_tokens": list(REMINDER_TOKENS_S2),
            "timeout_seconds": TIMEOUT_SECONDS_S2,
        },
    }
    write_json(output_freeze_json, freeze_doc)
    return freeze_doc


def _extract_unseen_task_static_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    """Parallel zero-oracle static extractor for one `(model, task_id)` on an unseen split (`Dev / Test`)."""
    model, tid, dataset_name, task_dir_str, base_sha, raw_candidates, triage_p0, cache_dir_str = args_tuple
    tdir = Path(task_dir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    task_md_sha = sha256_file(tmd_path)
    parsed_md = parse_public_task_markdown(task_md)
    has_inlined_issue = len(parsed_md["inlined_issues"]) > 0

    # Re-verify canonical P0 strictly from read-only base workspace
    res_id = id_res.resolve_test_identity_list(ws, list(raw_candidates)) if raw_candidates else {"canonical_p0": [], "counts": {}}
    canonical_p0 = list(res_id["canonical_p0"])
    if triage_p0 is not None and sorted(canonical_p0) != sorted(triage_p0):
        raise RuntimeError(f"Canonical P0 drift on {model}/{tid}: resolver={canonical_p0} vs triage={triage_p0}")
    p0_sha = hashlib.sha256(
        json.dumps(canonical_p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=canonical_p0)
    d_rows, d_refs = extract_d_layer_structural_features(
        index=idx,
        bundle=bundle,
        task_markdown=task_md,
        canonical_p0=canonical_p0,
        model_profile=model,
    )
    cand_ids = [
        str(r["test_id"])
        for r in sorted(d_rows, key=lambda x: (int(x["raw_deep_rank"]), str(x["test_id"])))
    ]
    sf_rows, sf_refs = extract_task_structural_facts(
        workspace_dir=ws,
        model_profile=model,
        task_id=tid,
        base_sha=base_sha,
        candidate_test_ids=cand_ids,
    )
    return {
        "model": model,
        "task_id": tid,
        "dataset": dataset_name,
        "task_dir": task_dir_str,
        "base_sha": base_sha,
        "task_md_sha256": task_md_sha,
        "tree_sha256": idx.tree_sha256,
        "has_inlined_issue": has_inlined_issue,
        "raw_candidates": list(raw_candidates),
        "canonical_p0": canonical_p0,
        "p0_sha256": p0_sha,
        "identity_counts": dict(res_id.get("counts") or {}),
        "d_rows": d_rows,
        "d_refs": d_refs,
        "sf_rows": sf_rows,
        "sf_refs": sf_refs,
    }


def _render_unseen_task_q0_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    """Render `8 KiB` `k=8` `selected_candidates`, `T9a.2` comparisons/heuristics, `T9b.2` `Q0` 5-arm blocks, and `v52` state features."""
    (
        rec,
        ordered_ids,
        sf_by_id,
        refs_by_id,
        cache_dir_str,
        width_k,
    ) = args_tuple

    model = rec["model"]
    tid = rec["task_id"]
    tdir = Path(rec["task_dir"])
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    p0 = rec["canonical_p0"]
    cdir = Path(cache_dir_str) if cache_dir_str else None

    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)

    lpair = render_location_pair(
        index=idx,
        bundle=bundle,
        canonical_p0=p0,
        max_groups=width_k,
        max_bytes=DEFAULT_TOTAL_MAX_BYTES,
        ordered_candidate_ids=ordered_ids,
    )
    if lpair.audit_errors:
        raise RuntimeError(f"Location/relation audit errors for {model}/{tid}: {lpair.audit_errors}")

    sel_rec = {
        "model": model,
        "task_id": tid,
        "base_sha": rec["base_sha"],
        "tree_sha256": idx.tree_sha256,
        "task_md_sha256": rec["task_md_sha256"],
        "p0_sha256": rec["p0_sha256"],
        "ranker": "B0",
        "k": width_k,
        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
        "requested_candidate_ids": list(ordered_ids),
        "displayed_candidate_ids": list(lpair.displayed_candidate_ids),
        "locations": list(lpair.locations),
        "locations_sha256": lpair.locations_sha256,
        "relations_sha256": lpair.relations_sha256,
        "l_bytes": int(lpair.l_bytes),
        "s_bytes": int(lpair.s_bytes),
    }

    disp_ids = list(lpair.displayed_candidate_ids)
    cmp_b = build_task_candidate_comparisons(
        model=model,
        task_id=tid,
        base_sha=rec["base_sha"],
        displayed_candidate_ids=disp_ids,
        facts_by_test_id=sf_by_id,
        fact_refs_by_id=refs_by_id,
    )
    heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
    val_errs = validate_comparison_and_heuristics(
        comparison_bundle=cmp_b,
        heuristics_bundle=heur_b,
        displayed_count=len(disp_ids),
        expected_base_sha=rec["base_sha"],
        fact_refs_by_id=refs_by_id,
        expected_model=model,
        expected_task_id=tid,
        displayed_candidate_ids=disp_ids,
    )
    if val_errs:
        raise RuntimeError(f"T9a.2 comparison/heuristics validation failed on {model}/{tid}: {val_errs[:5]}")
    cmp_bundle = {
        **cmp_b,
        "ranker": "B0",
        "k": width_k,
        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
        "locations_sha256": lpair.locations_sha256,
    }
    heur_bundle = {
        **heur_b,
        "ranker": "B0",
        "k": width_k,
        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
        "locations_sha256": lpair.locations_sha256,
    }

    five_res = render_five_arm_evidence_blocks(
        model=model,
        task_id=tid,
        ranker="B0",
        k=width_k,
        locations=list(lpair.locations),
        base_relations=list(lpair.relations),
        comparison_bundle=cmp_bundle,
        heuristics_bundle=heur_bundle,
        fact_refs_by_id=refs_by_id,
        total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
        base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
        max_questions=DEFAULT_MAX_QUESTIONS,
    )
    if five_res.audit_errors:
        raise RuntimeError(f"T9b.2 five-arm render audit failed on {model}/{tid}: {five_res.audit_errors[:5]}")
    vis_a = five_res.visible_span_audit or {}
    if not vis_a.get("passed", True) or any(
        int(vis_a.get(k) or 0) != 0
        for k in (
            "missing_necessary_span_errors",
            "wrong_side_pairing_errors",
            "oob_candidate_errors",
            "cross_file_path_missing_errors",
        )
    ):
        raise RuntimeError(f"T9b.2 visible-span audit failed on {model}/{tid}: {vis_a}")

    man_rec = {
        "renderer_version": CONSTRAINT_RENDERER_VERSION,
        "model": model,
        "task_id": tid,
        "ranker": "B0",
        "k": width_k,
        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
        "base_s_max_bytes": DEFAULT_BASE_S_MAX_BYTES,
        "base_sha": rec["base_sha"],
        "tree_sha256": idx.tree_sha256,
        "task_md_sha256": rec["task_md_sha256"],
        "p0_sha256": rec["p0_sha256"],
        "locations_sha256": five_res.locations_sha256,
        "base_relations_sha256": five_res.base_relations_sha256,
        "displayed_candidate_ids": list(lpair.displayed_candidate_ids),
        "arm_bytes": five_res.arm_bytes,
        "arm_sha256": five_res.arm_sha256,
        "section_offsets": five_res.section_offsets,
        "rendered_repo_facts": five_res.rendered_repo_facts,
        "rendered_cs_questions": five_res.rendered_cs_questions,
        "audit_errors": five_res.audit_errors,
    }
    arms_rec = {
        "model": model,
        "task_id": tid,
        "ranker": "B0",
        "k": width_k,
        "arm_texts": five_res.arm_texts,
        "arm_sha256": five_res.arm_sha256,
    }

    s1_aj = tdir / "output/agent.jsonl"
    s_idx_dict = {
        "tree_sha256": idx.tree_sha256,
        "file_hashes": idx.file_hashes,
        "prod_by_leaf_lower": idx.prod_by_leaf_lower,
        "fixtures_by_name": idx.fixtures_by_name,
        "test_files": idx.test_files,
        "conftest_files": idx.conftest_files,
        "all_tests": idx.all_tests,
        "tests_by_called_leaf_lower": idx.tests_by_called_leaf_lower,
    }
    inf_feat = extract_single_task_inference_features(
        model=model,
        task_id=tid,
        task_markdown=task_md,
        canonical_p0=p0,
        d_feature_rows=rec["d_rows"],
        displayed_candidate_ids=list(lpair.displayed_candidate_ids),
        manifest_row=man_rec,
        source_index=s_idx_dict,
        stage1_agent_jsonl_path=(s1_aj if s1_aj.is_file() else None),
    )

    return {
        "model": model,
        "task_id": tid,
        "selected_rec": sel_rec,
        "cmp_bundle": cmp_bundle,
        "heur_bundle": heur_bundle,
        "manifest_rec": man_rec,
        "arms_rec": arms_rec,
        "inf_feat": inf_feat,
    }


def _audit_inference_feature_rows(rows: list[dict[str, Any]]) -> None:
    if not rows:
        raise ValueError("Empty inference feature table")
    cols = list(rows[0].keys())
    allowed_meta = {"schema_version", "model", "task_id", "repo"}
    for c in cols:
        if c in allowed_meta:
            continue
        low = c.lower()
        if c in FORBIDDEN_EXACT_COLUMNS or any(sub in low for sub in FORBIDDEN_COLUMN_SUBSTRINGS) or any(
            k in low for k in ("gold", "dataset", "split", "is_neg", "c2_trig", "pilot", "hist")
        ):
            raise RuntimeError(f"Forbidden leakage column detected in Phase 3 inference features: {c!r}")
    for r in rows:
        for c, val in r.items():
            s = str(val).strip()
            if s == "" or s.lower() in ("nan", "none", "null"):
                raise RuntimeError(f"Missing/NaN cell in Phase 3 inference features: ({r.get('model')}, {r.get('task_id')}, {c})")


def prepare_v52_phase3_split_preflight(
    *,
    freeze_json: Path,
    eval_stage1_root: Path,
    split_subdirs: tuple[tuple[str, str], ...],
    models: tuple[str, ...] = ("deepseek-flash", "glm-5-3-flash"),
    output_dir: Path,
    split_label: str = "dev63_historical_fixed_set",
    workers: int = 8,
    seed: str = "v52-phase3-abe-order-20261222",
) -> dict[str, Any]:
    """Prepare complete zero-label, zero-live-call Phase 3 `A / B / E` materials, hashes, and budget table."""
    if not freeze_json.is_file():
        raise FileNotFoundError(f"Missing frozen v5.2 parameters: {freeze_json}")
    freeze = read_json(freeze_json)
    if freeze.get("schema") != V52_FREEZE_SCHEMA:
        raise RuntimeError(f"Invalid freeze schema: {freeze.get('schema')!r}")
    freeze_sha = sha256_file(freeze_json)

    ranker = _deserialize_dual_pool_ranker(freeze["dual_pool_ranker"])
    width_k = int(freeze["dual_pool_ranker"]["width_k"])
    c2_cfg = freeze["c2_entry_gate"]
    t12a_cfg = freeze["v52_tri_state_gate"]
    v52_gate = CalibratedC2PlusT12aGate(
        empty_auth_threshold=float(t12a_cfg["empty_auth_threshold"]),
        single_guard_threshold=float(t12a_cfg["single_guard_threshold"]),
        enable_p2_nonempty_rescue=bool(t12a_cfg["enable_p2_nonempty_rescue"]),
        enable_1b_bugfix_rescue=bool(t12a_cfg["enable_1b_bugfix_rescue"]),
    )
    router_name = str(freeze["v52_evidence_router"]["router_name"])

    output_dir.mkdir(parents=True, exist_ok=True)
    cache_dir = output_dir / "source-index-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    # 1. Discover & verify sealed Stage-1 targets strictly read-only (ZERO evaluation.json / gold labels!)
    jobs_step1: list[tuple[Any, ...]] = []
    for m in models:
        spec = resolve_model_profile(m)
        for sub_dir, dset_name in split_subdirs:
            s1_dir = eval_stage1_root / spec.profile_name / sub_dir
            plan = read_json(s1_dir / "plan.json")
            comp = read_json(s1_dir / "completion.json")
            if comp.get("status") != "COMPLETE":
                raise RuntimeError(f"Stage-1 batch not COMPLETE: {s1_dir}")
            triage_f = s1_dir / "v5-r2-p0-triage.json"
            if not triage_f.is_file():
                triage_f = s1_dir / "v5-p0-triage.json"
            triage_doc = read_json(triage_f)
            triage_by_tid = {
                str(it["task_id"]): it
                for it in (triage_doc.get("items") or triage_doc.get("tasks") or [])
            }
            for tgt in sorted(plan.get("targets") or [], key=lambda x: str(x["task_id"])):
                tid = str(tgt["task_id"])
                tr = triage_by_tid.get(tid)
                if tr is None or not tr.get("p0_sealed") or tr.get("stage1_state") != "DETECT_SEALED":
                    raise RuntimeError(f"Unsealed Stage-1 P0 on {m}/{sub_dir}/{tid}")
                jobs_step1.append((
                    spec.profile_name,
                    tid,
                    dset_name,
                    str(tgt["task_dir"]),
                    str(tgt.get("base_sha") or ""),
                    list(tr.get("a_raw") or []),
                    list(tr.get("p0") or []),
                    str(cache_dir),
                ))

    if workers > 1 and len(jobs_step1) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs_step1))) as pool:
            step1_results = list(pool.map(_extract_unseen_task_static_worker, jobs_step1))
    else:
        step1_results = [_extract_unseen_task_static_worker(j) for j in jobs_step1]

    # Write pure-public static caches (`seals`, `public-features.jsonl`, `structural-facts.jsonl`, `fact-refs.jsonl`)
    pub_dir = output_dir / "public-static"
    pub_dir.mkdir(parents=True, exist_ok=True)
    feat_f = pub_dir / "public-features.jsonl"
    sf_f = pub_dir / "structural-facts.jsonl"
    fref_f = pub_dir / "fact-refs.jsonl"

    seals_by_m: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sf_by_mt_id: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    refs_by_id: dict[str, dict[str, Any]] = {}

    with feat_f.open("w", encoding="utf-8") as ff, sf_f.open("w", encoding="utf-8") as fsf, fref_f.open("w", encoding="utf-8") as ffr:
        for res in step1_results:
            m, tid = res["model"], res["task_id"]
            seals_by_m[m].append({
                "task_id": tid,
                "dataset": res["dataset"],
                "model_profile": m,
                "sealed": True,
                "has_inlined_issue": res["has_inlined_issue"],
                "base_sha": res["base_sha"],
                "task_md_sha256": res["task_md_sha256"],
                "tree_sha256": res["tree_sha256"],
                "raw_candidates": res["raw_candidates"],
                "canonical_p0": res["canonical_p0"],
                "p0_sha256": res["p0_sha256"],
                "identity_counts": res["identity_counts"],
            })
            for r in res["d_rows"]:
                ff.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
            for r in res["sf_rows"]:
                fsf.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
                sf_by_mt_id[(m, tid)][str(r["test_id"])] = r
            for ref in res["sf_refs"]:
                ffr.write(json.dumps(ref, ensure_ascii=False, sort_keys=True) + "\n")
                refs_by_id[str(ref["ref_id"])] = ref

    for m, s_rows in seals_by_m.items():
        s_path = pub_dir / f"native-seals-{m}.jsonl"
        with s_path.open("w", encoding="utf-8") as fh:
            for sr in sorted(s_rows, key=lambda x: x["task_id"]):
                fh.write(json.dumps(sr, ensure_ascii=False, sort_keys=True) + "\n")

    # 2. Score D-pool with frozen DualPoolRanker(B0, l2=50.0), evaluate frozen C2, and render Q0 blocks
    c2_decision_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    jobs_step2: list[tuple[Any, ...]] = []
    step1_by_mt: dict[tuple[str, str], dict[str, Any]] = {}

    for res in step1_results:
        m, tid = res["model"], res["task_id"]
        step1_by_mt[(m, tid)] = res
        d_rows = res["d_rows"]
        add_s, rev_s = ranker.score_task_rows(d_rows)
        mixed = mix_ranked_candidates(task_rows=d_rows, add_scores=add_s, review_scores=rev_s, k=width_k)
        ordered_ids = [str(r["test_id"]) for r in mixed]
        jobs_step2.append((
            res,
            ordered_ids,
            sf_by_mt_id[(m, tid)],
            refs_by_id,
            str(cache_dir),
            width_k,
        ))

    if workers > 1 and len(jobs_step2) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs_step2))) as pool:
            step2_results = list(pool.map(_render_unseen_task_q0_worker, jobs_step2))
    else:
        step2_results = [_render_unseen_task_q0_worker(j) for j in jobs_step2]

    man_path = pub_dir / "prompt-manifest.jsonl"
    arms_path = pub_dir / "arms-text.jsonl"
    inf_rows: list[dict[str, Any]] = []
    step2_by_mt: dict[tuple[str, str], dict[str, Any]] = {}

    with man_path.open("w", encoding="utf-8") as fm, arms_path.open("w", encoding="utf-8") as fa:
        for r2 in sorted(step2_results, key=lambda x: (x["model"], x["task_id"])):
            m, tid = r2["model"], r2["task_id"]
            step2_by_mt[(m, tid)] = r2
            fm.write(json.dumps(r2["manifest_rec"], ensure_ascii=False, sort_keys=True) + "\n")
            fa.write(json.dumps(r2["arms_rec"], ensure_ascii=False, sort_keys=True) + "\n")
            inf_rows.append(r2["inf_feat"])

            # Evaluate frozen C2 on actual rendered 8 KiB displayed_candidate_ids!
            s1 = step1_by_mt[(m, tid)]
            d_by_id = {str(x["test_id"]): x for x in s1["d_rows"]}
            add_s, rev_s = ranker.score_task_rows(s1["d_rows"])
            disp_ids = r2["manifest_rec"]["displayed_candidate_ids"]
            disp_rows = [d_by_id[cid] for cid in disp_ids if cid in d_by_id]
            g_rec = compute_task_gate_raw_scores(
                displayed_rows=disp_rows,
                p0_is_empty=(len(s1["canonical_p0"]) == 0),
                add_scores=add_s,
                review_scores=rev_s,
            )
            c2_decision_by_mt[(m, tid)] = _eval_task_with_entry_thresholds(
                gate_rec=g_rec,
                ref_empty=list(c2_cfg["ref_empty"]),
                ref_add=list(c2_cfg["ref_add"]),
                ref_review=list(c2_cfg["ref_review"]),
                thr_empty=float(c2_cfg["thr_empty"]),
                thr_add=float(c2_cfg["thr_add"]),
                thr_review=float(c2_cfg["thr_review"]),
            )

    _audit_inference_feature_rows(inf_rows)
    inf_csv = pub_dir / "v52-inference-features.csv"
    with inf_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(inf_rows[0].keys()))
        w.writeheader()
        w.writerows(inf_rows)

    # 3. Apply frozen v5.2-HostVerified gate + router, export sanitized gate CSV, and assemble B & E prompts
    gate_rows: list[dict[str, str]] = []
    decisions_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for r2 in sorted(step2_results, key=lambda x: (x["model"], x["task_id"])):
        m, tid = r2["model"], r2["task_id"]
        feat = r2["inf_feat"]
        s1 = step1_by_mt[(m, tid)]
        c2_trig = bool(c2_decision_by_mt[(m, tid)]["triggered"])
        routed_arm = select_evidence_arm(router_name, feat)
        wake = v52_gate.should_wake(feat, c2_trig) and (routed_arm != "P0")
        eff_arm = routed_arm if wake else "P0"
        decisions_by_mt[(m, tid)] = {
            "c2_triggered": c2_trig,
            "triggered": wake,
            "routed_arm": eff_arm,
        }
        gate_rows.append({
            "model": m,
            "task_id": tid,
            "triggered": "True" if wake else "False",
            "routed_arm": eff_arm,
        })

    gate_csv = pub_dir / "sanitized-v52-eval-gate.csv"
    with gate_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["model", "task_id", "triggered", "routed_arm"])
        w.writeheader()
        w.writerows(gate_rows)

    rng = random.Random(seed)
    models_summary: dict[str, Any] = {}
    total_runs_mode1 = 0
    total_usd_mode1 = 0.0
    total_runs_mode2 = 0
    total_usd_mode2 = 0.0

    for m in models:
        m_mat = output_dir / "materials" / m
        m_mat.mkdir(parents=True, exist_ok=True)
        plan_items: list[dict[str, Any]] = []
        hash_rows: list[dict[str, Any]] = []
        pos_triggered_ids: list[str] = []
        neg_triggered_ids: list[str] = []

        strat_counts: dict[str, Counter[str]] = defaultdict(Counter)
        total_pos = total_neg = 0
        pos_with_issue = pos_with_issue_trig = pos_no_issue = pos_no_issue_trig = 0

        for (mm, tid), s1 in sorted(step1_by_mt.items()):
            if mm != m:
                continue
            r2 = step2_by_mt[(mm, tid)]
            feat = r2["inf_feat"]
            dec = decisions_by_mt[(mm, tid)]
            is_neg = "neg" in s1["dataset"].lower()
            has_iss = bool(s1["has_inlined_issue"])
            if is_neg:
                total_neg += 1
            else:
                total_pos += 1
                if has_iss:
                    pos_with_issue += 1
                else:
                    pos_no_issue += 1

            p0_state = "empty" if len(s1["canonical_p0"]) == 0 else ("single" if len(s1["canonical_p0"]) == 1 else "multi")
            strat_counts["all_by_r1"][str(feat["route1_completeness"])] += 1
            strat_counts["all_by_r2"][str(feat["route2_infer_primary"])] += 1
            strat_counts["all_by_p0_state"][p0_state] += 1

            if not dec["triggered"]:
                strat_counts["routed_arm"]["P0"] += 1
                continue

            routed_arm = str(dec["routed_arm"])
            strat_counts["routed_arm"][routed_arm] += 1
            strat_counts["triggered_by_r1"][str(feat["route1_completeness"])] += 1
            strat_counts["triggered_by_r2"][str(feat["route2_infer_primary"])] += 1
            strat_counts["triggered_by_p0_state"][p0_state] += 1

            if is_neg:
                neg_triggered_ids.append(tid)
            else:
                pos_triggered_ids.append(tid)
                if has_iss:
                    pos_with_issue_trig += 1
                else:
                    pos_no_issue_trig += 1

            tdir = Path(s1["task_dir"])
            task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
            p0 = s1["canonical_p0"]
            man = r2["manifest_rec"]
            atxts = r2["arms_rec"]["arm_texts"]

            # Render Arm B (`Same-Trigger Free Review`, arm="R") & Arm E (`v5.2-HostVerified`, arm=routed_arm)
            ptxt_b, poff_b = render_stage2_five_arm_prompt_with_offsets(
                arm="R",
                task_markdown=task_md,
                canonical_p0=p0,
                evidence_block="",
                section_offsets=None,
            )
            ptxt_e, poff_e = render_stage2_five_arm_prompt_with_offsets(
                arm=routed_arm,
                task_markdown=task_md,
                canonical_p0=p0,
                evidence_block=atxts[routed_arm],
                section_offsets=(man.get("section_offsets") or {}).get(routed_arm),
            )

            pf_b = m_mat / "arm_B/tasks" / tid / "prompt.txt"
            pf_e = m_mat / "arm_E/tasks" / tid / "prompt.txt"
            pf_b.parent.mkdir(parents=True, exist_ok=True)
            pf_e.parent.mkdir(parents=True, exist_ok=True)
            pf_b.write_text(ptxt_b, encoding="utf-8")
            pf_e.write_text(ptxt_e, encoding="utf-8")

            # Post-assembly visible-span & byte-offset audit on Arm E
            pb_e = pf_e.read_bytes()
            if len(pb_e) != int(poff_e["total_bytes"]) or sha256_file(pf_e) != poff_e["full_prompt_sha256"]:
                raise RuntimeError(f"Arm E prompt byte/hash mismatch on {m}/{tid}")
            if len(pf_b.read_bytes()) != int(poff_b["total_bytes"]) or sha256_file(pf_b) != poff_b["full_prompt_sha256"]:
                raise RuntimeError(f"Arm B prompt byte/hash mismatch on {m}/{tid}")
            if routed_arm == "S+Repo+CS":
                ev_slice = pb_e[int(poff_e["evidence_start_byte"]) : int(poff_e["evidence_end_byte"])]
                if ev_slice.startswith(b"\n"):
                    ev_slice = ev_slice[1:]
                vis_chk = audit_visible_spans_from_utf8_bytes(
                    s_repo_cs_bytes=ev_slice,
                    displayed_candidate_ids=list(man["displayed_candidate_ids"]),
                    locations=list(r2["selected_rec"]["locations"]),
                    rendered_repo_facts=list(man["rendered_repo_facts"]),
                    rendered_cs_questions=list(man["rendered_cs_questions"]),
                    fact_refs_by_id=refs_by_id,
                )
                if not vis_chk["passed"]:
                    raise RuntimeError(f"Post-assembly Arm E visible-span failure on {m}/{tid}: {vis_chk['error_messages']}")

            order = list(PHASE3_ARMS)
            rng.shuffle(order)

            for arm_code, r_src, poff in (("B", "R", poff_b), ("E", routed_arm, poff_e)):
                hash_rows.append({
                    "model_profile": m,
                    "task_id": tid,
                    "dataset": s1["dataset"],
                    "has_inlined_issue": has_iss,
                    "arm": arm_code,
                    "source_evidence_arm": r_src,
                    "prompt_bytes": int(poff["total_bytes"]),
                    "prompt_sha256": poff["full_prompt_sha256"],
                    "p0_sha256": s1["p0_sha256"],
                })

            plan_items.append({
                "task_id": tid,
                "dataset": s1["dataset"],
                "is_negative_split": is_neg,
                "has_inlined_issue": has_iss,
                "stage1_task_dir": s1["task_dir"],
                "base_sha": s1["base_sha"],
                "task_md_sha256": s1["task_md_sha256"],
                "tree_sha256": s1["tree_sha256"],
                "p0_sha256": s1["p0_sha256"],
                "canonical_p0": p0,
                "c2_triggered": bool(dec["c2_triggered"]),
                "routed_evidence_arm": routed_arm,
                "displayed_candidate_ids": list(man["displayed_candidate_ids"]),
                "rendered_repo_facts": list(man["rendered_repo_facts"]),
                "locations_sha256": str(man["locations_sha256"]),
                "arm_execution_order": order,
                "prompt_sha256_by_arm": {
                    "B": poff_b["full_prompt_sha256"],
                    "E": poff_e["full_prompt_sha256"],
                },
                "prompt_bytes_by_arm": {
                    "B": int(poff_b["total_bytes"]),
                    "E": int(poff_e["total_bytes"]),
                },
                "prompt_offsets_by_arm": {
                    "B": poff_b,
                    "E": poff_e,
                },
            })

        hashes_csv = m_mat / "canonical-prompt-hashes.csv"
        if hash_rows:
            with hashes_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(hash_rows[0].keys()))
                w.writeheader()
                w.writerows(hash_rows)
        else:
            hashes_csv.write_text("", encoding="utf-8")

        all_trig_ids = sorted([*pos_triggered_ids, *neg_triggered_ids])
        ids_path = m_mat / "pilot-ids.json"
        pos_ids_path = m_mat / "pilot-ids-pos-only.json"
        neg_ids_path = m_mat / "pilot-ids-neg-only.json"
        write_json(ids_path, all_trig_ids)
        write_json(pos_ids_path, sorted(pos_triggered_ids))
        write_json(neg_ids_path, sorted(neg_triggered_ids))

        # Cost & physical run accounting for Mode 1 (`Pos: B+E, Neg: E-only`) vs Mode 2 (`Pos: B+E, Neg: B+E`)
        n_pos_t = len(pos_triggered_ids)
        n_neg_t = len(neg_triggered_ids)
        runs_m1 = 2 * n_pos_t + 1 * n_neg_t
        runs_m2 = 2 * (n_pos_t + n_neg_t)
        rates = REFERENCE_USD_PER_RUN[m]
        usd_m1 = round(n_pos_t * (rates["B"] + rates["E"]) + n_neg_t * rates["E"], 4)
        usd_m2 = round((n_pos_t + n_neg_t) * (rates["B"] + rates["E"]), 4)
        total_runs_mode1 += runs_m1
        total_usd_mode1 += usd_m1
        total_runs_mode2 += runs_m2
        total_usd_mode2 += usd_m2

        plan_doc = {
            "schema": V52_PHASE3_PLAN_SCHEMA,
            "evidence_mode": V52_PHASE3_EVIDENCE_MODE,
            "split_label": split_label,
            "historical_usage_disclosure": (
                "Dev-63 (Active Dev-33 + Negative Dev-30) was previously evaluated in historical v2.4 / v4 / v5 "
                "experiments and is strictly reported as a Historical Fixed-Set Re-evaluation; zero Dev-63 labels "
                "were accessed during v5.2 Phase 0-3 design, parameter fitting, or preflight."
            ),
            "created_at": now_utc(),
            "live_model_calls_made": 0,
            "model_profile": m,
            "code_commit": _get_git_head_sha(),
            "freeze_json_path": str(freeze_json),
            "freeze_json_sha256": freeze_sha,
            "sanitized_gate_csv_sha256": sha256_file(gate_csv),
            "public_features_sha256": sha256_file(feat_f),
            "prompt_manifest_sha256": sha256_file(man_path),
            "arms_text_sha256": sha256_file(arms_path),
            "canonical_prompt_hashes_sha256": sha256_file(hashes_csv),
            "stage2_budget": {
                "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
                "reminder_tokens": list(REMINDER_TOKENS_S2),
                "timeout_seconds": TIMEOUT_SECONDS_S2,
            },
            "arms": list(PHASE3_ARMS),
            "total_split_tasks": total_pos + total_neg,
            "triggered_task_count": len(plan_items),
            "triggered_positive_tasks": n_pos_t,
            "triggered_negative_tasks": n_neg_t,
            "planned_physical_runs_mode1_neg_E_only": runs_m1,
            "planned_physical_runs_mode2_full_BE": runs_m2,
            "items": plan_items,
        }
        plan_f = m_mat / "v52-phase3-plan.json"
        write_json(plan_f, plan_doc)

        # Fail-closed dry-run preflight check (`authorize_live=False`, `0` model calls!)
        dry_m1 = preflight_v52_phase3_abe(
            plan_path=plan_f,
            pilot_ids_path=ids_path,
            model_profile=m,
            max_runs=max(1, runs_m1),
            neg_arms=("E",),
            expected_plan_sha256=sha256_file(plan_f),
            expected_pilot_ids_sha256=sha256_file(ids_path),
        )

        models_summary[m] = {
            "total_tasks": total_pos + total_neg,
            "pos_tasks_total": total_pos,
            "neg_tasks_total": total_neg,
            "triggered_total": len(plan_items),
            "trigger_rate_all_pct": round(100.0 * len(plan_items) / max(1, total_pos + total_neg), 2),
            "triggered_pos": n_pos_t,
            "trigger_rate_pos_pct": round(100.0 * n_pos_t / max(1, total_pos), 2),
            "triggered_neg": n_neg_t,
            "trigger_rate_neg_pct": round(100.0 * n_neg_t / max(1, total_neg), 2),
            "pos_inlined_issue_stratification": {
                "with_inlined_issue_triggered": f"{pos_with_issue_trig}/{pos_with_issue}",
                "without_inlined_issue_triggered": f"{pos_no_issue_trig}/{pos_no_issue}",
            },
            "routed_arm_distribution": dict(strat_counts["routed_arm"]),
            "triggered_by_route1": dict(strat_counts["triggered_by_r1"]),
            "triggered_by_route2_infer": dict(strat_counts["triggered_by_r2"]),
            "triggered_by_p0_state": dict(strat_counts["triggered_by_p0_state"]),
            "mode1_pos_BE_neg_E_only": {
                "physical_runs": runs_m1,
                "est_usd_reference": usd_m1,
            },
            "mode2_all_triggered_BE": {
                "physical_runs": runs_m2,
                "est_usd_reference": usd_m2,
            },
            "plan_path": str(plan_f),
            "plan_sha256": sha256_file(plan_f),
            "pilot_ids_path": str(ids_path),
            "pilot_ids_sha256": sha256_file(ids_path),
            "canonical_prompt_hashes_sha256": plan_doc["canonical_prompt_hashes_sha256"],
            "dry_run_status": dry_m1["status"],
        }

    preflight_manifest = {
        "schema": "v52-phase3-preflight-manifest-v1",
        "created_at": now_utc(),
        "split_label": split_label,
        "method_name": "v5.2-HostVerified",
        "code_commit": _get_git_head_sha(),
        "freeze_json_path": str(freeze_json),
        "freeze_json_sha256": freeze_sha,
        "sanitized_gate_csv_path": str(gate_csv),
        "sanitized_gate_csv_sha256": sha256_file(gate_csv),
        "stage1_p0_reused_zero_calls": True,
        "dev_or_test_labels_accessed": False,
        "live_model_calls_made": 0,
        "models": models_summary,
        "totals": {
            "mode1_pos_BE_neg_E_only": {
                "total_physical_runs": total_runs_mode1,
                "total_est_usd_reference": round(total_usd_mode1, 4),
            },
            "mode2_all_triggered_BE": {
                "total_physical_runs": total_runs_mode2,
                "total_est_usd_reference": round(total_usd_mode2, 4),
            },
        },
    }
    write_json(output_dir / "preflight-manifest.json", preflight_manifest)
    return preflight_manifest


def preflight_v52_phase3_abe(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    max_runs: int,
    neg_arms: tuple[str, ...] = ("E",),
    max_parallel: int = 4,
    slot_base: int = 10,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    require_credentials: bool = False,
) -> dict[str, Any]:
    """Fail-closed preflight for Phase 3 `A / B / E` execution."""
    if not _is_strict_int(max_runs) or max_runs <= 0:
        raise ValueError(f"max_runs must be a positive integer, got {max_runs!r}")
    if not set(neg_arms).issubset(set(PHASE3_ARMS)) or "E" not in neg_arms:
        raise ValueError(f"neg_arms must be a subset of {PHASE3_ARMS} containing 'E', got {neg_arms!r}")
    _validate_slot_range(slot_base, max_parallel)

    actual_plan_sha = sha256_file(plan_path)
    if expected_plan_sha256 and actual_plan_sha != expected_plan_sha256:
        raise RuntimeError(f"Plan SHA-256 mismatch: expected {expected_plan_sha256}, got {actual_plan_sha}")
    actual_ids_sha = sha256_file(pilot_ids_path)
    if expected_pilot_ids_sha256 and actual_ids_sha != expected_pilot_ids_sha256:
        raise RuntimeError(f"Pilot IDs SHA-256 mismatch: expected {expected_pilot_ids_sha256}, got {actual_ids_sha}")

    spec = resolve_model_profile(model_profile)
    plan = read_json(plan_path)
    if plan.get("schema") != V52_PHASE3_PLAN_SCHEMA or plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(f"Invalid Phase 3 plan schema or model profile in {plan_path}")
    freeze_p = Path(str(plan["freeze_json_path"]))
    if not freeze_p.is_file() or sha256_file(freeze_p) != plan.get("freeze_json_sha256"):
        raise RuntimeError("Frozen v5.2 parameter file missing or SHA-256 tampered")

    if require_credentials:
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file for {spec.profile_name}: {secret}")

    pilot_ids = read_json(pilot_ids_path)
    if not isinstance(pilot_ids, list) or len(pilot_ids) != len(set(pilot_ids)):
        raise ValueError("pilot-ids.json must be a duplicate-free JSON list")

    items_by_tid = {str(it["task_id"]): it for it in (plan.get("items") or [])}
    mat_dir = plan_path.parent
    validated: list[dict[str, Any]] = []
    planned_phys = 0

    for tid in pilot_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Task {tid!r} missing from {plan_path}")
        it = items_by_tid[tid]
        if str(it.get("routed_evidence_arm")) not in ALLOWED_ROUTED_EVIDENCE_ARMS:
            raise RuntimeError(f"Illegal routed_evidence_arm on {tid}: {it.get('routed_evidence_arm')}")
        ws = Path(it["stage1_task_dir"]) / "workspace"
        tmd = Path(it["stage1_task_dir"]) / "experiment-inputs/task.md"
        if not ws.is_dir() or not tmd.is_file() or sha256_file(tmd) != it.get("task_md_sha256"):
            raise RuntimeError(f"Workspace or task.md integrity check failed for {tid}")

        active_arms = [a for a in it["arm_execution_order"] if (not it["is_negative_split"] or a in neg_arms)]
        prompt_paths: dict[str, Path] = {}
        for a in active_arms:
            pf = mat_dir / f"arm_{a}/tasks" / tid / "prompt.txt"
            if not pf.is_file() or sha256_file(pf) != it["prompt_sha256_by_arm"][a]:
                raise RuntimeError(f"Prompt missing or SHA-256 mismatch for ({tid}, arm_{a})")
            prompt_paths[a] = pf
        planned_phys += len(active_arms)
        validated.append({**it, "_active_arms": active_arms, "_prompt_paths": prompt_paths, "_workspace": ws, "_task_md_path": tmd})

    if planned_phys > max_runs:
        raise RuntimeError(f"Budget cap exceeded: planned_physical_runs={planned_phys} > max_runs={max_runs}")

    return {
        "status": "PREFLIGHT_PASS",
        "plan_schema": V52_PHASE3_PLAN_SCHEMA,
        "evidence_mode": V52_PHASE3_EVIDENCE_MODE,
        "model_profile": spec.profile_name,
        "plan_sha256": actual_plan_sha,
        "pilot_ids_sha256": actual_ids_sha,
        "neg_arms": list(neg_arms),
        "pilot_task_count": len(validated),
        "planned_unique_physical_runs": planned_phys,
        "max_runs": max_runs,
        "items": validated,
    }


def execute_v52_phase3_abe(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    output_dir: Path,
    max_runs: int,
    neg_arms: tuple[str, ...] = ("E",),
    max_parallel: int = 4,
    slot_base: int = 10,
    authorize_live: bool = False,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    public_features_jsonl: Path | None = None,
    source_index_cache_dir: Path | None = None,
    executor_fn: ArmExecutorFn | None = None,
) -> dict[str, Any]:
    """Execute (or preflight-only) Phase 3 `B (Same-Trigger R)` and `E (v5.2-HostVerified)` Stage-2 runs."""
    pre = preflight_v52_phase3_abe(
        plan_path=plan_path,
        pilot_ids_path=pilot_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        neg_arms=neg_arms,
        max_parallel=max_parallel,
        slot_base=slot_base,
        expected_plan_sha256=expected_plan_sha256,
        expected_pilot_ids_sha256=expected_pilot_ids_sha256,
        require_credentials=(authorize_live and executor_fn is None),
    )
    if not authorize_live:
        return {
            **{k: v for k, v in pre.items() if k != "items"},
            "dispatched_unique_physical_runs": 0,
            "note": "Preflight passed. Pass --authorize-live-models to dispatch Phase 3 Stage-2 runs.",
        }

    pilot_tids = {it["task_id"] for it in pre["items"]}
    d_feats_by_tid: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    if public_features_jsonl is not None and public_features_jsonl.is_file():
        with public_features_jsonl.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if str(o.get("model_profile")) == pre["model_profile"] and str(o.get("task_id")) in pilot_tids:
                        d_feats_by_tid[str(o["task_id"])][str(o["test_id"])] = o

    with _acquire_runner_lock(output_dir):
        ledger_dir = output_dir / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        runtime_bundle = (
            _prepare_stage2_runtime_bundle(output_dir / "runtime-bundle", model_profile)
            if executor_fn is None
            else {}
        )
        run_fn = executor_fn or _default_container_arm_executor

        slots: queue.Queue[int] = queue.Queue()
        live_slot_count = max(1, max_parallel)
        for s in range(live_slot_count):
            slots.put(slot_base + s)
        state_lock = threading.Lock()
        infra_abort_reason: str | None = None

        def _acquire_slot() -> int:
            while True:
                with state_lock:
                    if infra_abort_reason is not None:
                        raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")
                    if live_slot_count <= 0:
                        raise RuntimeError("All Stage-2 Docker subnet slots were quarantined.")
                try:
                    return slots.get(timeout=0.5)
                except queue.Empty:
                    continue

        def _release_slot(slot: int, *, poisoned: bool) -> None:
            nonlocal live_slot_count, infra_abort_reason
            if not poisoned:
                slots.put(slot)
                return
            with state_lock:
                live_slot_count = max(0, live_slot_count - 1)
                if live_slot_count <= 0 and infra_abort_reason is None:
                    infra_abort_reason = f"all_slots_poisoned_last_slot_{slot}"

        def _run_task(item: dict[str, Any]) -> tuple[str, dict[str, Any], int, int, list[dict[str, str]]]:
            nonlocal infra_abort_reason
            tid = item["task_id"]
            ws: Path = item["_workspace"]
            tmd_path: Path = item["_task_md_path"]
            p0 = list(item["canonical_p0"])
            arms_out: dict[str, Any] = {}
            loc_disp = loc_reused = 0
            loc_pending: list[dict[str, str]] = []

            for arm in item["_active_arms"]:
                fp = {
                    "schema": pre["plan_schema"],
                    "evidence_mode": pre["evidence_mode"],
                    "task_id": tid,
                    "arm": arm,
                    "routed_evidence_arm": ("R" if arm == "B" else item["routed_evidence_arm"]),
                    "model_profile": pre["model_profile"],
                    "plan_sha256": pre["plan_sha256"],
                    "p0_sha256": item["p0_sha256"],
                    "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                    "base_sha": item["base_sha"],
                    "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
                    "timeout_seconds": TIMEOUT_SECONDS_S2,
                }
                lf = ledger_dir / f"{pre['model_profile']}__{tid}__arm_{arm}.json"

                if lf.is_file():
                    ex = read_json(lf)
                    if ex.get("fingerprint") != fp:
                        raise RuntimeError(f"Ledger fingerprint mismatch for ({tid}, arm_{arm}); refusing resume.")
                    st = ex.get("status")
                    if st == "DISPATCHED":
                        rec_p = {
                            **ex,
                            "status": "PENDING_RECONCILIATION",
                            "reconciled_at": now_utc(),
                            "p1": list(p0),
                            "fallback_to_p0": True,
                            "failure_reason": "pending_reconciliation_interrupted_dispatch",
                        }
                        _atomic_write_json(lf, rec_p)
                        arms_out[arm] = rec_p
                        loc_pending.append({"task_id": tid, "arm": arm})
                        continue
                    if st == "PENDING_RECONCILIATION":
                        arms_out[arm] = ex
                        loc_pending.append({"task_id": tid, "arm": arm})
                        continue
                    if st != "COMPLETED":
                        raise RuntimeError(f"Unexpected ledger status {st!r} for ({tid}, arm_{arm})")
                    arms_out[arm] = ex
                    loc_reused += 1
                    continue

                with state_lock:
                    if infra_abort_reason is not None:
                        raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")

                disp_rec = {
                    "status": "DISPATCHED",
                    "fingerprint": fp,
                    "task_id": tid,
                    "arm": arm,
                    "model_profile": pre["model_profile"],
                    "dispatched_at": now_utc(),
                }
                _atomic_write_json(lf, disp_rec)

                try:
                    slot = _acquire_slot()
                except Exception:
                    with contextlib.suppress(OSError):
                        lf.unlink()
                    raise

                slot_poisoned = False
                try:
                    raw_res = run_fn({
                        "task_id": tid,
                        "arm": f"P3_{arm}",
                        "model_profile": model_profile,
                        "prompt_path": str(item["_prompt_paths"][arm]),
                        "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                        "base_workspace": str(ws),
                        "stage1_task_dir": item["stage1_task_dir"],
                        "arm_run_dir": str(output_dir / "runs" / tid / f"arm_{arm}"),
                        "runtime_bundle": runtime_bundle,
                        "slot": slot,
                    })
                    slot_poisoned = bool(raw_res.get("slot_poisoned", False))
                except Exception as exc:
                    raw_res = {
                        "returncode": -1,
                        "raw_response": "",
                        "failure_reason": f"executor_exception:{type(exc).__name__}:{exc}",
                        "cleanup_error": None,
                        "started_at": disp_rec["dispatched_at"],
                        "finished_at": now_utc(),
                        "elapsed_seconds": None,
                        "usage": None,
                    }
                finally:
                    _release_slot(slot, poisoned=slot_poisoned)

                if raw_res.get("pre_dispatch_error"):
                    fail_msg = str(raw_res.get("failure_reason") or "pre_dispatch_infra_error")
                    with state_lock:
                        if infra_abort_reason is None:
                            infra_abort_reason = f"{tid}:{arm}:{fail_msg}"
                    with contextlib.suppress(OSError):
                        lf.unlink()
                    raise RuntimeError(f"Pre-dispatch Docker infrastructure failure on ({tid}, arm_{arm}) [0 model calls]: {fail_msg}")

                loc_disp += 1
                raw_txt = str(raw_res.get("raw_response") or "")
                exec_fail = raw_res.get("failure_reason")
                delta_doc: dict[str, Any] | None = None
                parse_err: str | None = None
                repaired_bs = False
                if not exec_fail:
                    delta_doc, parse_err, repaired_bs = parse_lightweight_delta_with_backslash_guard(raw_txt)

                final_fail = exec_fail or parse_err
                merged_raw = apply_stage2_delta(
                    repo_root=ws,
                    canonical_p0=p0,
                    delta=(None if final_fail else delta_doc),
                )

                p1_final = list(merged_raw["p1"])
                valid_add_final = list(merged_raw["valid_add"])
                t12c_rejected: list[str] = []
                t12c_verdicts_out: list[dict[str, Any]] = []

                # Arm E ONLY applies T12c deterministic method-level static AST necessity guardrail!
                if arm == "E" and not merged_raw["fallback_to_p0"] and len(valid_add_final) >= 3:
                    s_idx = load_cached_source_index_payload(
                        tree_sha256=str(item.get("tree_sha256") or ""),
                        workspace_dir=ws,
                        cache_dir=(source_index_cache_dir or (output_dir / "source-index-cache")),
                    )
                    d_map = d_feats_by_tid.get(tid)
                    if not d_map:
                        idx_obj = build_or_load_source_index(ws, cache_dir=source_index_cache_dir, use_disk_cache=bool(source_index_cache_dir))
                        tmd_txt = tmd_path.read_text(encoding="utf-8")
                        bnd = extract_task_evidence(task_id=tid, task_markdown=tmd_txt, index=idx_obj, canonical_p0=p0)
                        f_rows, _ = extract_d_layer_structural_features(
                            index=idx_obj,
                            bundle=bnd,
                            task_markdown=tmd_txt,
                            canonical_p0=p0,
                            model_profile=pre["model_profile"],
                        )
                        d_map = {str(r["test_id"]): r for r in f_rows}
                    ver_add, v_list = verify_candidate_additions(
                        canonical_p0=p0,
                        valid_add=valid_add_final,
                        task_clues=extract_task_clues(tmd_path.read_text(encoding="utf-8")),
                        d_features_by_id=d_map,
                        displayed_candidate_ids=list(item.get("displayed_candidate_ids") or []),
                        rendered_repo_facts=list(item.get("rendered_repo_facts") or []),
                        source_index=_source_index_to_dict(s_idx),
                    )
                    t12c_rejected = sorted(set(valid_add_final) - set(ver_add))
                    valid_add_final = sorted(ver_add)
                    p1_final = sorted((set(p0) | set(valid_add_final)) - set(merged_raw["valid_remove"]))
                    t12c_verdicts_out = [v.to_dict() for v in v_list]

                done_rec = {
                    "status": "COMPLETED",
                    "fingerprint": fp,
                    "arm": arm,
                    "source_evidence_arm": ("R" if arm == "B" else item["routed_evidence_arm"]),
                    "p1": p1_final,
                    "p1_pre_t12c": merged_raw["p1"],
                    "fallback_to_p0": merged_raw["fallback_to_p0"],
                    "valid_add": valid_add_final,
                    "valid_add_pre_t12c": merged_raw["valid_add"],
                    "t12c_rejected_add": t12c_rejected,
                    "t12c_verdicts": t12c_verdicts_out,
                    "valid_remove": merged_raw["valid_remove"],
                    "dropped_invalid_add": merged_raw["dropped_invalid_add"],
                    "conflict_canceled": merged_raw["conflict_canceled"],
                    "json_backslash_repaired": repaired_bs,
                    "failure_reason": final_fail,
                    "cleanup_error": raw_res.get("cleanup_error"),
                    "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                    "raw_output_sha256": hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(),
                    "notes": (delta_doc or {}).get("notes", ""),
                    "started_at": raw_res.get("started_at"),
                    "finished_at": raw_res.get("finished_at"),
                    "elapsed_seconds": raw_res.get("elapsed_seconds"),
                    "usage": _normalize_usage(raw_res.get("usage")),
                }
                _atomic_write_json(lf, done_rec)
                arms_out[arm] = done_rec

            row = {
                "task_id": tid,
                "dataset": item["dataset"],
                "is_negative_split": item["is_negative_split"],
                "has_inlined_issue": item["has_inlined_issue"],
                "canonical_p0": p0,
                "routed_evidence_arm": item["routed_evidence_arm"],
                "arms": arms_out,
            }
            return tid, row, loc_disp, loc_reused, loc_pending

        disp_tot = reused_tot = 0
        pending_all: list[dict[str, str]] = []
        results_by_tid: dict[str, dict[str, Any]] = {}

        with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as pool:
            futs = [pool.submit(_run_task, it) for it in pre["items"]]
            for fut in as_completed(futs):
                tid, row, dc, rc, pl = fut.result()
                results_by_tid[tid] = row
                disp_tot += dc
                reused_tot += rc
                pending_all.extend(pl)

        ordered_rows = [results_by_tid[it["task_id"]] for it in pre["items"]]
        runs_f = output_dir / "phase3-abe-runs.jsonl"
        with runs_f.open("w", encoding="utf-8") as fh:
            for r in ordered_rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")

        comp_doc = {
            "schema": "v52-phase3-abe-completion-v1",
            "completed_at": now_utc(),
            "model_profile": pre["model_profile"],
            "plan_sha256": pre["plan_sha256"],
            "pilot_ids_sha256": pre["pilot_ids_sha256"],
            "neg_arms": list(neg_arms),
            "task_count": len(ordered_rows),
            "planned_unique_physical_runs": pre["planned_unique_physical_runs"],
            "dispatched_unique_physical_runs": disp_tot,
            "reused_ledger_arm_runs": reused_tot,
            "pending_reconciliation_count": len(pending_all),
            "pending_reconciliation": pending_all,
            "runs_jsonl_sha256": sha256_file(runs_f),
        }
        _atomic_write_json(output_dir / "phase3-abe-completion.json", comp_doc)
        return comp_doc


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.2 Phase 3 method freeze, unseen-split preflight, and A/B/E runner")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_frz = sub.add_parser("freeze", help="Fit and hash-freeze v5.2-HostVerified on full Train-197 (0 Dev/Test exposure)")
    p_frz.add_argument("--out", type=Path, required=True)

    p_pre = sub.add_parser("preflight-dev63", help="Build zero-label Dev-63 static features, Q0 prompts, and A/B/E budget manifest")
    p_pre.add_argument("--freeze-json", type=Path, required=True)
    p_pre.add_argument("--dev-stage1-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v5-dev-suite-20261215-v1"))
    p_pre.add_argument("--output-dir", type=Path, required=True)
    p_pre.add_argument("--workers", type=int, default=12)

    p_run = sub.add_parser("run", help="Execute (or preflight-only) Phase 3 B & E Stage-2 runs")
    p_run.add_argument("--check-runtime", action="store_true")
    p_run.add_argument("--plan", type=Path)
    p_run.add_argument("--pilot-ids", type=Path)
    p_run.add_argument("--model-profile", required=True)
    p_run.add_argument("--output-dir", type=Path)
    p_run.add_argument("--max-runs", type=int, default=150)
    p_run.add_argument("--neg-arms", default="E", help="Comma-separated Stage-2 arms to run on triggered negatives ('E' or 'B,E')")
    p_run.add_argument("--max-parallel", type=int, default=4)
    p_run.add_argument("--slot-base", type=int, default=10)
    p_run.add_argument("--expected-plan-sha256", default=None)
    p_run.add_argument("--expected-pilot-ids-sha256", default=None)
    p_run.add_argument("--public-features", type=Path, default=None)
    p_run.add_argument("--source-index-cache", type=Path, default=None)
    p_run.add_argument("--authorize-live-models", action="store_true")

    args = parser.parse_args()
    if args.cmd == "freeze":
        doc = freeze_v52_host_verified_on_train(output_freeze_json=args.out)
        print(json.dumps({k: v for k, v in doc.items() if k not in ("dual_pool_ranker", "c2_entry_gate")}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "preflight-dev63":
        doc = prepare_v52_phase3_split_preflight(
            freeze_json=args.freeze_json,
            eval_stage1_root=args.dev_stage1_root,
            split_subdirs=(("pos_dev33__A_stage1", "dev_pos33"), ("neg_dev30__A_stage1", "dev_neg30")),
            output_dir=args.output_dir,
            split_label="dev63_historical_fixed_set",
            workers=args.workers,
        )
        print(json.dumps(doc, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "run":
        if args.check_runtime:
            rep = check_stage2_runtime(model_profile=args.model_profile)
            print(json.dumps(rep, indent=2, ensure_ascii=False))
            return 0 if rep["ready_for_live_dispatch"] else 2
        neg_arms_t = tuple(x.strip() for x in str(args.neg_arms).split(",") if x.strip())
        res = execute_v52_phase3_abe(
            plan_path=args.plan,
            pilot_ids_path=args.pilot_ids,
            model_profile=args.model_profile,
            output_dir=args.output_dir,
            max_runs=args.max_runs,
            neg_arms=neg_arms_t,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
            authorize_live=args.authorize_live_models,
            expected_plan_sha256=args.expected_plan_sha256,
            expected_pilot_ids_sha256=args.expected_pilot_ids_sha256,
            public_features_jsonl=args.public_features,
            source_index_cache_dir=args.source_index_cache,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
