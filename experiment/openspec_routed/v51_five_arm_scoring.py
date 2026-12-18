"""v5.1.5 T10a.1-B: Exact five-arm paired scoring, dual-denominator policy accounting, and hand-calc regression.

Strict accounting invariants:
1. Positive (`train_pos157`) and Negative (`train_neg40`) tables are computed separately AND combined.
2. On EVERY task (both positive AND negative!), enforces exact identities:
   - `tp_delta == fn_recovered - tp_lost`
   - `fp_delta == fp_added - fp_removed`
   (Fixes T10a's omission of negative-task FP removal!)
3. Dual denominators for positive Macro F1:
   - `sealed_pos_denom` (diagnostic: sealed positive tasks with non-empty gold)
   - `policy_pos_denom` (fixed `156` per model; unsealed tasks remain in denominator with 0 Stage-2 delta)
   - `zero_target_pos_tasks` reported separately; negative specificity computed on full `policy_neg_denom = 40`.
4. Separately counts `incomplete_or_pending_arms` vs `completed_noop_arms` vs `completed_changed_arms`.
5. Pre-registered paired comparisons:
   - Primary: `S+Repo - S`, `S+Repo+CS - S+Repo`
   - Secondary: `R - P0`, `L - R`, `S - L`, `S+Repo+CS - R`
   with win/tie/loss, Macro F1 delta, TP/FP/FN delta, exact-match & correct-empty damage,
   failures, elapsed time, token status (`COMPLETE`/`PARTIAL`/`MISSING`), and leave-one-max-out sensitivity.
"""
from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
from typing import Any

from .v51_paired_stage2 import FIVE_PAIRED_ARMS, apply_stage2_delta, parse_stage2_delta

PREREGISTERED_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("primary", "S+Repo", "S"),
    ("primary", "S+Repo+CS", "S+Repo"),
    ("secondary", "R", "P0"),
    ("secondary", "L", "R"),
    ("secondary", "S", "L"),
    ("secondary", "S+Repo+CS", "R"),
)

_INCOMPLETE_STATUSES: frozenset[str] = frozenset({"DISPATCHED", "PENDING_RECONCILIATION", "SKIPPED_BUDGET_CAP"})


def _f1(pred: set[str], gold: set[str]) -> float:
    if not gold:
        return 1.0 if not pred else 0.0
    if not pred:
        return 0.0
    inter = len(pred & gold)
    return (2.0 * inter) / (len(pred) + len(gold)) if inter > 0 else 0.0


def score_single_task_arm(
    *,
    task_id: str,
    dataset: str,
    p0: set[str],
    gold: set[str],
    arm_rec: dict[str, Any] | None,
) -> dict[str, Any]:
    """Compute exact per-task TP/FP/FN deltas and accounting identities for one arm (or P0 baseline)."""
    if arm_rec is None:
        p1 = set(p0)
        status = "BASELINE_P0"
        fallback = False
        failure = None
        elapsed = 0.0
        usage = None
    else:
        status = str(arm_rec.get("status") or "COMPLETED")
        p1 = set(arm_rec.get("p1") if "p1" in arm_rec else p0)
        fallback = bool(arm_rec.get("fallback_to_p0"))
        failure = arm_rec.get("failure_reason")
        elapsed = arm_rec.get("elapsed_seconds")
        usage = arm_rec.get("usage")

    tp_p0 = len(p0 & gold)
    tp_p1 = len(p1 & gold)
    fp_p0 = len(p0 - gold)
    fp_p1 = len(p1 - gold)

    fn_recovered = len((p1 - p0) & gold)
    tp_lost = len((p0 - p1) & gold)
    fp_added = len((p1 - p0) - gold)
    fp_removed = len((p0 - p1) - gold)

    tp_delta = tp_p1 - tp_p0
    fp_delta = fp_p1 - fp_p0

    # Hard accounting identity check on EVERY task (positive AND negative)!
    assert tp_delta == fn_recovered - tp_lost, f"{task_id}: tp_delta({tp_delta}) != fn_rec({fn_recovered}) - tp_lost({tp_lost})"
    assert fp_delta == fp_added - fp_removed, f"{task_id}: fp_delta({fp_delta}) != fp_add({fp_added}) - fp_rem({fp_removed})"

    is_incomplete = status in _INCOMPLETE_STATUSES
    is_completed_noop = (status == "COMPLETED") and (p1 == p0)
    is_completed_changed = (status == "COMPLETED") and (p1 != p0)

    is_neg = (dataset == "train_neg40") or (len(gold) == 0)
    f1_p0 = _f1(p0, gold) if not is_neg else None
    f1_p1 = _f1(p1, gold) if not is_neg else None
    f1_delta = (f1_p1 - f1_p0) if (f1_p0 is not None and f1_p1 is not None) else 0.0

    exact_match_damaged = int((not is_neg) and (p0 == gold) and (p1 != gold))
    correct_empty_damaged = int(is_neg and (len(p0) == 0) and (len(p1) > 0))
    wrong_empty_fixed = int(is_neg and (len(p0) > 0) and (len(p1) == 0))
    neg_clean_p1 = int(is_neg and (len(p1) == 0))

    usage_status = (usage or {}).get("usage_status") if isinstance(usage, dict) else "MISSING"
    total_tok = None
    if isinstance(usage, dict) and isinstance(usage.get("input_tokens"), int) and isinstance(usage.get("output_tokens"), int):
        total_tok = int(usage["input_tokens"]) + int(usage["output_tokens"])

    return {
        "task_id": task_id,
        "dataset": dataset,
        "is_neg": is_neg,
        "status": status,
        "is_incomplete": int(is_incomplete),
        "is_completed_noop": int(is_completed_noop),
        "is_completed_changed": int(is_completed_changed),
        "fallback_to_p0": int(fallback),
        "has_failure": int(bool(failure)),
        "tp_p0": tp_p0,
        "tp_p1": tp_p1,
        "tp_delta": tp_delta,
        "fp_p0": fp_p0,
        "fp_p1": fp_p1,
        "fp_delta": fp_delta,
        "fn_recovered": fn_recovered,
        "tp_lost": tp_lost,
        "fp_added": fp_added,
        "fp_removed": fp_removed,
        "f1_p0": f1_p0,
        "f1_p1": f1_p1,
        "f1_delta": f1_delta,
        "exact_match_damaged": exact_match_damaged,
        "correct_empty_damaged": correct_empty_damaged,
        "wrong_empty_fixed": wrong_empty_fixed,
        "neg_clean_p1": neg_clean_p1,
        "elapsed_seconds": float(elapsed) if isinstance(elapsed, (int, float)) else None,
        "usage_status": usage_status,
        "total_tokens": total_tok,
    }


def evaluate_five_arm_runs(
    *,
    run_rows: list[dict[str, Any]],
    labels_by_tid: dict[str, set[str]],
    policy_pos_denom: int = 156,
    policy_neg_denom: int = 40,
    unsealed_neg_clean_count: int = 0,
) -> dict[str, Any]:
    """Compute Positive, Negative, Combined arm tables and pre-registered paired comparisons."""
    arms_with_p0: tuple[str, ...] = ("P0", *FIVE_PAIRED_ARMS)
    per_arm_task_scores: dict[str, list[dict[str, Any]]] = {a: [] for a in arms_with_p0}
    zero_target_pos_tids: list[str] = []

    for row in run_rows:
        tid = str(row["task_id"])
        dset = str(row.get("dataset") or "train_pos157")
        p0 = set(row.get("canonical_p0") or [])
        gold = set(labels_by_tid.get(tid) or ()) if dset == "train_pos157" else set()
        if dset == "train_pos157" and not gold:
            zero_target_pos_tids.append(tid)
            continue

        arms_map = row.get("arms") or {}
        per_arm_task_scores["P0"].append(
            score_single_task_arm(task_id=tid, dataset=dset, p0=p0, gold=gold, arm_rec=None)
        )
        for arm in FIVE_PAIRED_ARMS:
            per_arm_task_scores[arm].append(
                score_single_task_arm(task_id=tid, dataset=dset, p0=p0, gold=gold, arm_rec=arms_map.get(arm))
            )

    def _agg(rows_sub: list[dict[str, Any]], *, kind: str) -> dict[str, Any]:
        n = len(rows_sub)
        tp_d = sum(r["tp_delta"] for r in rows_sub)
        fp_d = sum(r["fp_delta"] for r in rows_sub)
        fn_r = sum(r["fn_recovered"] for r in rows_sub)
        tp_l = sum(r["tp_lost"] for r in rows_sub)
        fp_a = sum(r["fp_added"] for r in rows_sub)
        fp_r = sum(r["fp_removed"] for r in rows_sub)
        assert tp_d == fn_r - tp_l
        assert fp_d == fp_a - fp_r

        out: dict[str, Any] = {
            "slice_kind": kind,
            "tasks": n,
            "incomplete_or_pending": sum(r["is_incomplete"] for r in rows_sub),
            "completed_noop": sum(r["is_completed_noop"] for r in rows_sub),
            "completed_changed": sum(r["is_completed_changed"] for r in rows_sub),
            "fallbacks_to_p0": sum(r["fallback_to_p0"] for r in rows_sub),
            "failures": sum(r["has_failure"] for r in rows_sub),
            "tp_delta": tp_d,
            "fp_delta": fp_d,
            "fn_recovered": fn_r,
            "tp_lost": tp_l,
            "fp_added": fp_a,
            "fp_removed": fp_r,
            "exact_match_damaged": sum(r["exact_match_damaged"] for r in rows_sub),
            "correct_empty_damaged": sum(r["correct_empty_damaged"] for r in rows_sub),
            "wrong_empty_fixed": sum(r["wrong_empty_fixed"] for r in rows_sub),
        }
        if kind == "positive":
            f1_p0_s = sum(r["f1_p0"] for r in rows_sub if r["f1_p0"] is not None)
            f1_p1_s = sum(r["f1_p1"] for r in rows_sub if r["f1_p1"] is not None)
            f1_d_s = sum(r["f1_delta"] for r in rows_sub)
            out["sealed_pos_denom"] = n
            out["policy_pos_denom"] = policy_pos_denom
            out["macro_f1_p0_sealed_pct"] = round(100.0 * f1_p0_s / max(1, n), 4)
            out["macro_f1_p1_sealed_pct"] = round(100.0 * f1_p1_s / max(1, n), 4)
            out["macro_f1_delta_sealed_pp"] = round(100.0 * f1_d_s / max(1, n), 4)
            out["macro_f1_delta_policy_pp"] = round(100.0 * f1_d_s / max(1, policy_pos_denom), 4)
        elif kind == "negative":
            clean_p1 = sum(r["neg_clean_p1"] for r in rows_sub)
            out["neg_clean_p1"] = clean_p1
            out["sealed_neg_specificity_pct"] = round(100.0 * clean_p1 / max(1, n), 2) if n else None
            out["policy_neg_denom"] = policy_neg_denom
            out["policy_neg_specificity_pct"] = round(100.0 * (clean_p1 + unsealed_neg_clean_count) / max(1, policy_neg_denom), 2)
        return out

    arm_tables: dict[str, dict[str, dict[str, Any]]] = {"positive": {}, "negative": {}, "combined": {}}
    for arm in arms_with_p0:
        all_r = per_arm_task_scores[arm]
        pos_r = [r for r in all_r if not r["is_neg"]]
        neg_r = [r for r in all_r if r["is_neg"]]
        arm_tables["positive"][arm] = _agg(pos_r, kind="positive")
        arm_tables["negative"][arm] = _agg(neg_r, kind="negative")
        arm_tables["combined"][arm] = _agg(all_r, kind="combined")

    # Pre-registered paired comparisons
    pairwise_reports: list[dict[str, Any]] = []
    for tier, arm_a, arm_b in PREREGISTERED_PAIRS:
        by_tid_a = {r["task_id"]: r for r in per_arm_task_scores[arm_a]}
        by_tid_b = {r["task_id"]: r for r in per_arm_task_scores[arm_b]}
        common_tids = sorted(set(by_tid_a.keys()) & set(by_tid_b.keys()))
        pos_deltas: list[tuple[str, float]] = []
        wins = ties = losses = 0
        tp_diff = fp_diff = fn_diff = em_dmg_diff = ce_dmg_diff = 0
        fail_a = fail_b = 0
        elap_a = elap_b = 0.0
        tok_comp_a = tok_miss_a = 0
        for tid in common_tids:
            ra, rb = by_tid_a[tid], by_tid_b[tid]
            tp_diff += ra["tp_delta"] - rb["tp_delta"]
            fp_diff += ra["fp_delta"] - rb["fp_delta"]
            fn_diff += ra["fn_recovered"] - rb["fn_recovered"]
            em_dmg_diff += ra["exact_match_damaged"] - rb["exact_match_damaged"]
            ce_dmg_diff += ra["correct_empty_damaged"] - rb["correct_empty_damaged"]
            fail_a += ra["has_failure"]
            fail_b += rb["has_failure"]
            if ra["elapsed_seconds"] is not None:
                elap_a += ra["elapsed_seconds"]
            if rb["elapsed_seconds"] is not None:
                elap_b += rb["elapsed_seconds"]
            if ra["usage_status"] == "COMPLETE":
                tok_comp_a += 1
            elif ra["usage_status"] == "MISSING":
                tok_miss_a += 1
            if not ra["is_neg"]:
                d = (ra["f1_p1"] or 0.0) - (rb["f1_p1"] or 0.0)
                pos_deltas.append((tid, d))
                if d > 1e-12:
                    wins += 1
                elif d < -1e-12:
                    losses += 1
                else:
                    ties += 1
        sum_d = sum(d for _, d in pos_deltas)
        max_tid, max_d = max(pos_deltas, key=lambda x: x[1]) if pos_deltas else ("", 0.0)
        lomo_d = sum_d - max_d if pos_deltas else 0.0
        n_pos = len(pos_deltas)
        pairwise_reports.append({
            "tier": tier,
            "comparison": f"{arm_a} - {arm_b}",
            "arm_a": arm_a,
            "arm_b": arm_b,
            "pos_tasks": n_pos,
            "wins": wins,
            "ties": ties,
            "losses": losses,
            "macro_f1_delta_sealed_pp": round(100.0 * sum_d / max(1, n_pos), 4),
            "macro_f1_delta_policy_pp": round(100.0 * sum_d / max(1, policy_pos_denom), 4),
            "leave_one_max_out_policy_pp": round(100.0 * lomo_d / max(1, policy_pos_denom), 4),
            "max_single_task_id": max_tid,
            "max_single_task_delta_pp": round(100.0 * max_d / max(1, policy_pos_denom), 4),
            "tp_delta_diff": tp_diff,
            "fp_delta_diff": fp_diff,
            "fn_recovered_diff": fn_diff,
            "exact_match_damage_diff": em_dmg_diff,
            "correct_empty_damage_diff": ce_dmg_diff,
            "failures_a": fail_a,
            "failures_b": fail_b,
            "elapsed_sum_a_sec": round(elap_a, 3),
            "elapsed_sum_b_sec": round(elap_b, 3),
            "token_complete_a": tok_comp_a,
            "token_missing_a": tok_miss_a,
        })

    return {
        "zero_target_pos_tasks": zero_target_pos_tids,
        "arm_tables": arm_tables,
        "pairwise_comparisons": pairwise_reports,
        "per_arm_task_scores": per_arm_task_scores,
    }


def run_hand_calculated_scoring_regression(workspace_dir: Path, output_csv: Path | None = None) -> dict[str, Any]:
    """Run all 7 hand-calculated scoring regression cases (positive + negative) and verify exact expected values."""
    (workspace_dir / "tests").mkdir(parents=True, exist_ok=True)
    (workspace_dir / "tests/test_reg.py").write_text(
        "def test_t1(): assert 1\n"
        "def test_t2(): assert 1\n"
        "def test_fp1(): assert 1\n",
        encoding="utf-8",
    )
    t1 = "tests/test_reg.py::test_t1"
    t2 = "tests/test_reg.py::test_t2"
    fp1 = "tests/test_reg.py::test_fp1"

    cases = [
        # (case_id, dataset, p0, gold, raw_response, failure_reason, expected_dict)
        ("1_pos_add_and_remove", "train_pos157", [t1, fp1], {t1, t2}, json.dumps({"add": [t2], "remove": [fp1]}), None, {"tp_delta": 1, "fp_delta": -1, "fn_recovered": 1, "fp_removed": 1, "tp_lost": 0, "fp_added": 0}),
        ("2_neg_empty_damaged", "train_neg40", [], set(), json.dumps({"add": [fp1], "remove": []}), None, {"tp_delta": 0, "fp_delta": 1, "fp_added": 1, "fp_removed": 0, "correct_empty_damaged": 1}),
        ("3_neg_wrong_empty_fixed", "train_neg40", [fp1], set(), json.dumps({"add": [], "remove": [fp1]}), None, {"tp_delta": 0, "fp_delta": -1, "fp_added": 0, "fp_removed": 1, "wrong_empty_fixed": 1}),
        ("4_pos_invalid_id_dropped", "train_pos157", [t1], {t1, t2}, json.dumps({"add": ["tests/test_reg.py::does_not_exist"], "remove": []}), None, {"tp_delta": 0, "fp_delta": 0, "is_completed_noop": 1}),
        ("5_pos_conflict_canceled", "train_pos157", [t1], {t1}, json.dumps({"add": [t1], "remove": [t1]}), None, {"tp_delta": 0, "fp_delta": 0, "is_completed_noop": 1}),
        ("6_pos_timeout_fallback", "train_pos157", [t1], {t1, t2}, "", "timeout_900s", {"tp_delta": 0, "fp_delta": 0, "fallback_to_p0": 1, "has_failure": 1}),
        ("7_pos_noop", "train_pos157", [t1], {t1}, json.dumps({"add": [], "remove": []}), None, {"tp_delta": 0, "fp_delta": 0, "is_completed_noop": 1}),
    ]

    reg_rows: list[dict[str, Any]] = []
    all_ok = True
    for cid, dset, p0, gold, raw_resp, fail_r, exp in cases:
        delta, perr = (None, fail_r) if fail_r else parse_stage2_delta(raw_resp)
        merged = apply_stage2_delta(repo_root=workspace_dir, canonical_p0=p0, delta=(None if perr else delta))
        arm_rec = {
            "status": "COMPLETED",
            "p1": merged["p1"],
            "fallback_to_p0": merged["fallback_to_p0"],
            "failure_reason": fail_r or perr,
            "elapsed_seconds": 1.0,
            "usage": {"usage_status": "COMPLETE", "input_tokens": 100, "output_tokens": 20},
        }
        sc = score_single_task_arm(task_id=cid, dataset=dset, p0=set(p0), gold=gold, arm_rec=arm_rec)
        matched = all(sc[k] == v for k, v in exp.items())
        all_ok = all_ok and matched
        reg_rows.append({
            "case_id": cid,
            "dataset": dset,
            "tp_delta": sc["tp_delta"],
            "fp_delta": sc["fp_delta"],
            "fn_recovered": sc["fn_recovered"],
            "tp_lost": sc["tp_lost"],
            "fp_added": sc["fp_added"],
            "fp_removed": sc["fp_removed"],
            "correct_empty_damaged": sc["correct_empty_damaged"],
            "wrong_empty_fixed": sc["wrong_empty_fixed"],
            "fallback_to_p0": sc["fallback_to_p0"],
            "is_completed_noop": sc["is_completed_noop"],
            "hand_calc_matched": matched,
        })

    if output_csv is not None:
        output_csv.parent.mkdir(parents=True, exist_ok=True)
        with output_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(reg_rows[0].keys()))
            w.writeheader()
            w.writerows(reg_rows)

    return {"passed": all_ok, "cases_checked": len(reg_rows), "rows": reg_rows}
