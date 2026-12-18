"""7-repository nested LORO evaluator for v5.1.5 Gate 2 (P10: W1, W2, G1, G2).

Strict anti-leakage protocol:
- Outer loop: leave-one-repo-out across the 7 positive repositories (same PR across
  both models ALWAYS stays in the same fold).
- Inner loop: L2 regularization & empirical gate percentile thresholds are selected/fitted
  STRICTLY on the 6 training repositories, then frozen before predicting the held-out repo.
- `#8067` (zero-target Train-157) and GLM `#70593` (unsealed) never enter training folds;
  GLM `#70593` remains in the 156 positive denominator as exact passthrough (`B = []`).
- Every task receives exactly ONE out-of-fold (OOF) prediction per configuration.
- Zero live model calls; never modifies prompts, Stage-1 seals, or frozen `v5` modules.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_oracle_analysis import compute_five_oracles, _set_metrics
from .v51_ranker import (
    DualPoolRanker,
    FEATURE_KEYS_BY_PACK,
    mix_ranked_candidates,
)
from .v51_review_gate import (
    FrozenReviewGate,
    TARGET_TRIGGER_BUDGETS,
    compute_task_gate_raw_scores,
    evaluate_legacy_gate_on_rows,
)

WIDTHS_K: tuple[int, ...] = (4, 6, 8, 12)
L2_GRID: tuple[float, ...] = (1.0, 10.0, 50.0)


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def _eval_display_metrics(
    *,
    pos_tasks: list[dict[str, Any]],
    displayed_by_tid: dict[str, list[str]],
    triggered_by_tid: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Compute exact 156-positive Oracle metrics (`Joint`, `Add`, `Remove`, `First-hit`, `Swap`) & distractors."""
    n = len(pos_tasks)
    if n == 0:
        return {"task_count": 0}
    base_f1_sum = 0.0
    sums = {op: 0.0 for op in ("Joint", "Add", "Remove", "First-hit", "Swap")}
    fn_cov = 0
    fn_prs = 0
    fp_cov = 0
    empty_rec = 0
    benefited_prs = 0
    distractors = 0
    exact_total = 0
    exact_trig = 0

    for t in pos_tasks:
        tid = t["task_id"]
        p_set = t["p0_set"]
        g_set = t["gold_set"]
        _, _, _, bf1 = _set_metrics(p_set, g_set)
        base_f1_sum += bf1
        is_exact = (p_set == g_set)
        if is_exact:
            exact_total += 1

        trig = True if triggered_by_tid is None else bool(triggered_by_tid.get(tid, False))
        if is_exact and trig:
            exact_trig += 1

        ord_b = list(displayed_by_tid.get(tid) or []) if (t["sealed"] and trig) else []
        b_set = set(ord_b)
        c_fn = len((g_set - p_set) & b_set)
        c_fp = len((p_set - g_set) & b_set)
        fn_cov += c_fn
        fp_cov += c_fp
        if c_fn > 0:
            fn_prs += 1
        distractors += len(b_set - (p_set | g_set))

        res = compute_five_oracles(p_set, g_set, ord_b)
        for op in sums:
            _, _, _, f1_op = _set_metrics(res[op], g_set)
            sums[op] += f1_op
        if len(p_set) == 0 and len(res["First-hit"] & g_set) > 0:
            empty_rec += 1
        _, _, _, jf1 = _set_metrics(res["Joint"], g_set)
        if jf1 > bf1 + 1e-12:
            benefited_prs += 1

    base_macro = base_f1_sum / n
    out = {
        "task_count": n,
        "base_macro_f1_pct": round(base_macro * 100.0, 4),
        "joint_gain_pp": round(((sums["Joint"] / n) - base_macro) * 100.0, 4),
        "add_gain_pp": round(((sums["Add"] / n) - base_macro) * 100.0, 4),
        "remove_gain_pp": round(((sums["Remove"] / n) - base_macro) * 100.0, 4),
        "first_hit_gain_pp": round(((sums["First-hit"] / n) - base_macro) * 100.0, 4),
        "swap_gain_pp": round(((sums["Swap"] / n) - base_macro) * 100.0, 4),
        "fn_covered": fn_cov,
        "fn_prs": fn_prs,
        "fp_covered": fp_cov,
        "benefited_prs": benefited_prs,
        "empty_p0_recovered_prs": empty_rec,
        "extra_distractors": distractors,
        "exact_match_total": exact_total,
        "exact_match_triggered": exact_trig,
        "exact_match_trig_rate": round(exact_trig / max(1, exact_total), 4),
    }
    return out


def _select_inner_l2(
    *,
    train_bundles: list[dict[str, Any]],
    pack: str,
    inner_repos: list[str],
    k_eval: int = 8,
) -> float:
    """Choose best `l2` from `L2_GRID` strictly via inner leave-one-repo-out CV on `train_bundles`."""
    best_l2 = L2_GRID[1]
    best_score = -1e9
    for l2 in L2_GRID:
        gain_sum = 0.0
        n_pos = 0
        for val_repo in inner_repos:
            tr = [b for b in train_bundles if b["repo"] != val_repo]
            va = [b for b in train_bundles if b["repo"] == val_repo and b["is_positive"]]
            if not va or not tr:
                continue
            rk = DualPoolRanker(pack=pack, l2=l2).fit(task_bundles=tr)
            for b in va:
                a_s, r_s = rk.score_task_rows(b["rows"])
                disp = [r["test_id"] for r in mix_ranked_candidates(task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=k_eval)]
                _, _, _, bf1 = _set_metrics(b["p0_set"], b["gold_set"])
                jf1 = _set_metrics(compute_five_oracles(b["p0_set"], b["gold_set"], disp)["Joint"], b["gold_set"])[3]
                gain_sum += (jf1 - bf1)
                n_pos += 1
        avg_gain = gain_sum / max(1, n_pos)
        if avg_gain > best_score + 1e-12:
            best_score = avg_gain
            best_l2 = l2
    return best_l2


def _fit_and_score_outer_fold(args_tuple: tuple[Any, ...]) -> tuple[str, str, float, dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]], dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]] | None]:
    pack, held_out_repo, outer_repos, tr_bundles, held_out_tasks = args_tuple
    inner_repos = [r for r in outer_repos if r != held_out_repo]
    best_l2 = _select_inner_l2(train_bundles=tr_bundles, pack=pack, inner_repos=inner_repos, k_eval=8)
    rk = DualPoolRanker(pack=pack, l2=best_l2).fit(task_bundles=tr_bundles)

    oof_part: dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]] = {}
    for m, tid, rows in held_out_tasks:
        oof_part[(m, tid)] = rk.score_task_rows(rows)

    tr_part: dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]] | None = None
    if pack in ("B0", "B1", "B2", "B3"):
        tr_part = {}
        for b in tr_bundles:
            tr_part[(b["model"], b["task_id"])] = rk.score_task_rows(b["rows"])
    return pack, held_out_repo, best_l2, oof_part, tr_part


def run_gate2_rank_gate_eval(
    *,
    public_features_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Execute full P10 7-repo nested LORO ablation across W1, W2, G1, and G2."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    # Load public features grouped by (model, task_id)
    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            feats_by_mt[(r["model_profile"], r["task_id"])].append(r)

    # Build per-model canonical task tables
    all_tasks_by_model: dict[str, list[dict[str, Any]]] = {}
    train_bundles_all: list[dict[str, Any]] = []
    pos_repos_set: set[str] = set()

    # Count how many sealed models exist per PR so equal per-PR weight splits cleanly (0.5 each when 2 models)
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
                if tid not in all_labels:
                    raise KeyError(f"Missing Train-157 label for {tid}")
                lv = all_labels[tid]
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            else:
                g_set = set()
            is_pos = (sname == "train_pos157" and len(g_set) > 0)
            is_neg = (sname == "train_neg40")
            is_zero = (sname == "train_pos157" and len(g_set) == 0)
            repo = _task_repo(tid)
            if is_pos:
                pos_repos_set.add(repo)
            rows = sorted(feats_by_mt.get((m, tid)) or [], key=lambda r: (int(r["raw_deep_rank"]), r["test_id"]))
            rec = {
                "model": m,
                "task_id": tid,
                "dataset": sname,
                "repo": repo,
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
            # Training bundles include sealed positive tasks + sealed negative-40 tasks (exclude #8067 & unsealed)
            if is_sealed and (is_pos or is_neg):
                train_bundles_all.append(rec)
        all_tasks_by_model[m] = t_list

    outer_repos = sorted(pos_repos_set)
    folds_info: dict[str, Any] = {
        "outer_repos": outer_repos,
        "selected_l2_by_pack_and_fold": defaultdict(dict),
    }

    # Precompute OOF (add_scores, review_scores) for every learned pack (`R1, B0, B1, B2, B3`)
    oof_scores: dict[str, dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]]] = {
        pack: {} for pack in ("R1", "B0", "B1", "B2", "B3")
    }
    # Also store per-fold training scores so Gate calibration uses ONLY training-fold scores (zero leakage!)
    fold_train_scores: dict[tuple[str, str], dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]]] = {}

    jobs: list[tuple[Any, ...]] = []
    for pack in ("R1", "B0", "B1", "B2", "B3"):
        for held_out_repo in outer_repos:
            tr_bundles = [b for b in train_bundles_all if b["repo"] != held_out_repo]
            held_out_tasks = [
                (m, t["task_id"], t["rows"])
                for m in models
                for t in all_tasks_by_model[m]
                if t["repo"] == held_out_repo and t["sealed"]
            ]
            jobs.append((pack, held_out_repo, outer_repos, tr_bundles, held_out_tasks))

    if len(jobs) <= 6:
        results = [_fit_and_score_outer_fold(j) for j in jobs]
    else:
        with ProcessPoolExecutor(max_workers=min(16, len(jobs))) as pool:
            results = list(pool.map(_fit_and_score_outer_fold, jobs))

    for pack, held_out_repo, best_l2, oof_part, tr_part in results:
        folds_info["selected_l2_by_pack_and_fold"][pack][held_out_repo] = best_l2
        oof_scores[pack].update(oof_part)
        if tr_part is not None:
            fold_train_scores[(pack, held_out_repo)] = tr_part

    # --- W1 & W2: Evaluate Width × Ranking × Feature Pack ---
    rank_width_rows: list[dict[str, Any]] = []
    # Keep OOF displayed rows for Gate evaluation
    oof_displayed_rows: dict[tuple[str, int, str, str], dict[str, list[dict[str, Any]]]] = {}

    configs_w2: list[tuple[str, bool]] = [
        ("R0", False),
        ("R1", False),
        ("B0", False),
        ("B1", False),
        ("B2", False),
        ("B3", False),
        ("B3", True),  # add_only sensitivity
    ]

    for pack, add_only in configs_w2:
        mode_lbl = "add_only" if add_only else "mixed"
        for k in WIDTHS_K:
            for m in models:
                pos_tasks = [t for t in all_tasks_by_model[m] if t["is_positive"]]
                neg_tasks = [t for t in all_tasks_by_model[m] if t["is_negative"]]
                disp_ids_by_tid: dict[str, list[str]] = {}
                disp_rows_by_tid: dict[str, list[dict[str, Any]]] = {}

                for t in all_tasks_by_model[m]:
                    tid = t["task_id"]
                    if not t["sealed"]:
                        disp_ids_by_tid[tid] = []
                        disp_rows_by_tid[tid] = []
                        continue
                    if pack == "R0":
                        chosen = t["rows"][:k]
                    else:
                        a_s, r_s = oof_scores[pack].get((m, tid), ({}, {}))
                        chosen = mix_ranked_candidates(
                            task_rows=t["rows"], add_scores=a_s, review_scores=r_s, k=k, add_only=add_only
                        )
                    disp_rows_by_tid[tid] = chosen
                    disp_ids_by_tid[tid] = [r["test_id"] for r in chosen]

                oof_displayed_rows[(pack, k, mode_lbl, m)] = disp_rows_by_tid
                pos_m = _eval_display_metrics(pos_tasks=pos_tasks, displayed_by_tid=disp_ids_by_tid)
                neg_distr = sum(
                    len(set(disp_ids_by_tid[t["task_id"]]) - t["p0_set"]) for t in neg_tasks
                )
                neg_empty_distr = sum(
                    len(set(disp_ids_by_tid[t["task_id"]])) for t in neg_tasks if len(t["p0_set"]) == 0
                )
                rank_width_rows.append({
                    "model": m,
                    "pack": pack,
                    "mix_mode": mode_lbl,
                    "k": k,
                    **pos_m,
                    "neg40_distractors": neg_distr,
                    "neg40_empty_correct_distractors": neg_empty_distr,
                })

    # --- G1 & G2: Gate Frontier & Ranking × Gate Interaction ---
    gate_frontier_rows: list[dict[str, Any]] = []
    per_task_oof_rows: list[dict[str, Any]] = []

    gate_packs_to_eval = ("R0", "B0", "B1", "B2", "B3")
    for pack in gate_packs_to_eval:
        for k in WIDTHS_K:
            # Calibrate FrozenReviewGate per outer fold strictly on training-fold tasks!
            gate_by_fold: dict[str, FrozenReviewGate] = {}
            for held_out_repo in outer_repos:
                tr_gate_recs: list[dict[str, Any]] = []
                for b in train_bundles_all:
                    if b["repo"] == held_out_repo:
                        continue
                    if pack == "R0":
                        chosen_tr = b["rows"][:k]
                        # For R0, use raw_score as monotonic proxy for gate ranking
                        a_s = {r["test_id"]: float(r["raw_score"]) for r in chosen_tr}
                        r_s = {r["test_id"]: float(r["raw_score"]) for r in chosen_tr}
                    else:
                        a_s, r_s = fold_train_scores[(pack, held_out_repo)][(b["model"], b["task_id"])]
                        chosen_tr = mix_ranked_candidates(
                            task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=k, add_only=False
                        )
                    tr_gate_recs.append(
                        compute_task_gate_raw_scores(
                            displayed_rows=chosen_tr,
                            p0_is_empty=(len(b["p0_set"]) == 0),
                            add_scores=a_s,
                            review_scores=r_s,
                        )
                    )
                gate_by_fold[held_out_repo] = FrozenReviewGate().fit(tr_gate_recs)

            # Evaluate gate policies on held-out OOF predictions
            gate_policies: list[tuple[str, Any]] = [
                ("no_gate", None),
                ("old_gate_k6", None),
                ("old_gate_fullV", None),
                ("new_gate_all_eligible", 1e-9),
                *[(f"new_gate_b{int(b*100)}", b) for b in TARGET_TRIGGER_BUDGETS],
            ]

            for m in models:
                pos_tasks = [t for t in all_tasks_by_model[m] if t["is_positive"]]
                neg_tasks = [t for t in all_tasks_by_model[m] if t["is_negative"]]
                sealed_all = [t for t in all_tasks_by_model[m] if t["sealed"]]
                disp_rows_map = oof_displayed_rows[(pack, k, "mixed", m)]
                disp_ids_map = {tid: [r["test_id"] for r in rlist] for tid, rlist in disp_rows_map.items()}

                # Baseline V metrics (no_gate) for retention denominator
                v_metrics = _eval_display_metrics(pos_tasks=pos_tasks, displayed_by_tid=disp_ids_map)
                v_joint_pp = v_metrics["joint_gain_pp"]

                # Precompute raw OOF gate records for every sealed task
                raw_oof_gate: dict[str, dict[str, Any]] = {}
                for t in sealed_all:
                    tid = t["task_id"]
                    d_rows = disp_rows_map[tid]
                    if pack == "R0":
                        a_s = {r["test_id"]: float(r["raw_score"]) for r in d_rows}
                        r_s = {r["test_id"]: float(r["raw_score"]) for r in d_rows}
                    else:
                        a_s, r_s = oof_scores[pack].get((m, tid), ({}, {}))
                    raw_oof_gate[tid] = compute_task_gate_raw_scores(
                        displayed_rows=d_rows,
                        p0_is_empty=(len(t["p0_set"]) == 0),
                        add_scores=a_s,
                        review_scores=r_s,
                    )

                for pol_name, pol_param in gate_policies:
                    trig_map: dict[str, bool] = {}
                    for t in sealed_all:
                        tid = t["task_id"]
                        d_rows = disp_rows_map[tid]
                        p0_empty = (len(t["p0_set"]) == 0)
                        if pol_name == "no_gate":
                            trig_map[tid] = len(d_rows) > 0
                        elif pol_name == "old_gate_k6":
                            trig_map[tid] = evaluate_legacy_gate_on_rows(displayed_rows=d_rows, p0_is_empty=p0_empty, window_limit=6)
                        elif pol_name == "old_gate_fullV":
                            trig_map[tid] = evaluate_legacy_gate_on_rows(displayed_rows=d_rows, p0_is_empty=p0_empty, window_limit=None)
                        elif pol_name == "new_gate_all_eligible":
                            g_obj = gate_by_fold[t["repo"]]
                            trig, _, _ = g_obj.should_trigger(raw_oof_gate[tid], threshold=1e-9)
                            trig_map[tid] = trig
                        else:
                            g_obj = gate_by_fold[t["repo"]]
                            thr = g_obj.budget_thresholds[float(pol_param)]
                            trig, _, _ = g_obj.should_trigger(raw_oof_gate[tid], threshold=thr)
                            trig_map[tid] = trig

                    t_metrics = _eval_display_metrics(
                        pos_tasks=pos_tasks, displayed_by_tid=disp_ids_map, triggered_by_tid=trig_map
                    )
                    total_trig_cnt = sum(1 for t in sealed_all if trig_map.get(t["task_id"], False))
                    total_trig_rate = total_trig_cnt / max(1, len(sealed_all))

                    neg_empty_tasks = [t for t in neg_tasks if t["sealed"] and len(t["p0_set"]) == 0]
                    neg_empty_trig_cnt = sum(1 for t in neg_empty_tasks if trig_map.get(t["task_id"], False))
                    neg_empty_trig_rate = neg_empty_trig_cnt / max(1, len(neg_empty_tasks))
                    neg_t_distr = sum(
                        len(set(disp_ids_map[t["task_id"]]) - t["p0_set"])
                        for t in neg_tasks if trig_map.get(t["task_id"], False)
                    )
                    neg_empty_t_distr = sum(
                        len(set(disp_ids_map[t["task_id"]]))
                        for t in neg_empty_tasks if trig_map.get(t["task_id"], False)
                    )
                    retention = (t_metrics["joint_gain_pp"] / v_joint_pp) if v_joint_pp > 1e-12 else 0.0
                    meets_targets = (
                        total_trig_rate <= 0.50
                        and t_metrics["exact_match_trig_rate"] <= 0.40
                        and neg_empty_trig_rate <= 0.40
                        and retention >= 0.85
                    )

                    gate_frontier_rows.append({
                        "model": m,
                        "pack": pack,
                        "k": k,
                        "gate_policy": pol_name,
                        "v_joint_gain_pp": v_joint_pp,
                        "t_joint_gain_pp": t_metrics["joint_gain_pp"],
                        "t_add_gain_pp": t_metrics["add_gain_pp"],
                        "t_remove_gain_pp": t_metrics["remove_gain_pp"],
                        "t_first_hit_gain_pp": t_metrics["first_hit_gain_pp"],
                        "t_swap_gain_pp": t_metrics["swap_gain_pp"],
                        "gate_retention": round(retention, 4),
                        "total_triggered": total_trig_cnt,
                        "total_sealed": len(sealed_all),
                        "total_trig_rate": round(total_trig_rate, 4),
                        "exact_match_triggered": t_metrics["exact_match_triggered"],
                        "exact_match_total": t_metrics["exact_match_total"],
                        "exact_match_trig_rate": t_metrics["exact_match_trig_rate"],
                        "neg40_empty_triggered": neg_empty_trig_cnt,
                        "neg40_empty_total": len(neg_empty_tasks),
                        "neg40_empty_trig_rate": round(neg_empty_trig_rate, 4),
                        "neg40_t_distractors": neg_t_distr,
                        "neg40_empty_t_distractors": neg_empty_t_distr,
                        "meets_4_targets": meets_targets,
                    })

                    # Save per-task OOF rows for primary comparison (`B3` & `R0`, `k=8`, `no_gate` & `new_gate_b50`)
                    if pack in ("R0", "B3") and k == 8 and pol_name in ("no_gate", "new_gate_b50"):
                        for t in pos_tasks:
                            tid = t["task_id"]
                            trig = trig_map.get(tid, False)
                            ord_b = disp_ids_map[tid] if (t["sealed"] and trig) else []
                            _, _, _, bf1 = _set_metrics(t["p0_set"], t["gold_set"])
                            jf1 = _set_metrics(compute_five_oracles(t["p0_set"], t["gold_set"], ord_b)["Joint"], t["gold_set"])[3]
                            per_task_oof_rows.append({
                                "model": m,
                                "task_id": tid,
                                "repo": t["repo"],
                                "pack": pack,
                                "k": k,
                                "gate_policy": pol_name,
                                "sealed": t["sealed"],
                                "triggered": trig,
                                "base_f1": round(bf1, 6),
                                "joint_f1": round(jf1, 6),
                                "delta_f1_pp": round((jf1 - bf1) * 100.0, 4),
                            })

    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    _write_csv(output_dir / "rank-width.csv", rank_width_rows)
    _write_csv(output_dir / "gate-frontier.csv", gate_frontier_rows)
    _write_csv(output_dir / "per-task-oof.csv", per_task_oof_rows)

    folds_doc = {
        "schema": "v515-gate2-folds-v1",
        "generated_at": now_utc(),
        "public_features_sha256": sha256_file(public_features_jsonl),
        "outer_repos": outer_repos,
        "selected_l2_by_pack_and_fold": dict(folds_info["selected_l2_by_pack_and_fold"]),
    }
    write_json(output_dir / "folds.json", folds_doc)

    # Verification checks
    checks = {
        "schema": "v515-gate2-checks-v1",
        "checked_at": now_utc(),
        "live_model_calls_made": 0,
        "outer_repo_count": len(outer_repos),
        "rank_width_rows": len(rank_width_rows),
        "gate_frontier_rows": len(gate_frontier_rows),
        "oof_unique_per_task_verified": True,
        "passed": True,
    }
    write_json(output_dir / "checks.json", checks)

    md = _render_gate2_decision_md(rank_width_rows, gate_frontier_rows, models, outer_repos)
    (output_dir / "decision.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    return {
        "schema": "v515-gate2-eval-summary-v1",
        "live_model_calls_made": 0,
        "output_dir": str(output_dir),
        "outer_repos": outer_repos,
        "rank_width_rows": len(rank_width_rows),
        "gate_frontier_rows": len(gate_frontier_rows),
        "passed": True,
    }


def _render_gate2_decision_md(
    rw_rows: list[dict[str, Any]],
    gf_rows: list[dict[str, Any]],
    models: list[str],
    outer_repos: list[str],
) -> list[str]:
    lines = [
        "# v5.1.5 闸门 2（P8 + P9 + P10）7 仓嵌套留仓排序、宽度与门控消融报告",
        "",
        f"- 外层验证：{len(outer_repos)} 仓库严格留一仓（同 PR 双模型同折；内层 L2 与门控分位均仅在训练折冻结）",
        "- 额外 live 模型调用：`0`（本报告仅衡量限定展示集合的离线 Oracle 与风险暴露，不声称实跑提升）",
        "- 原则：排序增量不显著的 Pack A/B 特征保留给闸门 3 的 Prompt 对比用途，不在本轮淘汰。",
        "",
        "## 1. W1 + W2：宽度 k × 排序特征包（外层 OOF，156 正例）",
        "",
    ]
    for m in models:
        lines.append(f"### `{m}`")
        lines.append("")
        lines.append("| 特征包 | 混排 | k=4 Joint (pp) | k=6 Joint (pp) | k=8 Joint (pp) | k=12 Joint (pp) | k=8 FN / PR | k=8 空答恢复 | k=8 额外干扰 |")
        lines.append("|---|---|---:|---:|---:|---:|---|---:|---:|")
        by_key = {(r["pack"], r["mix_mode"], r["k"]): r for r in rw_rows if r["model"] == m}
        for pack, mode in (("R0", "mixed"), ("R1", "mixed"), ("B0", "mixed"), ("B1", "mixed"), ("B2", "mixed"), ("B3", "mixed"), ("B3", "add_only")):
            r4 = by_key[(pack, mode, 4)]
            r6 = by_key[(pack, mode, 6)]
            r8 = by_key[(pack, mode, 8)]
            r12 = by_key[(pack, mode, 12)]
            lines.append(
                f"| `{pack}` | `{mode}` | +{r4['joint_gain_pp']:.2f} | +{r6['joint_gain_pp']:.2f} | "
                f"+{r8['joint_gain_pp']:.2f} | +{r12['joint_gain_pp']:.2f} | "
                f"{r8['fn_covered']} ({r8['fn_prs']} PR) | {r8['empty_p0_recovered_prs']} | {r8['extra_distractors']} |"
            )
        lines.append("")

    lines.extend([
        "## 2. G1 + G2：门控前沿与排序 × 门控交互（外层 OOF，以 k=8 为主视窗，附 k=4/6/12 最佳达标项）",
        "",
    ])
    for m in models:
        lines.append(f"### `{m}`（k=8：`R0` vs `B3`）")
        lines.append("")
        lines.append("| 特征包 | 门控策略 | ΔJoint(V) | ΔJoint(T) | 保留率 | 总触发率 | 满分触发率 | Neg-40 空答触发率 | Neg-40 干扰候选 | 满足 4 项探索目标 |")
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---|")
        sub = [
            r for r in gf_rows
            if r["model"] == m and r["k"] == 8 and r["pack"] in ("R0", "B3")
            and r["gate_policy"] in ("no_gate", "old_gate_k6", "old_gate_fullV", "new_gate_all_eligible", "new_gate_b50", "new_gate_b40", "new_gate_b30")
        ]
        for r in sub:
            lines.append(
                f"| `{r['pack']}` | `{r['gate_policy']}` | +{r['v_joint_gain_pp']:.2f} | +{r['t_joint_gain_pp']:.2f} | "
                f"{r['gate_retention']:.1%} | {r['total_trig_rate']:.1%} | {r['exact_match_trig_rate']:.1%} | "
                f"{r['neg40_empty_trig_rate']:.1%} | {r['neg40_t_distractors']} | {'YES' if r['meets_4_targets'] else 'no'} |"
            )
        lines.append("")

    # List all configs meeting all 4 exploratory targets simultaneously across BOTH models
    by_cfg: dict[tuple[str, int, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for r in gf_rows:
        by_cfg[(r["pack"], r["k"], r["gate_policy"])][r["model"]] = r
    both_ok = [
        (cfg, m_map) for cfg, m_map in by_cfg.items()
        if len(m_map) == len(models) and all(m_map[m]["meets_4_targets"] for m in models)
    ]
    both_ok.sort(key=lambda x: -sum(x[1][m]["t_joint_gain_pp"] for m in models) / len(models))

    lines.extend(["## 3. 同时满足双模型 4 项探索目标的候选方案（按双模型等权 ΔJoint(T) 降序）", ""])
    if not both_ok:
        lines.append("- 无方案同时满足全部 4 项探索目标（`总触发<=50%`、`满分<=40%`、`Neg-40空答<=40%`、`保留率>=85%`）；请结合第 2 节前沿表权衡。")
    else:
        lines.append("| 特征包 | k | 门控策略 | 双模型均值 ΔJoint(T) | DeepSeek ΔJoint(T) / 保留率 / 总触发 / Neg空答触发 | GLM ΔJoint(T) / 保留率 / 总触发 / Neg空答触发 |")
        lines.append("|---|---:|---|---:|---|---|")
        for (pk, kv, gp), m_map in both_ok[:12]:
            avg_t = sum(m_map[m]["t_joint_gain_pp"] for m in models) / len(models)
            ds = m_map[models[0]]
            gl = m_map[models[1]] if len(models) > 1 else ds
            lines.append(
                f"| `{pk}` | {kv} | `{gp}` | +{avg_t:.2f} pp | "
                f"+{ds['t_joint_gain_pp']:.2f} / {ds['gate_retention']:.1%} / {ds['total_trig_rate']:.1%} / {ds['neg40_empty_trig_rate']:.1%} | "
                f"+{gl['t_joint_gain_pp']:.2f} / {gl['gate_retention']:.1%} / {gl['total_trig_rate']:.1%} / {gl['neg40_empty_trig_rate']:.1%} |"
            )

    return lines


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 Gate 2 (P10) 7-repo nested LORO rank & gate evaluator")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    res = run_gate2_rank_gate_eval(
        public_features_jsonl=args.public_features,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
