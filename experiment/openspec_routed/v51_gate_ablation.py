"""v5.1.5 T7c.0–T7c.1: Exact C0 replay and scoring/calibration ablation (C0, C1, C2, C3).

Strict invariants:
1. T7c.0 (`run_t7c0_exact_replay`):
   - Replays C0 on T6b `selected-candidates.jsonl` (`B0`, `k=8`, `8 KiB`, `b40`) and asserts
     exact reproduction of `71/197` & `78/196` and `4.0683 / 6.9876 pp` (4 decimals).
   - Fails closed on missing rendered locations, duplicate decisions, cross-fold tasks, or missing features.
2. T7c.1 (`run_t7c1_calibration_ablation`):
   - Fixes candidate order, eligibility rules, base ranker (`B0`), and input facts across `C0 / C1 / C2 / C3`:
     - `C0`: in-fold training scores + unified threshold
     - `C1`: inner leave-one-repo-out OOF training scores + unified threshold (`C1 - C0` isolates calibration)
     - `C2`: in-fold training scores + per-entry thresholds via pre-registered single-entry shift grid (`C2 - C0`)
     - `C3`: inner LORO OOF training scores + per-entry thresholds (`C3` vs `C1`/`C2` isolates combination)
   - Zero leakage: when scoring inner repo `r_in` inside a 6-repo training fold, `r_in` labels are
     NEVER used for normalization, L2 selection, reference distribution, or threshold selection.
   - Outputs: `gate-c0-replay.json`, `gate-oof-by-task.csv`, `gate-ablation.csv`, `gate-ablation-breakdown.csv`,
     and `gate-ablation-summary.md`.
"""
from __future__ import annotations

import argparse
import bisect
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_oracle_analysis import _set_metrics, compute_five_oracles
from .v51_ranker import DualPoolRanker, mix_ranked_candidates
from .v51_review_gate import FrozenReviewGate, compute_task_gate_raw_scores

# Pre-registered finite single-entry threshold shift grid (frozen before held-out evaluation)
PER_ENTRY_SHIFTS: tuple[float, ...] = (-0.25, -0.15, -0.05, 0.0, 0.05, 0.15, 0.25)
INNER_L2_GRID: tuple[float, ...] = (1.0, 10.0, 50.0)
BUDGET_TIERS: tuple[tuple[str, float], ...] = (("b30", 0.30), ("b40", 0.40), ("b50", 0.50))
WIDTHS_K_T7C: tuple[int, ...] = (6, 8, 12)


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def _empirical_pct(sorted_ref: list[float], val: float | None) -> float:
    """Frozen tie & empty-reference rule: empty ref -> 0.0; ties use bisect_right."""
    if val is None or not sorted_ref:
        return 0.0
    return bisect.bisect_right(sorted_ref, val) / len(sorted_ref)


def _eval_task_with_entry_thresholds(
    *,
    gate_rec: dict[str, Any],
    ref_empty: list[float],
    ref_add: list[float],
    ref_review: list[float],
    thr_empty: float,
    thr_add: float,
    thr_review: float,
) -> dict[str, Any]:
    """Evaluate one task under per-entry thresholds `(thr_empty, thr_add, thr_review)` with union trigger semantics."""
    specs = (
        ("G-empty", "g_empty_score", "g_empty_cands", ref_empty, thr_empty),
        ("G-add", "g_add_score", "g_add_cands", ref_add, thr_add),
        ("G-review", "g_review_score", "g_review_cands", ref_review, thr_review),
    )
    entries: dict[str, dict[str, Any]] = {}
    for ename, skey, ckey, ref_dist, thr in specs:
        raw_s = gate_rec.get(skey)
        cands = list(gate_rec.get(ckey) or [])
        elig = (raw_s is not None) and (len(cands) > 0)
        pct = _empirical_pct(ref_dist, raw_s) if elig else 0.0
        passed = bool(elig and pct > 0.0 and pct >= thr)
        entries[ename] = {
            "eligible": elig,
            "raw_score": None if raw_s is None else float(raw_s),
            "ref_size": len(ref_dist),
            "percentile": float(pct),
            "threshold": float(thr),
            "passed": passed,
        }

    eligible_entries = [e for e, info in entries.items() if info["eligible"]]
    passed_entries = [e for e, info in entries.items() if info["passed"]]
    triggered = len(passed_entries) > 0
    if triggered:
        # Pick highest-percentile passing entry as winning label (union: task counted once!)
        win_entry = max(passed_entries, key=lambda e: (entries[e]["percentile"], e))
        win_pct = entries[win_entry]["percentile"]
        block_reason = "triggered"
    else:
        win_entry = "none"
        win_pct = max((entries[e]["percentile"] for e in eligible_entries), default=0.0)
        if not eligible_entries:
            block_reason = "no_eligible_candidate"
        elif all(entries[e]["ref_size"] == 0 for e in eligible_entries):
            block_reason = "empty_reference_dist"
        elif all(entries[e]["percentile"] <= 0.0 for e in eligible_entries):
            block_reason = "zero_percentile_score"
        else:
            block_reason = "below_budget_threshold"

    return {
        "eligible_only_trigger": len(eligible_entries) > 0,
        "triggered": triggered,
        "winning_entry": win_entry,
        "task_percentile": float(win_pct),
        "block_reason": block_reason,
        "entries": entries,
    }


def _fit_inner_oof_scores_for_outer_fold(args_tuple: tuple[Any, ...]) -> tuple[str, dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]], dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]]]:
    """Compute BOTH in-fold training scores (`C0/C2`) and strict inner-LORO OOF scores (`C1/C3`) for one outer fold."""
    held_out_repo, outer_repos, tr_bundles, frozen_outer_l2 = args_tuple
    inner_repos = [r for r in outer_repos if r != held_out_repo]

    # 1. In-fold scores (reproduces C0 exactly using frozen outer L2)
    rk_outer = DualPoolRanker(pack="B0", l2=float(frozen_outer_l2)).fit(task_bundles=tr_bundles)
    infold_scores: dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]] = {
        (b["model"], b["task_id"]): rk_outer.score_task_rows(b["rows"])
        for b in tr_bundles
    }

    # 2. Inner-LORO OOF scores: for each inner repo `r_in`, fit strictly on the 5 repos != r_in
    #    (select inner L2 strictly via nested 4-vs-1 CV on those 5 repos — zero leakage from r_in!)
    inner_oof_scores: dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]] = {}
    for r_in in inner_repos:
        sub_tr = [b for b in tr_bundles if b["repo"] != r_in]
        sub_va = [b for b in tr_bundles if b["repo"] == r_in]
        sub_repos = [r for r in inner_repos if r != r_in]

        # Select inner L2 strictly on sub_tr (4-vs-1 across sub_repos)
        best_l2 = INNER_L2_GRID[1]
        best_gain = -1e9
        for l2_cand in INNER_L2_GRID:
            g_sum = 0.0
            n_p = 0
            for r_val2 in sub_repos:
                tr2 = [b for b in sub_tr if b["repo"] != r_val2]
                va2 = [b for b in sub_tr if b["repo"] == r_val2 and b["is_positive"]]
                if not tr2 or not va2:
                    continue
                rk2 = DualPoolRanker(pack="B0", l2=l2_cand).fit(task_bundles=tr2)
                for b in va2:
                    a_s, r_s = rk2.score_task_rows(b["rows"])
                    disp = [r["test_id"] for r in mix_ranked_candidates(task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=8)]
                    _, _, _, bf1 = _set_metrics(b["p0_set"], b["gold_set"])
                    jf1 = _set_metrics(compute_five_oracles(b["p0_set"], b["gold_set"], disp)["Joint"], b["gold_set"])[3]
                    g_sum += (jf1 - bf1)
                    n_p += 1
            avg_g = g_sum / max(1, n_p)
            if avg_g > best_gain + 1e-12:
                best_gain = avg_g
                best_l2 = l2_cand

        rk_in = DualPoolRanker(pack="B0", l2=best_l2).fit(task_bundles=sub_tr)
        for b in sub_va:
            inner_oof_scores[(b["model"], b["task_id"])] = rk_in.score_task_rows(b["rows"])

    return held_out_repo, infold_scores, inner_oof_scores


def _select_per_entry_thresholds_on_train(
    *,
    train_items: list[dict[str, Any]],
    ref_empty: list[float],
    ref_add: list[float],
    ref_review: list[float],
    base_unified_thr: float,
    budget: float,
) -> tuple[float, float, float]:
    """Select per-entry thresholds `(t_empty, t_add, t_review)` strictly on training items via single-entry shift grid."""
    # Build pre-registered candidate triples moving ONE entry at a time
    candidates: list[tuple[float, float, float, float]] = []
    seen: set[tuple[float, float, float]] = set()

    def _add(te: float, ta: float, tr: float, shift_mag: float) -> None:
        key = (
            round(max(1e-9, min(1.0, te)), 9),
            round(max(1e-9, min(1.0, ta)), 9),
            round(max(1e-9, min(1.0, tr)), 9),
        )
        if key not in seen:
            seen.add(key)
            candidates.append((key[0], key[1], key[2], shift_mag))

    _add(base_unified_thr, base_unified_thr, base_unified_thr, 0.0)
    for d in PER_ENTRY_SHIFTS:
        if d == 0.0:
            continue
        _add(base_unified_thr + d, base_unified_thr, base_unified_thr, abs(d))
        _add(base_unified_thr, base_unified_thr + d, base_unified_thr, abs(d))
        _add(base_unified_thr, base_unified_thr, base_unified_thr + d, abs(d))

    n_all = max(1, len(train_items))
    best_feasible: tuple[float, float, float, float, float, float] | None = None  # (gain, -neg_rate, -shift, te, ta, tr)
    best_fallback: tuple[float, float, float, float, float, float] | None = None

    for te, ta, tr, smag in candidates:
        trig_all = 0
        neg_empty_all = 0
        neg_empty_trig = 0
        gain_sum = 0.0
        for it in train_items:
            ev = _eval_task_with_entry_thresholds(
                gate_rec=it["gate_rec"],
                ref_empty=ref_empty,
                ref_add=ref_add,
                ref_review=ref_review,
                thr_empty=te,
                thr_add=ta,
                thr_review=tr,
            )
            if ev["triggered"]:
                trig_all += 1
                gain_sum += it["pr_weight"] * it["delta_joint_f1"]
            if it["is_neg_empty"]:
                neg_empty_all += 1
                if ev["triggered"]:
                    neg_empty_trig += 1
        trig_rate = trig_all / n_all
        neg_rate = neg_empty_trig / max(1, neg_empty_all)
        score_tuple = (round(gain_sum, 9), -round(neg_rate, 6), -round(smag, 6), te, ta, tr)
        if trig_rate <= budget + 1e-9:
            if best_feasible is None or score_tuple[:3] > best_feasible[:3]:
                best_feasible = score_tuple
        if best_fallback is None or (-abs(trig_rate - budget), score_tuple[0]) > (-abs(best_fallback[0]), best_fallback[1]):
            best_fallback = (abs(trig_rate - budget), gain_sum, -smag, te, ta, tr)

    if best_feasible is not None:
        return best_feasible[3], best_feasible[4], best_feasible[5]
    assert best_fallback is not None
    return best_fallback[3], best_fallback[4], best_fallback[5]


def run_t7c0_t7c1_ablation(
    *,
    public_features_jsonl: Path,
    ranked_oof_jsonl: Path,
    selected_candidates_jsonl: Path,
    frozen_folds_json: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
    widths_k: tuple[int, ...] = WIDTHS_K_T7C,
    expect_c0_b40_counts: dict[str, int] | None = None,
    expect_c0_b40_pp: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Execute T7c.0 exact C0 replay and T7c.1 C0/C1/C2/C3 calibration & threshold ablation."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)
    folds_doc = read_json(frozen_folds_json)
    outer_repos: list[str] = list(folds_doc["outer_repos"])
    l2_b0_by_fold: dict[str, float] = dict((folds_doc.get("selected_l2_by_pack_and_fold") or {}).get("B0") or {})

    # Load public features
    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    feat_by_mtt: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        mt = (str(r["model_profile"]), str(r["task_id"]))
        feats_by_mt[mt].append(r)
        feat_by_mtt[(mt[0], mt[1], str(r["test_id"]))] = r

    # Load ranked-oof.jsonl for B0 (with cross-fold consistency assertion!)
    oof_b0_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    fold_by_tid: dict[str, str] = {}
    for ln in ranked_oof_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if str(r["ranker"]) != "B0":
            continue
        key = (str(r["model"]), str(r["task_id"]))
        if key in oof_b0_by_mt:
            raise ValueError(f"Duplicate B0 OOF record for {key}")
        oof_b0_by_mt[key] = r
        tid = str(r["task_id"])
        fld = str(r["fold"])
        if tid in fold_by_tid and fold_by_tid[tid] != fld:
            raise ValueError(f"Cross-fold mismatch for task {tid}: {fold_by_tid[tid]} vs {fld}")
        fold_by_tid[tid] = fld

    # Load T6b rendered 8 KiB selected-candidates.jsonl for B0 (fail-closed on duplicates!)
    sel_b0_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if str(r["ranker"]) != "B0" or int(r["max_bytes"]) != 8192:
            continue
        key = (str(r["model"]), str(r["task_id"]), int(r["k"]))
        if key in sel_b0_by_mtk:
            raise ValueError(f"Duplicate selected-candidates record for {key}")
        sel_b0_by_mtk[key] = r

    # Build canonical tasks and training bundles
    all_tasks_by_model: dict[str, list[dict[str, Any]]] = {}
    train_bundles_all: list[dict[str, Any]] = []
    sealed_models_per_tid: dict[str, int] = defaultdict(int)
    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    splits_by_m: dict[str, dict[str, str]] = {}

    for m in models:
        m_s1 = stage1_root / m
        seals_by_m[m] = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        sp: dict[str, str] = {}
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    sp[tgt["task_id"]] = sname
        splits_by_m[m] = sp
        for tid, srec in seals_by_m[m].items():
            if srec.get("sealed") is True:
                sealed_models_per_tid[tid] += 1

    for m in models:
        t_list: list[dict[str, Any]] = []
        for tid in sorted(splits_by_m[m].keys()):
            sname = splits_by_m[m][tid]
            srec = seals_by_m[m][tid]
            is_sealed = bool(srec.get("sealed"))
            p0_set = set(srec.get("canonical_p0") or []) if is_sealed else set()
            if sname == "train_pos157":
                lv = all_labels.get(tid)
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
            else:
                g_set = set()
            is_pos = (sname == "train_pos157" and len(g_set) > 0)
            is_neg = (sname == "train_neg40")
            is_zero = (sname == "train_pos157" and len(g_set) == 0)
            rows = sorted(feats_by_mt.get((m, tid)) or [], key=lambda r: (int(r["raw_deep_rank"]), r["test_id"]))
            # T7c.0 fail-closed check: every sealed task MUST exist in selected-candidates for all widths_k
            if is_sealed:
                for kv in widths_k:
                    if (m, tid, kv) not in sel_b0_by_mtk:
                        raise KeyError(f"Missing T6b selected-candidates entry for {(m, tid, kv)}")
                    for cid in sel_b0_by_mtk[(m, tid, kv)]["displayed_candidate_ids"]:
                        if (m, tid, cid) not in feat_by_mtt:
                            raise KeyError(f"Missing public-features row for displayed candidate {(m, tid, cid)}")
            rec = {
                "model": m,
                "task_id": tid,
                "dataset": sname,
                "repo": _task_repo(tid),
                "fold": fold_by_tid.get(tid, _task_repo(tid)),
                "sealed": is_sealed,
                "is_positive": is_pos,
                "is_negative": is_neg,
                "is_zero_target": is_zero,
                "p0_set": p0_set,
                "gold_set": g_set,
                "rows": rows,
                "pr_weight": 1.0 / max(1, sealed_models_per_tid.get(tid, 1)),
            }
            t_list.append(rec)
            if is_sealed and (is_pos or is_neg):
                train_bundles_all.append(rec)
        all_tasks_by_model[m] = t_list

    # Fit in-fold (C0/C2) and strict inner-LORO OOF (C1/C3) training scores per outer fold in parallel
    jobs = [
        (held_out_repo, outer_repos, [b for b in train_bundles_all if b["repo"] != held_out_repo], l2_b0_by_fold.get(held_out_repo, 10.0))
        for held_out_repo in outer_repos
    ]
    if len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(7, len(jobs))) as pool:
            fold_res = list(pool.map(_fit_inner_oof_scores_for_outer_fold, jobs))
    else:
        fold_res = [_fit_inner_oof_scores_for_outer_fold(j) for j in jobs]

    infold_by_fold = {repo: inf_s for repo, inf_s, _ in fold_res}
    inner_oof_by_fold = {repo: oof_s for repo, _, oof_s in fold_res}

    ablation_rows: list[dict[str, Any]] = []
    breakdown_rows: list[dict[str, Any]] = []
    oof_task_rows: list[dict[str, Any]] = []
    c0_replay_summary: dict[str, Any] = {}

    for k in widths_k:
        # Prepare training-fold gate calibration objects per outer fold for both `infold` (C0/C2) and `inner_oof` (C1/C3)
        calib_by_fold: dict[tuple[str, str], dict[str, Any]] = {}
        for held_out_repo in outer_repos:
            tr_bundles = [b for b in train_bundles_all if b["repo"] != held_out_repo]
            for src_name, scores_map in (("infold", infold_by_fold[held_out_repo]), ("inner_oof", inner_oof_by_fold[held_out_repo])):
                tr_gate_recs: list[dict[str, Any]] = []
                tr_items: list[dict[str, Any]] = []
                for b in tr_bundles:
                    a_s, r_s = scores_map[(b["model"], b["task_id"])]
                    chosen_tr = mix_ranked_candidates(task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=k, add_only=False)
                    grec = compute_task_gate_raw_scores(
                        displayed_rows=chosen_tr,
                        p0_is_empty=(len(b["p0_set"]) == 0),
                        add_scores=a_s,
                        review_scores=r_s,
                    )
                    tr_gate_recs.append(grec)
                    if b["is_positive"]:
                        _, _, _, bf1 = _set_metrics(b["p0_set"], b["gold_set"])
                        disp_ids = [r["test_id"] for r in chosen_tr]
                        jf1 = _set_metrics(compute_five_oracles(b["p0_set"], b["gold_set"], disp_ids)["Joint"], b["gold_set"])[3]
                        dj = jf1 - bf1
                    else:
                        dj = 0.0
                    tr_items.append({
                        "gate_rec": grec,
                        "pr_weight": b["pr_weight"],
                        "delta_joint_f1": dj,
                        "is_neg_empty": bool(b["is_negative"] and len(b["p0_set"]) == 0),
                    })
                fg = FrozenReviewGate().fit(tr_gate_recs)
                per_entry_thrs: dict[str, tuple[float, float, float]] = {}
                for b_lbl, b_val in BUDGET_TIERS:
                    base_thr = fg.budget_thresholds[b_val]
                    per_entry_thrs[b_lbl] = _select_per_entry_thresholds_on_train(
                        train_items=tr_items,
                        ref_empty=fg.ref_empty,
                        ref_add=fg.ref_add,
                        ref_review=fg.ref_review,
                        base_unified_thr=base_thr,
                        budget=b_val,
                    )
                calib_by_fold[(held_out_repo, src_name)] = {
                    "gate": fg,
                    "per_entry_thrs": per_entry_thrs,
                }

        # Evaluate C0, C1, C2, C3 on held-out OOF predictions using T6b 8 KiB rendered lists
        group_specs = (
            ("C0", "infold", False),
            ("C1", "inner_oof", False),
            ("C2", "infold", True),
            ("C3", "inner_oof", True),
        )

        for m in models:
            pos_tasks = [t for t in all_tasks_by_model[m] if t["is_positive"]]
            neg_tasks = [t for t in all_tasks_by_model[m] if t["is_negative"]]
            zero_tasks = [t for t in all_tasks_by_model[m] if t["is_zero_target"]]
            sealed_all = [t for t in all_tasks_by_model[m] if t["sealed"]]
            n_pos = len(pos_tasks)

            # Precompute rendered displayed rows & raw OOF gate records for every sealed task
            raw_gate_by_tid: dict[str, dict[str, Any]] = {}
            task_oracles_by_tid: dict[str, tuple[float, float, float, bool]] = {}
            for t in sealed_all:
                tid = t["task_id"]
                disp_ids = list(sel_b0_by_mtk[(m, tid, k)]["displayed_candidate_ids"])
                d_rows = [feat_by_mtt[(m, tid, cid)] for cid in disp_ids]
                oof_cands = (oof_b0_by_mt.get((m, tid)) or {}).get("candidates") or []
                a_s = {c["test_id"]: float(c["add_score"]) for c in oof_cands}
                r_s = {c["test_id"]: float(c["review_score"]) for c in oof_cands}
                raw_gate_by_tid[tid] = compute_task_gate_raw_scores(
                    displayed_rows=d_rows,
                    p0_is_empty=(len(t["p0_set"]) == 0),
                    add_scores=a_s,
                    review_scores=r_s,
                )
                if t["is_positive"]:
                    p0_s, g_s = t["p0_set"], t["gold_set"]
                    _, _, _, bf1 = _set_metrics(p0_s, g_s)
                    oc = compute_five_oracles(p0_s, g_s, disp_ids)
                    j_pp = (_set_metrics(oc["Joint"], g_s)[3] - bf1) * 100.0 / max(1, n_pos)
                    a_pp = (_set_metrics(oc["Add"], g_s)[3] - bf1) * 100.0 / max(1, n_pos)
                    r_pp = (_set_metrics(oc["Remove"], g_s)[3] - bf1) * 100.0 / max(1, n_pos)
                    task_oracles_by_tid[tid] = (j_pp, a_pp, r_pp, p0_s == g_s)
                else:
                    task_oracles_by_tid[tid] = (0.0, 0.0, 0.0, False)

            # Precompute sorted gain arrays for equal-cost host ceilings
            all_gains_sorted = sorted((task_oracles_by_tid[t["task_id"]][0] for t in sealed_all), reverse=True)
            elig_gains_sorted = sorted(
                (
                    task_oracles_by_tid[t["task_id"]][0]
                    for t in sealed_all
                    if (
                        raw_gate_by_tid[t["task_id"]]["g_empty_score"] is not None
                        or raw_gate_by_tid[t["task_id"]]["g_add_score"] is not None
                        or raw_gate_by_tid[t["task_id"]]["g_review_score"] is not None
                    )
                ),
                reverse=True,
            )
            v_total_pp = sum(all_gains_sorted)

            for b_lbl, b_val in BUDGET_TIERS:
                for grp_name, src_name, use_per_entry in group_specs:
                    total_trig = 0
                    exact_total = sum(1 for t in pos_tasks if t["p0_set"] == t["gold_set"])
                    exact_trig = 0
                    neg_empty_total = sum(1 for t in neg_tasks if t["sealed"] and len(t["p0_set"]) == 0)
                    neg_empty_trig = 0
                    zero_trig = 0

                    trig_joint_pp = 0.0
                    trig_add_pp = 0.0
                    trig_remove_pp = 0.0
                    out_elig_loss_pp = 0.0
                    in_elig_low_score_loss_pp = 0.0

                    # Slice accumulators for breakdown table (k=8, b40)
                    slice_acc: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: defaultdict(float))

                    for t in sealed_all:
                        tid = t["task_id"]
                        cal = calib_by_fold[(t["fold"], src_name)]
                        fg: FrozenReviewGate = cal["gate"]
                        if use_per_entry:
                            te, ta, tr = cal["per_entry_thrs"][b_lbl]
                        else:
                            u_thr = fg.budget_thresholds[b_val]
                            te = ta = tr = u_thr
                        ev = _eval_task_with_entry_thresholds(
                            gate_rec=raw_gate_by_tid[tid],
                            ref_empty=fg.ref_empty,
                            ref_add=fg.ref_add,
                            ref_review=fg.ref_review,
                            thr_empty=te,
                            thr_add=ta,
                            thr_review=tr,
                        )
                        j_pp, a_pp, r_pp, is_exact = task_oracles_by_tid[tid]
                        trig = ev["triggered"]
                        if trig:
                            total_trig += 1
                            if t["is_positive"]:
                                trig_joint_pp += j_pp
                                trig_add_pp += a_pp
                                trig_remove_pp += r_pp
                                if is_exact:
                                    exact_trig += 1
                            elif t["is_negative"] and len(t["p0_set"]) == 0:
                                neg_empty_trig += 1
                            elif t["is_zero_target"]:
                                zero_trig += 1
                        else:
                            if t["is_positive"]:
                                if ev["block_reason"] == "no_eligible_candidate":
                                    out_elig_loss_pp += j_pp
                                else:
                                    in_elig_low_score_loss_pp += j_pp

                        if k == 8 and b_lbl == "b40":
                            e_map = ev["entries"]
                            oof_task_rows.append({
                                "model": m,
                                "task_id": tid,
                                "repo": t["repo"],
                                "fold": t["fold"],
                                "dataset": t["dataset"],
                                "sealed": t["sealed"],
                                "k": k,
                                "budget": b_lbl,
                                "group": grp_name,
                                "p0_empty": len(t["p0_set"]) == 0,
                                "g_empty_elig": e_map["G-empty"]["eligible"],
                                "g_empty_raw": "" if e_map["G-empty"]["raw_score"] is None else repr(e_map["G-empty"]["raw_score"]),
                                "g_empty_ref_n": e_map["G-empty"]["ref_size"],
                                "g_empty_pct": repr(e_map["G-empty"]["percentile"]),
                                "g_empty_thr": repr(e_map["G-empty"]["threshold"]),
                                "g_add_elig": e_map["G-add"]["eligible"],
                                "g_add_raw": "" if e_map["G-add"]["raw_score"] is None else repr(e_map["G-add"]["raw_score"]),
                                "g_add_ref_n": e_map["G-add"]["ref_size"],
                                "g_add_pct": repr(e_map["G-add"]["percentile"]),
                                "g_add_thr": repr(e_map["G-add"]["threshold"]),
                                "g_review_elig": e_map["G-review"]["eligible"],
                                "g_review_raw": "" if e_map["G-review"]["raw_score"] is None else repr(e_map["G-review"]["raw_score"]),
                                "g_review_ref_n": e_map["G-review"]["ref_size"],
                                "g_review_pct": repr(e_map["G-review"]["percentile"]),
                                "g_review_thr": repr(e_map["G-review"]["threshold"]),
                                "triggered": trig,
                                "winning_entry": ev["winning_entry"],
                                "block_reason": ev["block_reason"],
                                "v_joint_contrib_pp": round(j_pp, 6),
                                "v_add_contrib_pp": round(a_pp, 6),
                                "v_remove_contrib_pp": round(r_pp, 6),
                            })
                            if t["is_positive"]:
                                for s_dim, s_val in (
                                    ("p0_state", "p0_empty" if len(t["p0_set"]) == 0 else "p0_non_empty"),
                                    ("repo", t["repo"]),
                                ):
                                    sa = slice_acc[(s_dim, s_val)]
                                    sa["tasks"] += 1
                                    sa["triggered"] += int(trig)
                                    sa["v_joint_pp"] += j_pp
                                    if trig:
                                        sa["trig_joint_pp"] += j_pp
                                        sa["trig_add_pp"] += a_pp
                                        sa["trig_remove_pp"] += r_pp
                                    elif ev["block_reason"] == "no_eligible_candidate":
                                        sa["out_elig_loss_pp"] += j_pp
                                    else:
                                        sa["low_score_loss_pp"] += j_pp

                    trig_rate = total_trig / max(1, len(sealed_all))
                    exact_rate = exact_trig / max(1, exact_total)
                    neg_empty_rate = neg_empty_trig / max(1, neg_empty_total)
                    retention = (trig_joint_pp / v_total_pp) if v_total_pp > 1e-12 else 0.0
                    ceil_all = sum(all_gains_sorted[:total_trig])
                    ceil_elig = sum(elig_gains_sorted[: min(total_trig, len(elig_gains_sorted))])
                    meets = (
                        trig_rate <= 0.50
                        and exact_rate <= 0.40
                        and neg_empty_rate <= 0.40
                        and retention >= 0.85
                    )
                    row_out = {
                        "model": m,
                        "k": k,
                        "budget": b_lbl,
                        "group": grp_name,
                        "review_count": total_trig,
                        "sealed_total": len(sealed_all),
                        "review_rate": round(trig_rate, 4),
                        "budget_overshoot": round(trig_rate - b_val, 4),
                        "exact_trig_rate": round(exact_rate, 4),
                        "neg40_empty_trig_rate": round(neg_empty_rate, 4),
                        "zero_target_triggered": zero_trig,
                        "v_total_pp": round(v_total_pp, 4),
                        "triggered_gain_pp": round(trig_joint_pp, 4),
                        "triggered_add_pp": round(trig_add_pp, 4),
                        "triggered_remove_pp": round(trig_remove_pp, 4),
                        "out_of_elig_loss_pp": round(out_elig_loss_pp, 4),
                        "in_elig_low_score_loss_pp": round(in_elig_low_score_loss_pp, 4),
                        "retention": round(retention, 4),
                        "oracle_all_at_same_cost_pp": round(ceil_all, 4),
                        "oracle_elig_at_same_cost_pp": round(ceil_elig, 4),
                        "gap_scoring_pp": round(ceil_elig - trig_joint_pp, 4),
                        "meets_4_targets": meets,
                    }
                    ablation_rows.append(row_out)

                    if k == 8 and b_lbl == "b40":
                        for (s_dim, s_val), sa in sorted(slice_acc.items()):
                            breakdown_rows.append({
                                "model": m,
                                "group": grp_name,
                                "slice_dim": s_dim,
                                "slice_val": s_val,
                                "pos_tasks": int(sa["tasks"]),
                                "triggered": int(sa["triggered"]),
                                "v_joint_pp": round(sa["v_joint_pp"], 4),
                                "triggered_joint_pp": round(sa["trig_joint_pp"], 4),
                                "triggered_add_pp": round(sa["trig_add_pp"], 4),
                                "triggered_remove_pp": round(sa["trig_remove_pp"], 4),
                                "out_of_elig_loss_pp": round(sa["out_elig_loss_pp"], 4),
                                "in_elig_low_score_loss_pp": round(sa["low_score_loss_pp"], 4),
                            })
                        if grp_name == "C0":
                            c0_replay_summary[m] = row_out

    # T7c.0 exact replay assertion (if expected targets provided)
    c0_errors: list[str] = []
    if expect_c0_b40_counts:
        for m, exp_cnt in expect_c0_b40_counts.items():
            got = int((c0_replay_summary.get(m) or {}).get("review_count", -1))
            if got != exp_cnt:
                c0_errors.append(f"C0 b40 review_count mismatch for {m}: expected {exp_cnt}, got {got}")
    if expect_c0_b40_pp:
        for m, exp_pp in expect_c0_b40_pp.items():
            got_pp = float((c0_replay_summary.get(m) or {}).get("triggered_gain_pp", -1.0))
            if f"{got_pp:.4f}" != f"{exp_pp:.4f}":
                c0_errors.append(f"C0 b40 triggered_gain_pp mismatch for {m}: expected {exp_pp:.4f}, got {got_pp:.4f}")

    c0_replay_doc = {
        "schema": "v515-t7c0-c0-replay-v1",
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "selected_candidates_sha256": sha256_file(selected_candidates_jsonl),
        "ranked_oof_sha256": sha256_file(ranked_oof_jsonl),
        "c0_b0_k8_b40": c0_replay_summary,
        "errors": c0_errors,
        "passed": len(c0_errors) == 0,
    }
    write_json(output_dir / "gate-c0-replay.json", c0_replay_doc)

    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    _write_csv(output_dir / "gate-ablation.csv", ablation_rows)
    _write_csv(output_dir / "gate-ablation-breakdown.csv", breakdown_rows)
    _write_csv(output_dir / "gate-oof-by-task.csv", oof_task_rows)

    # Render summary MD for primary B0 k=8 b40 + b30/b50
    md = [
        "# T7c.0–T7c.1 门控校准与分入口阈值消融报告（固定 B0 候选与原资格）",
        "",
        f"- 审计时间：`{now_utc()}`",
        f"- T7c.0 C0 原样复现校验：`{'PASS' if c0_replay_doc['passed'] else 'FAIL'}`（errors=`{c0_errors}`）",
        "",
        "## 主对照：B0 Top-8 (8 KiB, b40) — C0 / C1 / C2 / C3",
        "",
        "| 模型 | 组 | 复查数(率/超支) | 满分触发 | Neg空答触发 | 放行收益(pp) | 资格外损 | 资格内低分损 | 保留率 | 同名额合格上限 | 打分差距 | 达4标 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in ablation_rows:
        if r["k"] == 8 and r["budget"] == "b40":
            md.append(
                f"| `{r['model']}` | `{r['group']}` | {r['review_count']}/{r['sealed_total']} ({r['review_rate']:.1%}, {r['budget_overshoot']:+.1%}) | "
                f"{r['exact_trig_rate']:.1%} | {r['neg40_empty_trig_rate']:.1%} | {r['triggered_gain_pp']:.4f} | "
                f"{r['out_of_elig_loss_pp']:.4f} | {r['in_elig_low_score_loss_pp']:.4f} | {r['retention']:.1%} | "
                f"{r['oracle_elig_at_same_cost_pp']:.4f} | {r['gap_scoring_pp']:.4f} | `{'YES' if r['meets_4_targets'] else 'no'}` |"
            )
    (output_dir / "gate-ablation-summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    return {
        "schema": "v515-t7c0-t7c1-summary-v1",
        "live_model_calls_made": 0,
        "c0_replay_passed": c0_replay_doc["passed"],
        "c0_replay_errors": c0_errors,
        "ablation_rows": len(ablation_rows),
        "oof_task_rows": len(oof_task_rows),
        "passed": c0_replay_doc["passed"],
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T7c.0-T7c.1 exact C0 replay & C0/C1/C2/C3 calibration ablation")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--ranked-oof", type=Path, required=True)
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--frozen-folds-json", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--assert-c0-b40-replay", action="store_true", help="Assert exact 71/78 & 4.0683/6.9876 C0 replay")
    args = parser.parse_args()

    exp_cnt = {"deepseek-flash": 71, "glm-5-3-flash": 78} if args.assert_c0_b40_replay else None
    exp_pp = {"deepseek-flash": 4.0683, "glm-5-3-flash": 6.9876} if args.assert_c0_b40_replay else None
    res = run_t7c0_t7c1_ablation(
        public_features_jsonl=args.public_features,
        ranked_oof_jsonl=args.ranked_oof,
        selected_candidates_jsonl=args.selected_candidates,
        frozen_folds_json=args.frozen_folds_json,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
        expect_c0_b40_counts=exp_cnt,
        expect_c0_b40_pp=exp_pp,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
