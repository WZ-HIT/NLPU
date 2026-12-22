"""v5.2 Phase 1 (T12e): Strict 7-Repo Leave-One-Repo-Out (LORO) joint offline replay & ablation suite.

Evaluates all Phase 1 hypotheses strictly out-of-fold across the 7 training repositories
(`ansible`, `django`, `matplotlib`, `pandas`, `requests`, `scikit-learn`, `scrapy`) on both
`deepseek-flash` and `glm-5-3-flash` with ZERO live model calls (`live_model_calls_made == 0`):

1. `t12a-gate-ablation.csv`: `P0`, `Always`, `EmptyOnly`, `Frozen_C2`, `G_C2_Plus_T12a` (LORO-calibrated),
   and `G_TriState_Ridge` (LORO-calibrated pure public feature expected-utility gate).
2. `t12bd-routing-cond-ablation.csv`: Fixed arms (`R`, `L`, `S`, `S+Repo`, `S+Repo+CS`),
   `F_ASSERT_OPS` fallback ablation, conditional `CS` ablation (`E_CondCS_ParamOnly`),
   Layer-1 only (`1C` protect vs `1C` conditional `S`), inference-time Layer-2 only,
   and Dual-Layer joint routing (`R3_DualLayer_1CProtect`, `R3_DualLayer_1CCondS`).
3. `t12c-addition-verifier-ablation.csv`: Direct `ver_off` vs `ver_on` paired comparison of
   method-level static necessity verification (`addition_verifier.py`) on `Macro F1`, `Micro F1`,
   `Macro F2`, `Added-Method Precision`, `Max Task FP`, `Damage Rate`, and `Neg-40 Specificity`.
4. `t12e-loro-main-comparisons.csv` & `t12e-loro-by-repo.csv`: End-to-end 7-Repo LORO out-of-fold
   comparisons (including `v5.2 - P0`, `v5.2 - Always_R`, `v5.2 - SameTrigger_R [E - B]`,
   `v5.2 - Frozen_C2_CS`, and `v5.2 - Always_CS`) with 10,000-resample paired Bootstrap 95% CIs,
   leave-one-task-out (LOO) range, and drop-one-repo range across `policy_156` and `shared_155`.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
import random
import sys
from pathlib import Path
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v52_selective_policy import (
    SUPPORTED_ROUTERS,
    fit_c2_plus_t12a_gate_on_train_fold,
    fit_tristate_ridge_gate_on_train_fold,
    select_evidence_arm,
)
from .v52_state_features import (
    DEFAULT_OUTPUT_DIR as DEFAULT_PHASE0_DIR,
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
    load_cached_source_index_payload,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import extract_task_clues, verify_candidate_additions  # type: ignore

DEFAULT_FOLDS_JSON = Path("/data2/wangzuohit/NLPU-experiments/v515-t5-t8-3ZkHznaS/host/t5b/folds.json")
DEFAULT_TRAIN_LABELS = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json")
DEFAULT_PHASE1_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-phase1")

OUTER_REPOS_DEFAULT: tuple[str, ...] = (
    "ansible/ansible",
    "django/django",
    "matplotlib/matplotlib",
    "pandas-dev/pandas",
    "psf/requests",
    "scikit-learn/scikit-learn",
    "scrapy/scrapy",
)


def _set_prf(pred: set[str], gold: set[str]) -> tuple[float, float, float, float, int, int, int]:
    """Return `(precision, recall, f1, f2, tp, fp, fn)`."""
    if not pred and not gold:
        return 1.0, 1.0, 1.0, 1.0, 0, 0, 0
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    p = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    r = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2.0 * p * r / (p + r)) if (p + r) > 0 else 0.0
    f2 = (5.0 * p * r / (4.0 * p + r)) if (4.0 * p + r) > 0 else 0.0
    return p, r, f1, f2, tp, fp, fn


def _paired_bootstrap_ci(
    deltas_pp: list[float],
    n_resamples: int = 10_000,
    seed: int = 20261222,
) -> tuple[float, float]:
    if not deltas_pp:
        return 0.0, 0.0
    rng = random.Random(seed)
    n = len(deltas_pp)
    means: list[float] = []
    for _ in range(n_resamples):
        s = 0.0
        for _ in range(n):
            s += deltas_pp[rng.randrange(n)]
        means.append(s / n)
    means.sort()
    lo = means[int(0.025 * n_resamples)]
    hi = means[min(n_resamples - 1, int(0.975 * n_resamples))]
    return lo, hi


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)


def run_phase1_loro_suite(
    *,
    phase0_dir: Path = DEFAULT_PHASE0_DIR,
    sealed_dir: Path = DEFAULT_SEALED_DIR,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    folds_json: Path = DEFAULT_FOLDS_JSON,
    train_labels_json: Path = DEFAULT_TRAIN_LABELS,
    output_dir: Path = DEFAULT_PHASE1_DIR,
) -> dict[str, Any]:
    """Run all T12a-T12e offline ablations and 7-Repo LORO joint evaluations."""
    output_dir.mkdir(parents=True, exist_ok=True)

    # Verify T11d feature audit passed before proceeding!
    audit_path = phase0_dir / "t11d-feature-audit.json"
    if not audit_path.is_file():
        raise RuntimeError("Missing t11d-feature-audit.json; run v52_feature_audit first.")
    audit_obj = read_json(audit_path)
    if audit_obj.get("overall_status") != "PASS":
        raise RuntimeError("T11d feature audit status is not PASS; aborting Phase 1.")

    outer_repos = list(read_json(folds_json).get("outer_repos") or OUTER_REPOS_DEFAULT)
    raw_labels = read_json(train_labels_json)
    labels_map = raw_labels.get("labels", raw_labels)
    models = ["deepseek-flash", "glm-5-3-flash"]

    # 1. Load inference features (strictly audited), diagnostic metadata, and host targets
    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}
    with (phase0_dir / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    # 2. Load sealed paired runs (`canonical_p0` + `arms` predictions)
    paired_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    s1_tdir_by_mt: dict[tuple[str, str], Path] = {}
    for m in models:
        with (sealed_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    paired_by_mt[(m, o["task_id"])] = o
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            for t in read_json(stage1_root / m / sub / "plan.json").get("targets") or []:
                s1_tdir_by_mt[(m, t["task_id"])] = Path(t["task_dir"])

    # 3. Precompute T12c verified prediction sets `p1_ver` ONLY loading source indices for tasks with `|valid_add| >= 3`
    batch_tids = {
        tid
        for (m, tid), pr in paired_by_mt.items()
        for arm_obj in pr["arms"].values()
        if len(arm_obj.get("valid_add") or []) >= 3 and not arm_obj.get("fallback_to_p0")
    }
    d_feats_batch: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o["task_id"] in batch_tids:
                    d_feats_batch[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                    if o.get("tree_sha256"):
                        tree_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

    manifest_batch: dict[tuple[str, str], dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if o.get("task_id") in batch_tids and o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                    manifest_batch[(str(o["model"]), str(o["task_id"]))] = o

    # Process each batch_tid once and free large source_index right away to keep RAM < 250 MB!
    pred_sets_raw: dict[tuple[str, str, str], set[str]] = {}
    pred_sets_ver: dict[tuple[str, str, str], set[str]] = {}

    for (m, tid), pr in paired_by_mt.items():
        p0_set = set(pr.get("canonical_p0") or [])
        pred_sets_raw[(m, tid, "P0")] = p0_set
        pred_sets_ver[(m, tid, "P0")] = p0_set
        for arm_name, aobj in pr["arms"].items():
            p1_r = set(aobj.get("p1") or [])
            pred_sets_raw[(m, tid, arm_name)] = p1_r
            pred_sets_ver[(m, tid, arm_name)] = p1_r

    for tid in sorted(batch_tids):
        m_ref = "deepseek-flash" if ("deepseek-flash", tid) in s1_tdir_by_mt else "glm-5-3-flash"
        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_by_tid.get(tid, ""),
            workspace_dir=s1_tdir_by_mt[(m_ref, tid)] / "workspace",
            cache_dir=source_index_cache_dir,
        )
        for m in models:
            if (m, tid) not in paired_by_mt:
                continue
            pr = paired_by_mt[(m, tid)]
            p0_list = list(pr.get("canonical_p0") or [])
            p0_set = set(p0_list)
            tmd = (s1_tdir_by_mt[(m, tid)] / "experiment-inputs/task.md").read_text(encoding="utf-8")
            clues = extract_task_clues(tmd)
            man = manifest_batch.get((m, tid)) or {}
            for arm_name, aobj in pr["arms"].items():
                v_add = list(aobj.get("valid_add") or [])
                if len(v_add) >= 3 and not aobj.get("fallback_to_p0"):
                    ver_add, _ = verify_candidate_additions(
                        canonical_p0=p0_list,
                        valid_add=v_add,
                        task_clues=clues,
                        d_features_by_id=d_feats_batch.get((m, tid)) or {},
                        displayed_candidate_ids=list(man.get("displayed_candidate_ids") or []),
                        rendered_repo_facts=list(man.get("rendered_repo_facts") or []),
                        source_index=s_idx,
                    )
                    v_rem = set(aobj.get("valid_remove") or [])
                    pred_sets_ver[(m, tid, arm_name)] = (p0_set | set(ver_add)) - v_rem

    # 4. Build per-(model, task_id) evaluation records for fast LORO fitting & scoring
    all_arms = ("P0", "R", "L", "S", "S+Repo", "S+Repo+CS")
    records_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    shared_pos_tids = sorted(
        {tid for (m, tid) in paired_by_mt if m == "deepseek-flash" and diag_by_mt[(m, tid)]["dataset"] == "train_pos157" and diag_by_mt[(m, tid)]["is_zero_target_pos"] != "True"}
        & {tid for (m, tid) in paired_by_mt if m == "glm-5-3-flash" and diag_by_mt[(m, tid)]["dataset"] == "train_pos157" and diag_by_mt[(m, tid)]["is_zero_target_pos"] != "True"}
    )
    shared_pos_set = set(shared_pos_tids)

    for (m, tid), feat in inf_by_mt.items():
        dg = diag_by_mt[(m, tid)]
        is_neg = dg["dataset"] == "train_neg40"
        is_zero = dg["is_zero_target_pos"] == "True"
        gold_set: set[str] = set()
        if not is_neg:
            lv = labels_map[tid]
            gold_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
        c2_trig = dg["c2_triggered"] == "True"

        f1_raw_by_arm: dict[str, float] = {}
        f1_ver_by_arm: dict[str, float] = {}
        neg_clean_raw: dict[str, int] = {}
        neg_clean_ver: dict[str, int] = {}
        for a in all_arms:
            pr_r = pred_sets_raw[(m, tid, a)]
            pr_v = pred_sets_ver[(m, tid, a)]
            if is_neg:
                f1_raw_by_arm[a] = 0.0
                f1_ver_by_arm[a] = 0.0
                neg_clean_raw[a] = 1 if len(pr_r) == 0 else 0
                neg_clean_ver[a] = 1 if len(pr_v) == 0 else 0
            else:
                f1_raw_by_arm[a] = _set_prf(pr_r, gold_set)[2]
                f1_ver_by_arm[a] = _set_prf(pr_v, gold_set)[2]
                neg_clean_raw[a] = 0
                neg_clean_ver[a] = 0

        records_by_mt[(m, tid)] = {
            "model": m,
            "task_id": tid,
            "repo": feat["repo"],
            "feat": feat,
            "c2_triggered": c2_trig,
            "is_neg": is_neg,
            "is_zero_target": is_zero,
            "gold_set": gold_set,
            "f1_p0": f1_ver_by_arm["P0"],
            "f1_raw_by_arm": f1_raw_by_arm,
            "f1_by_arm": f1_ver_by_arm,  # default train target uses post-T12c verified F1
            "neg_clean_p0": neg_clean_ver["P0"],
            "neg_clean_raw_by_arm": neg_clean_raw,
            "neg_clean_by_arm": neg_clean_ver,
        }

    # 5. Execute 7-Repo LORO fitting for learned gates across candidate routers!
    # Crucially: when holding out `held_repo`, BOTH models' tasks from `held_repo` are excluded from fitting!
    loro_decisions_c2_t12a: dict[tuple[str, str, str, bool], str] = {}  # (router, model, tid, use_ver) -> chosen_arm
    loro_decisions_ridge: dict[tuple[str, str, str, bool], str] = {}
    fold_thresholds_log: list[dict[str, Any]] = []

    routers_for_loro = (
        "E_S_Repo_CS",
        "E_CondCS_ParamOnly",
        "R1_Layer1_1CProtect",
        "R1_Layer1_1CStateCond",
        "R2_Layer2_InferOnly",
        "R3_DualLayer_1CProtect",
        "R3_DualLayer_v52",
    )

    for held_repo in outer_repos:
        for use_ver in (True, False):
            train_recs: list[dict[str, Any]] = []
            test_recs: list[dict[str, Any]] = []
            for r in records_by_mt.values():
                rcopy = dict(r)
                rcopy["f1_by_arm"] = r["f1_by_arm"] if use_ver else r["f1_raw_by_arm"]
                rcopy["neg_clean_by_arm"] = r["neg_clean_by_arm"] if use_ver else r["neg_clean_raw_by_arm"]
                if r["repo"] == held_repo:
                    test_recs.append(rcopy)
                else:
                    train_recs.append(rcopy)

            for rtr in routers_for_loro:
                g_c2_t12a = fit_c2_plus_t12a_gate_on_train_fold(
                    train_records=train_recs,
                    router_name=rtr,
                )
                g_ridge = fit_tristate_ridge_gate_on_train_fold(
                    train_records=train_recs,
                    router_name=rtr,
                )
                if use_ver and rtr == "R3_DualLayer_v52":
                    fold_thresholds_log.append({
                        "held_out_repo": held_repo,
                        "router": rtr,
                        "empty_auth_threshold": g_c2_t12a.empty_auth_threshold,
                        "single_guard_threshold": g_c2_t12a.single_guard_threshold,
                        "enable_p2_nonempty_rescue": g_c2_t12a.enable_p2_nonempty_rescue,
                        "enable_1b_bugfix_rescue": g_c2_t12a.enable_1b_bugfix_rescue,
                        "ridge_wake_threshold": round(g_ridge.wake_threshold, 5),
                    })
                for tr in test_recs:
                    m, tid = tr["model"], tr["task_id"]
                    routed_arm = select_evidence_arm(rtr, tr["feat"])
                    wake1 = g_c2_t12a.should_wake(tr["feat"], tr["c2_triggered"]) and (routed_arm != "P0")
                    loro_decisions_c2_t12a[(rtr, m, tid, use_ver)] = routed_arm if wake1 else "P0"

                    wake2 = g_ridge.should_wake(tr["feat"], tr["c2_triggered"]) and (routed_arm != "P0")
                    loro_decisions_ridge[(rtr, m, tid, use_ver)] = routed_arm if wake2 else "P0"

    # Helper to evaluate any policy `(model, task_id) -> (chosen_arm, use_ver)`
    def evaluate_policy_for_model(
        model: str,
        policy_id: str,
        arm_selector_fn: Any,
        use_ver: bool,
        slice_mode: str = "policy_156",
    ) -> tuple[dict[str, Any], dict[str, float]]:
        pos_denom = 156 if slice_mode == "policy_156" else len(shared_pos_set)
        f1_sum = f2_sum = p_sum = r_sum = 0.0
        tp_tot = fp_tot = fn_tot = 0
        fn_rec_tot = tp_lost_tot = fp_add_tot = fp_rem_tot = 0
        max_task_fp_add = 0
        exact_p0_cnt = exact_dmg_cnt = 0
        neg_tot = neg_clean = neg_p0_clean = neg_dmg = 0
        woken_cnt = total_eval_tasks = 0
        per_task_f1_pct: dict[str, float] = {}

        for (mm, tid), rec in sorted(records_by_mt.items()):
            if mm != model:
                continue
            if rec["is_zero_target"]:
                continue
            if not rec["is_neg"] and slice_mode == "shared_155" and tid not in shared_pos_set:
                continue

            chosen_arm = arm_selector_fn(mm, tid, rec)
            woken = chosen_arm != "P0"
            total_eval_tasks += 1
            if woken:
                woken_cnt += 1

            p0_set = pred_sets_raw[(mm, tid, "P0")]
            p1_set = (pred_sets_ver if use_ver else pred_sets_raw)[(mm, tid, chosen_arm)]

            if rec["is_neg"]:
                neg_tot += 1
                p0_cl = len(p0_set) == 0
                p1_cl = len(p1_set) == 0
                if p0_cl:
                    neg_p0_clean += 1
                if p1_cl:
                    neg_clean += 1
                if p0_cl and not p1_cl:
                    neg_dmg += 1
                continue

            g_set = rec["gold_set"]
            p0_p, p0_r, p0_f1, _, _, _, _ = _set_prf(p0_set, g_set)
            p1_p, p1_r, p1_f1, p1_f2, tp, fp, fn = _set_prf(p1_set, g_set)

            f1_sum += p1_f1
            f2_sum += p1_f2
            p_sum += p1_p
            r_sum += p1_r
            tp_tot += tp
            fp_tot += fp
            fn_tot += fn
            per_task_f1_pct[tid] = p1_f1 * 100.0

            added = p1_set - p0_set
            removed = p0_set - p1_set
            fn_rec = len(added & g_set)
            fp_add = len(added - g_set)
            tp_lost = len(removed & g_set)
            fp_rem = len(removed - g_set)
            fn_rec_tot += fn_rec
            fp_add_tot += fp_add
            tp_lost_tot += tp_lost
            fp_rem_tot += fp_rem
            max_task_fp_add = max(max_task_fp_add, fp_add)

            if p0_f1 >= 1.0 - 1e-9:
                exact_p0_cnt += 1
                if p1_f1 < 1.0 - 1e-9:
                    exact_dmg_cnt += 1

        # Include unsealed policy task (`pandas #70593` on GLM) as 0.0 in per_task_f1_pct for exact 156 paired CI
        if slice_mode == "policy_156" and model == "glm-5-3-flash":
            for (dm, dtid), drec in records_by_mt.items():
                if dm == "deepseek-flash" and not drec["is_neg"] and not drec["is_zero_target"]:
                    per_task_f1_pct.setdefault(dtid, 0.0)

        micro_f1 = (2.0 * tp_tot / (2.0 * tp_tot + fp_tot + fn_tot) * 100.0) if (2 * tp_tot + fp_tot + fn_tot) else 0.0
        add_prec = (fn_rec_tot / (fn_rec_tot + fp_add_tot) * 100.0) if (fn_rec_tot + fp_add_tot) else 0.0
        dmg_rate = (exact_dmg_cnt / exact_p0_cnt * 100.0) if exact_p0_cnt else 0.0
        neg_spec = (neg_clean / neg_tot * 100.0) if neg_tot else 0.0
        trig_rate = (woken_cnt / total_eval_tasks * 100.0) if total_eval_tasks else 0.0

        row = {
            "slice": slice_mode,
            "model": model,
            "policy": policy_id,
            "t12c_verifier": "on" if use_ver else "off",
            "pos_denom": pos_denom,
            "macro_f1_pct": round(f1_sum / pos_denom * 100.0, 2),
            "micro_f1_pct": round(micro_f1, 2),
            "macro_f2_pct": round(f2_sum / pos_denom * 100.0, 2),
            "macro_p_pct": round(p_sum / pos_denom * 100.0, 2),
            "macro_r_pct": round(r_sum / pos_denom * 100.0, 2),
            "fn_recovered": fn_rec_tot,
            "tp_lost": tp_lost_tot,
            "fp_added": fp_add_tot,
            "fp_removed": fp_rem_tot,
            "added_precision_pct": round(add_prec, 2),
            "max_task_fp_added": max_task_fp_add,
            "exact_p0_damaged": f"{exact_dmg_cnt}/{exact_p0_cnt}",
            "damage_rate_pct": round(dmg_rate, 2),
            "neg_clean": f"{neg_clean}/{neg_tot}",
            "neg_specificity_pct": round(neg_spec, 2),
            "neg_empty_damaged": neg_dmg,
            "trigger_rate_pct": round(trig_rate, 2),
        }
        return row, per_task_f1_pct

    # -----------------------------------------------------------------------
    # Table 1: T12a Gate Ablation (holding router fixed to R3_DualLayer_1CProtect + T12c ON, plus baselines)
    # -----------------------------------------------------------------------
    t12a_rows: list[dict[str, Any]] = []
    for m in models:
        gate_specs = [
            ("P0_Native", lambda mm, tid, rec: "P0", False),
            ("Always_S_Repo_CS_Raw", lambda mm, tid, rec: "S+Repo+CS", False),
            ("Always_R3_DualLayer_v52", lambda mm, tid, rec: select_evidence_arm("R3_DualLayer_v52", rec["feat"]), True),
            ("EmptyOnly_R3_DualLayer_v52", lambda mm, tid, rec: select_evidence_arm("R3_DualLayer_v52", rec["feat"]) if int(rec["feat"]["p0_is_empty"]) == 1 else "P0", True),
            ("FrozenC2_S_Repo_CS_Raw", lambda mm, tid, rec: "S+Repo+CS" if rec["c2_triggered"] else "P0", False),
            ("FrozenC2_R3_DualLayer_v52", lambda mm, tid, rec: select_evidence_arm("R3_DualLayer_v52", rec["feat"]) if rec["c2_triggered"] else "P0", True),
            ("G_TriState_Ridge_LORO_R3", lambda mm, tid, rec: loro_decisions_ridge[("R3_DualLayer_v52", mm, tid, True)], True),
            ("G_C2_Plus_T12a_LORO_R3", lambda mm, tid, rec: loro_decisions_c2_t12a[("R3_DualLayer_v52", mm, tid, True)], True),
        ]
        for pid, fn, uver in gate_specs:
            r, _ = evaluate_policy_for_model(m, pid, fn, uver, "policy_156")
            t12a_rows.append(r)
    _write_csv(output_dir / "t12a-gate-ablation.csv", t12a_rows)

    # -----------------------------------------------------------------------
    # Table 2: T12b & T12d Routing + Conditional Repo/CS Ablation (both Always & under G_C2_Plus_T12a LORO)
    # -----------------------------------------------------------------------
    t12bd_rows: list[dict[str, Any]] = []
    for m in models:
        for rtr in SUPPORTED_ROUTERS:
            r_alw, _ = evaluate_policy_for_model(
                m,
                f"Always__{rtr}",
                lambda mm, tid, rec, _r=rtr: select_evidence_arm(_r, rec["feat"]),
                True,
                "policy_156",
            )
            t12bd_rows.append(r_alw)
        for rtr in routers_for_loro:
            r_gated, _ = evaluate_policy_for_model(
                m,
                f"LORO_G_C2_T12a__{rtr}",
                lambda mm, tid, rec, _r=rtr: loro_decisions_c2_t12a[(_r, mm, tid, True)],
                True,
                "policy_156",
            )
            t12bd_rows.append(r_gated)
    _write_csv(output_dir / "t12bd-routing-cond-ablation.csv", t12bd_rows)

    # -----------------------------------------------------------------------
    # Table 3: T12c Method-Level Addition Verifier Ablation (OFF vs ON)
    # -----------------------------------------------------------------------
    t12c_rows: list[dict[str, Any]] = []
    for m in models:
        for uver in (False, True):
            for pid, fn in (
                ("Always_S", lambda mm, tid, rec: "S"),
                ("Always_S_Repo", lambda mm, tid, rec: "S+Repo"),
                ("Always_S_Repo_CS", lambda mm, tid, rec: "S+Repo+CS"),
                ("Always_R3_DualLayer_v52", lambda mm, tid, rec: select_evidence_arm("R3_DualLayer_v52", rec["feat"])),
                ("LORO_v52_Full_1CProtect", lambda mm, tid, rec, _uv=uver: loro_decisions_c2_t12a[("R3_DualLayer_1CProtect", mm, tid, _uv)]),
                ("LORO_v52_Full_v52", lambda mm, tid, rec, _uv=uver: loro_decisions_c2_t12a[("R3_DualLayer_v52", mm, tid, _uv)]),
            ):
                r, _ = evaluate_policy_for_model(m, pid, fn, uver, "policy_156")
                t12c_rows.append(r)
    _write_csv(output_dir / "t12c-addition-verifier-ablation.csv", t12c_rows)

    # -----------------------------------------------------------------------
    # Table 4: T12e End-to-End 7-Repo LORO Main Comparisons (Bootstrap 95% CI, LOO, LORO Range, E - B!)
    # -----------------------------------------------------------------------
    main_comp_rows: list[dict[str, Any]] = []
    by_repo_rows: list[dict[str, Any]] = []

    for slice_mode in ("policy_156", "shared_155"):
        for m in models:
            named_policies: dict[str, tuple[Any, bool]] = {
                "A_P0": (lambda mm, tid, rec: "P0", False),
                "Always_R": (lambda mm, tid, rec: "R", False),
                "Always_S_Repo_CS": (lambda mm, tid, rec: "S+Repo+CS", False),
                "FrozenC2_S_Repo_CS": (lambda mm, tid, rec: "S+Repo+CS" if rec["c2_triggered"] else "P0", False),
                # Same-Trigger Free Review B: runs free review R on the EXACT same tasks woken by v5.2 LORO gate!
                "B_SameTrigger_R": (
                    lambda mm, tid, rec: "R"
                    if loro_decisions_c2_t12a[("R3_DualLayer_v52", mm, tid, True)] != "P0"
                    else "P0",
                    False,
                ),
                "E_v52_LORO_1CProtect": (
                    lambda mm, tid, rec: loro_decisions_c2_t12a[("R3_DualLayer_1CProtect", mm, tid, True)],
                    True,
                ),
                "E_v52_LORO_StateCond": (
                    lambda mm, tid, rec: loro_decisions_c2_t12a[("R3_DualLayer_v52", mm, tid, True)],
                    True,
                ),
                "E_v52_TriStateRidge_LORO": (
                    lambda mm, tid, rec: loro_decisions_ridge[("R3_DualLayer_v52", mm, tid, True)],
                    True,
                ),
            }
            eval_cache: dict[str, tuple[dict[str, Any], dict[str, float]]] = {}
            for pname, (pfn, uver) in named_policies.items():
                eval_cache[pname] = evaluate_policy_for_model(m, pname, pfn, uver, slice_mode)

            # Pairwise statistical tests for v5.2 against all 5 reference baselines
            for cand_e in ("E_v52_LORO_StateCond", "E_v52_LORO_1CProtect", "E_v52_TriStateRidge_LORO"):
                row_e, f1_e = eval_cache[cand_e]
                for ref_b in ("A_P0", "B_SameTrigger_R", "Always_R", "FrozenC2_S_Repo_CS", "Always_S_Repo_CS"):
                    row_b, f1_b = eval_cache[ref_b]
                    tids_sorted = sorted(f1_e.keys())
                    deltas = [f1_e[t] - f1_b[t] for t in tids_sorted]
                    n = len(deltas)
                    mean_d = sum(deltas) / n
                    wins = sum(1 for d in deltas if d > 1e-6)
                    losses = sum(1 for d in deltas if d < -1e-6)
                    ties = n - wins - losses
                    ci_lo, ci_hi = _paired_bootstrap_ci(deltas)

                    # LOO range
                    tot_d = sum(deltas)
                    loo_vals = [(tot_d - d) / (n - 1) for d in deltas]
                    # Drop-one-repo range
                    repo_of_t = {
                        t: (records_by_mt[(m, t)]["repo"] if (m, t) in records_by_mt else "pandas-dev/pandas")
                        for t in tids_sorted
                    }
                    loro_drop_vals = []
                    for rp in outer_repos:
                        sub_d = [f1_e[t] - f1_b[t] for t in tids_sorted if repo_of_t[t] != rp]
                        if sub_d:
                            loro_drop_vals.append(sum(sub_d) / len(sub_d))

                    main_comp_rows.append({
                        "slice": slice_mode,
                        "model": m,
                        "candidate": cand_e,
                        "baseline": ref_b,
                        "n_pos": n,
                        "cand_f1_pct": row_e["macro_f1_pct"],
                        "base_f1_pct": row_b["macro_f1_pct"],
                        "delta_pp": round(mean_d, 2),
                        "ci95_lo_pp": round(ci_lo, 2),
                        "ci95_hi_pp": round(ci_hi, 2),
                        "ci95_excludes_zero": ci_lo > 0.0,
                        "win_tie_loss": f"{wins}/{ties}/{losses}",
                        "loo_min_pp": round(min(loo_vals), 2),
                        "loo_max_pp": round(max(loo_vals), 2),
                        "drop1repo_min_pp": round(min(loro_drop_vals), 2),
                        "drop1repo_max_pp": round(max(loro_drop_vals), 2),
                        "cand_micro_f1_pct": row_e["micro_f1_pct"],
                        "base_micro_f1_pct": row_b["micro_f1_pct"],
                        "cand_add_prec_pct": row_e["added_precision_pct"],
                        "cand_damage_rate_pct": row_e["damage_rate_pct"],
                        "cand_neg_spec_pct": row_e["neg_specificity_pct"],
                        "base_neg_spec_pct": row_b["neg_specificity_pct"],
                        "cand_trigger_pct": row_e["trigger_rate_pct"],
                    })

            # Per-repo breakdown on policy_156
            if slice_mode == "policy_156":
                _, f1_p0_map = eval_cache["A_P0"]
                _, f1_b_map = eval_cache["B_SameTrigger_R"]
                _, f1_cs_map = eval_cache["Always_S_Repo_CS"]
                _, f1_v52_map = eval_cache["E_v52_LORO_StateCond"]
                for rp in outer_repos:
                    rp_tids = [
                        t for t in sorted(f1_v52_map.keys())
                        if (records_by_mt[(m, t)]["repo"] if (m, t) in records_by_mt else "pandas-dev/pandas") == rp
                    ]
                    if not rp_tids:
                        continue
                    nr = len(rp_tids)
                    by_repo_rows.append({
                        "model": m,
                        "held_out_repo": rp,
                        "n_pos": nr,
                        "P0_f1_pct": round(sum(f1_p0_map[t] for t in rp_tids) / nr, 2),
                        "SameTrigger_R_f1_pct": round(sum(f1_b_map[t] for t in rp_tids) / nr, 2),
                        "Always_CS_f1_pct": round(sum(f1_cs_map[t] for t in rp_tids) / nr, 2),
                        "v52_LORO_f1_pct": round(sum(f1_v52_map[t] for t in rp_tids) / nr, 2),
                        "delta_vs_P0_pp": round(sum(f1_v52_map[t] - f1_p0_map[t] for t in rp_tids) / nr, 2),
                        "delta_vs_SameTrigger_R_pp": round(sum(f1_v52_map[t] - f1_b_map[t] for t in rp_tids) / nr, 2),
                    })

    _write_csv(output_dir / "t12e-loro-main-comparisons.csv", main_comp_rows)
    _write_csv(output_dir / "t12e-loro-by-repo.csv", by_repo_rows)
    _write_csv(output_dir / "t12e-fold-thresholds.csv", fold_thresholds_log)

    summary = {
        "schema": "v52-t12e-phase1-loro-summary-v1",
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "t11d_audit_sha256": sha256_file(audit_path),
        "outer_repos": outer_repos,
        "fold_thresholds": fold_thresholds_log,
        "output_sha256": {
            "t12a-gate-ablation.csv": sha256_file(output_dir / "t12a-gate-ablation.csv"),
            "t12bd-routing-cond-ablation.csv": sha256_file(output_dir / "t12bd-routing-cond-ablation.csv"),
            "t12c-addition-verifier-ablation.csv": sha256_file(output_dir / "t12c-addition-verifier-ablation.csv"),
            "t12e-loro-main-comparisons.csv": sha256_file(output_dir / "t12e-loro-main-comparisons.csv"),
            "t12e-loro-by-repo.csv": sha256_file(output_dir / "t12e-loro-by-repo.csv"),
        },
    }
    write_json(output_dir / "t12e-phase1-summary.json", summary)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Execute v5.2 Phase 1 (T12a-T12e) 7-Repo LORO joint evaluation.")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_PHASE1_DIR)
    args = ap.parse_args()
    res = run_phase1_loro_suite(output_dir=args.output_dir)
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
