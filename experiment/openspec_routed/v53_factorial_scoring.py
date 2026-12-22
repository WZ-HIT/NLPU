"""v5.3 Statistical Evaluator for RQ1–RQ5, 2x2 Interaction, Re-Aggregated Micro-F1, and Holm Correction.

Implements all Section 5 & Section 6 statistical protocol fixes:
1. Strict Budget-Aligned Contrasts:
   - `RQ1` primary equal-budget: `F0@250k - Native@250k` (`F0@370k - Native@250k` isolated as cross-budget reference).
   - `RQ2`: `F0+ - F0` (matched `370k` and/or matched `250k`).
   - `RQ3`: `F1(250k+120k) - R(250k+120k)`.
   - `RQ4`: `F1+(250k+120k) - F1(250k+120k)`.
   - `RQ5_system`: `F0+@370k - F1+(250k+120k)` (main) & `F0+@250k - F1+(250k+120k)` (deployed).
   - `RQ5_interaction`: `[F0+ - F0] - [F1+ - F1]` (plus Phase 4.5 `[E+ - E] - [L+ - L]`).
2. Independent Re-Aggregated `Micro F1` Paired Bootstrap (`micro_paired_bootstrap`):
   - Re-sums `TP, FP, FN` across resampled PRs on every bootstrap draw `b = 1..10,000` before computing
     arm-level `MicroF1^(b)` and 2-arm / 4-arm interaction contrasts (never averaging per-task ratios).
3. Pre-Registered Three-Tier Hypothesis Family & Holm-Bonferroni Adjustment (`holm_bonferroni_adjust`):
   - Reports raw two-sided permutation `p`, Holm-adjusted `p_holm`, 95% bootstrap CI, and explicit
     `inconclusive_ci_crosses_zero` flag under the conditional symmetry/exchangeability assumption.
4. Dual Denominator & Failure Accounting (Problem 5.5 Fix):
   - Evaluates `F0 / F0+` on all 156 non-zero positive tasks (never forcing 0 when historical `Native` failed);
   - Reports both `policy_156`, `common_executable_stage` (tasks with sealed `Native P0`, e.g. `155` for GLM),
     and `all_arms_ok` (zero timeout/fallback intersection), isolating zero-target `scrapy__scrapy__pr8067`
     and reporting `train_neg40` specificity + total negative FP methods + false-positive PR count.
5. Seven Failure-Mode Decomposition & 11-Metric Discovery-vs-Discrimination Attribution.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import json
from pathlib import Path
import random
from typing import Any

from .multirepo_runner import now_utc, read_json, write_json

MEGA_MIGRATION_TASK_IDS: frozenset[str] = frozenset({
    "scrapy__scrapy__pr7808",
    "scrapy__scrapy__pr7968",
    "scrapy__scrapy__pr7566",
})


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}__{parts[1]}" if len(parts) >= 3 else parts[0]


def compute_method_set_metrics(pred: set[str], gold: set[str]) -> dict[str, Any]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    if not gold:
        p = 1.0 if not pred else 0.0
        r = 1.0
        f1 = 1.0 if not pred else 0.0
    else:
        p = tp / len(pred) if pred else 0.0
        r = tp / len(gold)
        f1 = (2.0 * p * r / (p + r)) if (p + r) > 0.0 else 0.0
    return {"tp": tp, "fp": fp, "fn": fn, "precision": p, "recall": r, "f1": f1}


def holm_bonferroni_adjust(p_values_by_id: dict[str, float]) -> dict[str, float]:
    """Compute step-down Holm-Bonferroni adjusted p-values preserving `[0, 1]` monotonicity."""
    m = len(p_values_by_id)
    if m == 0:
        return {}
    ordered = sorted(p_values_by_id.items(), key=lambda kv: (kv[1], kv[0]))
    adjusted: dict[str, float] = {}
    running_max = 0.0
    for idx, (cid, raw_p) in enumerate(ordered):
        mult = m - idx
        adj = min(1.0, max(running_max, float(raw_p) * mult))
        running_max = adj
        adjusted[cid] = round(adj, 6)
    return adjusted


def macro_contrast_significance(
    diffs: list[float],
    *,
    task_ids: list[str] | None = None,
    n_iter: int = 10_000,
    seed: int = 20261222,
) -> dict[str, Any]:
    """Paired PR bootstrap 95% CI, sign-flip permutation p-value, LOO, and LORO for per-PR differences `d_i`.

    Works uniformly for 2-arm differences `d_i = y_i(A) - y_i(B)` and 2x2 interaction contrasts
    `d_i = [y_i(F0+) - y_i(F0)] - [y_i(F1+) - y_i(F1)]` under the null hypothesis that task-level
    contrast residuals `d_i` are independent across PRs and conditionally symmetric around 0.
    """
    n = len(diffs)
    if n == 0:
        return {
            "n_tasks": 0,
            "mean_delta": 0.0,
            "bootstrap_95ci": [0.0, 0.0],
            "paired_sign_flip_p_two_sided": 1.0,
            "inconclusive_ci_crosses_zero": True,
            "wins_ties_losses": {"wins": 0, "ties": 0, "losses": 0},
            "loo_min_max": [0.0, 0.0],
            "loro_min_max": [0.0, 0.0],
        }

    obs_mean = sum(diffs) / n
    wins = sum(1 for d in diffs if d > 1e-9)
    losses = sum(1 for d in diffs if d < -1e-9)
    ties = n - wins - losses

    rng = random.Random(seed)
    boot = []
    for _ in range(n_iter):
        s = sum(diffs[rng.randrange(n)] for _ in range(n)) / n
        boot.append(s)
    boot.sort()
    ci_low = boot[int(0.025 * n_iter)]
    ci_high = boot[int(0.975 * n_iter)]

    nonzero = [d for d in diffs if abs(d) > 1e-9]
    if not nonzero:
        p_val = 1.0
    else:
        obs_abs = abs(sum(nonzero))
        extreme = 0
        for _ in range(n_iter):
            perm_abs = abs(sum(d if rng.getrandbits(1) else -d for d in nonzero))
            if perm_abs >= obs_abs - 1e-12:
                extreme += 1
        p_val = (extreme + 1) / (n_iter + 1)

    if n > 1:
        tot = sum(diffs)
        loo_vals = [(tot - d) / (n - 1) for d in diffs]
        loo_range = [round(min(loo_vals), 6), round(max(loo_vals), 6)]
    else:
        loo_range = [round(obs_mean, 6), round(obs_mean, 6)]

    loro_range = [round(obs_mean, 6), round(obs_mean, 6)]
    if task_ids and len(task_ids) == n:
        repos = sorted({_task_repo(t) for t in task_ids})
        if len(repos) > 1:
            loro_vals = []
            for r_excl in repos:
                sub = [d for t, d in zip(task_ids, diffs) if _task_repo(t) != r_excl]
                if sub:
                    loro_vals.append(sum(sub) / len(sub))
            if loro_vals:
                loro_range = [round(min(loro_vals), 6), round(max(loro_vals), 6)]

    crosses_zero = (ci_low <= 0.0 <= ci_high)
    return {
        "n_tasks": n,
        "mean_delta": round(obs_mean, 6),
        "bootstrap_95ci": [round(ci_low, 6), round(ci_high, 6)],
        "paired_sign_flip_p_two_sided": round(p_val, 6),
        "inconclusive_ci_crosses_zero": crosses_zero,
        "wins_ties_losses": {"wins": wins, "ties": ties, "losses": losses},
        "loo_min_max": loo_range,
        "loro_min_max": loro_range,
        "permutation_assumption": "independent_pr_residuals_conditionally_symmetric_around_zero_under_H0",
    }


def _global_micro_f1(counts_list: list[tuple[int, int, int]]) -> float:
    tp = sum(c[0] for c in counts_list)
    fp = sum(c[1] for c in counts_list)
    fn = sum(c[2] for c in counts_list)
    denom = 2 * tp + fp + fn
    return (2.0 * tp / denom) if denom > 0 else 0.0


def micro_paired_bootstrap(
    *,
    arm_a_counts: list[tuple[int, int, int]],
    arm_b_counts: list[tuple[int, int, int]],
    arm_c_counts: list[tuple[int, int, int]] | None = None,
    arm_d_counts: list[tuple[int, int, int]] | None = None,
    n_iter: int = 10_000,
    seed: int = 20261222,
) -> dict[str, Any]:
    """Re-aggregate `TP, FP, FN` per PR bootstrap sample to compute exact `Micro F1` difference or 2x2 interaction.

    - 2-arm mode (`arm_c_counts is None`): computes `MicroF1(A) - MicroF1(B)`.
    - 4-arm interaction mode (`arm_c_counts` & `arm_d_counts` provided): computes
      `[MicroF1(A) - MicroF1(B)] - [MicroF1(C) - MicroF1(D)]`.
    """
    n = len(arm_a_counts)
    assert len(arm_b_counts) == n
    is_interaction = (arm_c_counts is not None and arm_d_counts is not None)
    if is_interaction:
        assert len(arm_c_counts) == n and len(arm_d_counts) == n  # type: ignore[arg-type]

    if n == 0:
        return {"n_tasks": 0, "observed_micro_delta": 0.0, "bootstrap_95ci": [0.0, 0.0], "inconclusive_ci_crosses_zero": True}

    def _eval_indices(indices: list[int]) -> float:
        ma = _global_micro_f1([arm_a_counts[i] for i in indices])
        mb = _global_micro_f1([arm_b_counts[i] for i in indices])
        if not is_interaction:
            return ma - mb
        mc = _global_micro_f1([arm_c_counts[i] for i in indices])  # type: ignore[index]
        md = _global_micro_f1([arm_d_counts[i] for i in indices])  # type: ignore[index]
        return (ma - mb) - (mc - md)

    obs = _eval_indices(list(range(n)))
    rng = random.Random(seed)
    boots = []
    for _ in range(n_iter):
        idxs = [rng.randrange(n) for _ in range(n)]
        boots.append(_eval_indices(idxs))
    boots.sort()
    lo = boots[int(0.025 * n_iter)]
    hi = boots[int(0.975 * n_iter)]
    return {
        "n_tasks": n,
        "observed_micro_delta": round(obs, 6),
        "bootstrap_95ci": [round(lo, 6), round(hi, 6)],
        "inconclusive_ci_crosses_zero": (lo <= 0.0 <= hi),
    }


def classify_native_p0_failure_strata(
    *,
    p0_set: set[str],
    gold_set: set[str],
    is_negative_partition: bool,
    task_id: str,
) -> list[str]:
    """Pre-classify task into Section 6's 7 failure strata strictly from frozen `Native P0` and host labels."""
    if is_negative_partition:
        return ["6_negative_false_addition"] if p0_set else ["negative_clean_empty"]
    if not gold_set:
        return ["zero_target_positive_partition"]

    tags: list[str] = []
    tp = p0_set & gold_set
    fp = p0_set - gold_set
    fn = gold_set - p0_set

    if not p0_set:
        tags.append("1_positive_empty_p0")
    elif not tp:
        tags.append("2_nonempty_completely_wrong")
    elif fn:
        tags.append("3_partial_omission")

    if fp:
        gold_files = {g.split("::", 1)[0] for g in gold_set}
        if any(f.split("::", 1)[0] in gold_files for f in fp):
            tags.append("4_same_file_sibling_fp")
        if len(fp) >= 3:
            tags.append("5_batch_over_extension_fp")

    if task_id in MEGA_MIGRATION_TASK_IDS or len(gold_set) >= 20:
        tags.append("7_large_interface_migration")

    if not fp and not fn:
        tags.append("exact_match_p0")
    return tags


def evaluate_v53_factorial_suite(
    *,
    stage1_model_root: Path,
    t10b_paired_runs_jsonl: Path,
    pos_labels_json: Path,
    equal_370k_runs_jsonl: Path | None = None,
    deployed_250k_runs_jsonl: Path | None = None,
    phase45_timing_runs_jsonl: Path | None = None,
    task_ids_filter: list[str] | None = None,
    out_json: Path | None = None,
) -> dict[str, Any]:
    """Evaluate complete `Native / R / F0 / F0+ / F1 / F1+` matrix across available regimes and denominators."""
    raw_lbl = read_json(pos_labels_json)
    lbl_map = raw_lbl.get("labels", raw_lbl)

    seals_by_tid = {
        str(r["task_id"]): r
        for r in (
            json.loads(ln)
            for ln in (stage1_model_root / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }
    r_by_tid = {
        str(r["task_id"]): (r.get("arms") or {}).get("R") or {}
        for r in (json.loads(ln) for ln in t10b_paired_runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip())
    }

    def _load_runs(p: Path | None) -> dict[str, dict[str, Any]]:
        if p is None or not p.is_file():
            return {}
        return {
            str(r["task_id"]): r
            for r in (json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip())
        }

    eq370_rows = _load_runs(equal_370k_runs_jsonl)
    dep250_rows = _load_runs(deployed_250k_runs_jsonl)
    p45_rows = _load_runs(phase45_timing_runs_jsonl)

    eval_tids = sorted(task_ids_filter) if task_ids_filter is not None else sorted(seals_by_tid.keys())

    # Build unified per-arm, per-task evaluated records
    # Logical arm keys: `Native_250k`, `R_370k`, `F0_370k`, `F0_plus_370k`, `F1_370k`, `F1_plus_370k`, `F0_250k`, `F0_plus_250k`, `E_370k`, `E_plus_370k`
    arm_task_eval: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    task_meta: dict[str, dict[str, Any]] = {}

    for tid in eval_tids:
        srec = seals_by_tid[tid]
        dset = str(srec["dataset"])
        is_neg = (dset == "train_neg40")
        if is_neg:
            gold: set[str] = set()
        else:
            ent = lbl_map.get(tid)
            gold = set(ent.get("gold_testcases") or []) if isinstance(ent, dict) else set(ent or [])
        is_zero_pos = (not is_neg) and (len(gold) == 0)

        p0_sealed = bool(srec.get("sealed") is True)
        p0_set = set(srec.get("canonical_p0") or []) if p0_sealed else set()
        strata = classify_native_p0_failure_strata(
            p0_set=p0_set,
            gold_set=gold,
            is_negative_partition=is_neg,
            task_id=tid,
        )
        task_meta[tid] = {
            "dataset": dset,
            "is_neg": is_neg,
            "is_zero_pos": is_zero_pos,
            "gold": gold,
            "p0_sealed": p0_sealed,
            "p0_set": p0_set,
            "strata": strata,
        }

        def _score_arm_entry(pred_set: set[str], *, failed: bool, missing_prereq: bool = False, telemetry: dict[str, Any] | None = None) -> dict[str, Any]:
            if is_neg:
                # Stage-1 unsealed failure is NEVER counted as a clean empty `[]` true negative!
                clean_empty = (not failed) and (not missing_prereq) and (len(pred_set) == 0)
                return {
                    "pred": sorted(pred_set),
                    "has_failure": failed or missing_prereq,
                    "missing_prereq_p0": missing_prereq,
                    "tp": 0,
                    "fp": len(pred_set),
                    "fn": 0,
                    "precision": 1.0 if clean_empty else 0.0,
                    "recall": 1.0,
                    "f1": 1.0 if clean_empty else 0.0,
                    "neg_clean_empty": int(clean_empty),
                    "telemetry": telemetry or {},
                }
            if missing_prereq or (failed and not pred_set):
                m = {"tp": 0, "fp": 0, "fn": len(gold), "precision": 0.0, "recall": 0.0, "f1": 0.0}
            else:
                m = compute_method_set_metrics(pred_set, gold)
            return {
                "pred": sorted(pred_set),
                "has_failure": failed or missing_prereq,
                "missing_prereq_p0": missing_prereq,
                **m,
                "neg_clean_empty": 0,
                "telemetry": telemetry or {},
            }

        # 1. Native@250k
        arm_task_eval["Native_250k"][tid] = _score_arm_entry(p0_set, failed=(not p0_sealed))

        # 2. R(250k+120k)
        if not p0_sealed or tid not in r_by_tid:
            arm_task_eval["R_370k"][tid] = _score_arm_entry(set(), failed=True, missing_prereq=(not p0_sealed))
        else:
            r_rec = r_by_tid[tid]
            arm_task_eval["R_370k"][tid] = _score_arm_entry(
                set(r_rec.get("p1") or []),
                failed=bool(r_rec.get("fallback_to_p0")),
            )

        # 3. Equal-370k arms (`F0_370k`, `F0_plus_370k`, `F1_370k`, `F1_plus_370k`)
        if tid in eq370_rows:
            arms_d = eq370_rows[tid].get("arms") or {}
            for a_raw, a_key in (("F0", "F0_370k"), ("F0_plus", "F0_plus_370k"), ("F1", "F1_370k"), ("F1_plus", "F1_plus_370k")):
                if a_raw in arms_d:
                    ar = arms_d[a_raw]
                    arm_task_eval[a_key][tid] = _score_arm_entry(
                        set(ar.get("final_pred") or []),
                        failed=bool(ar.get("has_failure")),
                        missing_prereq=bool(ar.get("missing_prerequisite_p0")),
                        telemetry=ar.get("telemetry"),
                    )

        # 4. Deployed-250k arms (`F0_250k`, `F0_plus_250k`; and allow `F1_370k / F1_plus_370k` from dep250 if eq370 absent)
        if tid in dep250_rows:
            arms_d = dep250_rows[tid].get("arms") or {}
            for a_raw, a_key in (("F0", "F0_250k"), ("F0_plus", "F0_plus_250k")):
                if a_raw in arms_d:
                    ar = arms_d[a_raw]
                    arm_task_eval[a_key][tid] = _score_arm_entry(
                        set(ar.get("final_pred") or []),
                        failed=bool(ar.get("has_failure")),
                        telemetry=ar.get("telemetry"),
                    )
            for a_raw, a_key in (("F1", "F1_370k"), ("F1_plus", "F1_plus_370k")):
                if a_key not in arm_task_eval or tid not in arm_task_eval[a_key]:
                    if a_raw in arms_d:
                        ar = arms_d[a_raw]
                        arm_task_eval[a_key][tid] = _score_arm_entry(
                            set(ar.get("final_pred") or []),
                            failed=bool(ar.get("has_failure")),
                            missing_prereq=bool(ar.get("missing_prerequisite_p0")),
                            telemetry=ar.get("telemetry"),
                        )

        # 5. Phase 4.5 Timing arms (`E_370k`, `E_plus_370k`)
        if tid in p45_rows:
            arms_d = p45_rows[tid].get("arms") or {}
            for a_raw, a_key in (("E", "E_370k"), ("E_plus", "E_plus_370k")):
                if a_raw in arms_d:
                    ar = arms_d[a_raw]
                    arm_task_eval[a_key][tid] = _score_arm_entry(
                        set(ar.get("final_pred") or []),
                        failed=bool(ar.get("has_failure")),
                        missing_prereq=bool(ar.get("missing_prerequisite_p0")),
                        telemetry=ar.get("telemetry"),
                    )

    pos_policy_tids = [t for t in eval_tids if (not task_meta[t]["is_neg"] and not task_meta[t]["is_zero_pos"])]
    pos_common_exec_tids = [t for t in pos_policy_tids if task_meta[t]["p0_sealed"]]
    pos_no_mega_tids = [t for t in pos_policy_tids if t not in MEGA_MIGRATION_TASK_IDS]
    zero_pos_tids = [t for t in eval_tids if task_meta[t]["is_zero_pos"]]
    neg_tids = [t for t in eval_tids if task_meta[t]["is_neg"]]

    # Per-arm aggregate summaries
    arm_summaries: dict[str, dict[str, Any]] = {}
    for arm_k, t_dict in sorted(arm_task_eval.items()):
        avail_pos = [t for t in pos_policy_tids if t in t_dict]
        avail_neg = [t for t in neg_tids if t in t_dict]
        n_p = len(avail_pos)
        n_n = len(avail_neg)
        counts_p = [(t_dict[t]["tp"], t_dict[t]["fp"], t_dict[t]["fn"]) for t in avail_pos]

        # Aggregate telemetry & discovery-vs-discrimination
        telem_totals: Counter[str] = Counter()
        telem_n = 0
        for t in avail_pos + avail_neg:
            if t in t_dict and t_dict[t].get("telemetry"):
                telem_n += 1
                for tk, tv in t_dict[t]["telemetry"].items():
                    if isinstance(tv, (int, float)) and not isinstance(tv, bool):
                        telem_totals[tk] += tv

        arm_summaries[arm_k] = {
            "positive_policy_n": n_p,
            "macro_precision": round(sum(t_dict[t]["precision"] for t in avail_pos) / n_p, 6) if n_p else 0.0,
            "macro_recall": round(sum(t_dict[t]["recall"] for t in avail_pos) / n_p, 6) if n_p else 0.0,
            "macro_f1": round(sum(t_dict[t]["f1"] for t in avail_pos) / n_p, 6) if n_p else 0.0,
            "micro_f1": round(_global_micro_f1(counts_p), 6) if n_p else 0.0,
            "pos_tp_total": sum(c[0] for c in counts_p),
            "pos_fp_total": sum(c[1] for c in counts_p),
            "pos_fn_total": sum(c[2] for c in counts_p),
            "pos_failures": sum(1 for t in avail_pos if t_dict[t]["has_failure"]),
            "negative_n": n_n,
            "neg_specificity": round(sum(t_dict[t]["neg_clean_empty"] for t in avail_neg) / n_n, 6) if n_n else 0.0,
            "neg_clean_empty_count": sum(t_dict[t]["neg_clean_empty"] for t in avail_neg),
            "neg_fp_method_total": sum(t_dict[t]["fp"] for t in avail_neg),
            "neg_fp_pr_count": sum(1 for t in avail_neg if t_dict[t]["fp"] > 0),
            "zero_target_pos_fp": {t: t_dict[t]["fp"] for t in zero_pos_tids if t in t_dict},
            "telemetry_task_count": telem_n,
            "telemetry_sums": dict(telem_totals),
        }

    # Evaluate RQ1–RQ5 Contrasts & 2x2 Interactions
    contrast_specs: list[tuple[str, str, tuple[str, ...]]] = [
        ("RQ1_equal_250k", "primary", ("F0_250k", "Native_250k")),
        ("RQ2_370k", "primary", ("F0_plus_370k", "F0_370k")),
        ("RQ3_370k", "primary", ("F1_370k", "R_370k")),
        ("RQ4_370k", "primary", ("F1_plus_370k", "F1_370k")),
        ("RQ5_system_370k", "primary", ("F0_plus_370k", "F1_plus_370k")),
        ("RQ5_interaction_370k", "primary", ("F0_plus_370k", "F0_370k", "F1_plus_370k", "F1_370k")),
        ("RQ2_250k", "secondary_regime", ("F0_plus_250k", "F0_250k")),
        ("RQ5_system_deployed", "secondary_regime", ("F0_plus_250k", "F1_plus_370k")),
        ("RQ5_interaction_deployed", "secondary_regime", ("F0_plus_250k", "F0_250k", "F1_plus_370k", "F1_370k")),
        ("RQ1_cross_budget_ref_only", "exploratory_cross_budget", ("F0_370k", "Native_250k")),
        ("Phase45_timing_system", "exploratory_phase45", ("E_plus_370k", "F1_plus_370k")),
        ("Phase45_timing_interaction", "exploratory_phase45", ("E_plus_370k", "E_370k", "F1_plus_370k", "F1_370k")),
    ]

    contrasts_out: dict[str, dict[str, Any]] = {}
    primary_raw_ps: dict[str, float] = {}

    def _eval_contrast_on_subset(arms_tuple: tuple[str, ...], pos_sub: list[str], neg_sub: list[str]) -> dict[str, Any] | None:
        if any(a not in arm_task_eval for a in arms_tuple):
            return None
        valid_pos = [t for t in pos_sub if all(t in arm_task_eval[a] for a in arms_tuple)]
        valid_neg = [t for t in neg_sub if all(t in arm_task_eval[a] for a in arms_tuple)]
        if not valid_pos and not valid_neg:
            return None

        is_inter = (len(arms_tuple) == 4)

        def _diff_metric(t: str, field: str) -> float:
            if not is_inter:
                a, b = arms_tuple
                return float(arm_task_eval[a][t][field]) - float(arm_task_eval[b][t][field])
            a, b, c, d = arms_tuple
            return (float(arm_task_eval[a][t][field]) - float(arm_task_eval[b][t][field])) - (
                float(arm_task_eval[c][t][field]) - float(arm_task_eval[d][t][field])
            )

        f1_diffs = [_diff_metric(t, "f1") for t in valid_pos]
        p_diffs = [_diff_metric(t, "precision") for t in valid_pos]
        r_diffs = [_diff_metric(t, "recall") for t in valid_pos]
        spec_diffs = [_diff_metric(t, "neg_clean_empty") for t in valid_neg]

        ca = [(arm_task_eval[arms_tuple[0]][t]["tp"], arm_task_eval[arms_tuple[0]][t]["fp"], arm_task_eval[arms_tuple[0]][t]["fn"]) for t in valid_pos]
        cb = [(arm_task_eval[arms_tuple[1]][t]["tp"], arm_task_eval[arms_tuple[1]][t]["fp"], arm_task_eval[arms_tuple[1]][t]["fn"]) for t in valid_pos]
        cc = [(arm_task_eval[arms_tuple[2]][t]["tp"], arm_task_eval[arms_tuple[2]][t]["fp"], arm_task_eval[arms_tuple[2]][t]["fn"]) for t in valid_pos] if is_inter else None
        cd = [(arm_task_eval[arms_tuple[3]][t]["tp"], arm_task_eval[arms_tuple[3]][t]["fp"], arm_task_eval[arms_tuple[3]][t]["fn"]) for t in valid_pos] if is_inter else None

        return {
            "macro_f1": macro_contrast_significance(f1_diffs, task_ids=valid_pos),
            "macro_precision": macro_contrast_significance(p_diffs, task_ids=valid_pos),
            "macro_recall": macro_contrast_significance(r_diffs, task_ids=valid_pos),
            "micro_f1": micro_paired_bootstrap(arm_a_counts=ca, arm_b_counts=cb, arm_c_counts=cc, arm_d_counts=cd),
            "neg_specificity": macro_contrast_significance(spec_diffs, task_ids=valid_neg),
        }

    for cid, family, arms_t in contrast_specs:
        res_policy = _eval_contrast_on_subset(arms_t, pos_policy_tids, neg_tids)
        if res_policy is None:
            continue
        res_common = _eval_contrast_on_subset(arms_t, pos_common_exec_tids, neg_tids)
        all_ok_pos = [
            t for t in pos_common_exec_tids
            if all((t in arm_task_eval[a] and not arm_task_eval[a][t]["has_failure"]) for a in arms_t)
        ]
        all_ok_neg = [
            t for t in neg_tids
            if all((t in arm_task_eval[a] and not arm_task_eval[a][t]["has_failure"]) for a in arms_t)
        ]
        res_all_ok = _eval_contrast_on_subset(arms_t, all_ok_pos, all_ok_neg)
        res_no_mega = _eval_contrast_on_subset(arms_t, pos_no_mega_tids, neg_tids)

        contrasts_out[cid] = {
            "family": family,
            "arms": list(arms_t),
            "policy_denominator": res_policy,
            "common_executable_stage_denominator": res_common,
            "all_compared_arms_ok_intersection": res_all_ok,
            "excluding_3_mega_migrations": res_no_mega,
        }
        if family == "primary" and res_common is not None:
            primary_raw_ps[cid] = float(res_common["macro_f1"]["paired_sign_flip_p_two_sided"])

    holm_map = holm_bonferroni_adjust(primary_raw_ps)
    for cid, adj_p in holm_map.items():
        contrasts_out[cid]["primary_macro_f1_p_holm"] = adj_p

    # 7 Failure-Mode Stratified Breakdown
    strata_breakdown: dict[str, dict[str, Any]] = {}
    all_strata = sorted({s for t in eval_tids for s in task_meta[t]["strata"]})
    for st in all_strata:
        st_tids = [t for t in eval_tids if st in task_meta[t]["strata"]]
        st_arms: dict[str, Any] = {}
        for arm_k, t_dict in sorted(arm_task_eval.items()):
            sub = [t for t in st_tids if t in t_dict]
            if not sub:
                continue
            st_arms[arm_k] = {
                "n_tasks": len(sub),
                "mean_f1": round(sum(t_dict[t]["f1"] for t in sub) / len(sub), 6),
                "tp_sum": sum(t_dict[t]["tp"] for t in sub),
                "fp_sum": sum(t_dict[t]["fp"] for t in sub),
                "fn_sum": sum(t_dict[t]["fn"] for t in sub),
            }
        strata_breakdown[st] = {"task_count": len(st_tids), "arms": st_arms}

    report = {
        "schema": "v53-factorial-evaluation-v1",
        "evaluated_at": now_utc(),
        "task_counts": {
            "total_tasks": len(eval_tids),
            "positive_policy_denominator": len(pos_policy_tids),
            "positive_common_executable_stage": len(pos_common_exec_tids),
            "zero_target_positive_isolated": len(zero_pos_tids),
            "negative_denominator": len(neg_tids),
        },
        "arm_summaries": arm_summaries,
        "contrasts": contrasts_out,
        "holm_bonferroni_primary_family": holm_map,
        "failure_strata_breakdown": strata_breakdown,
    }
    if out_json is not None:
        write_json(out_json, report)
    return report
