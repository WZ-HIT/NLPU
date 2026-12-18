"""v5.1.5 T7a: Host-only review-gate loss diagnostics (diagnose ONLY; never alters gate rules).

Decomposes gate loss per `(model, pack, k, policy)` across the 4 mutually-exclusive block reasons:
1. `no_eligible_candidate`: no displayed candidate qualified for G-empty / G-add / G-review
2. `empty_reference_dist`: eligible, but training-fold reference distribution was empty
3. `zero_percentile_score`: eligible with non-empty ref, but percentile score fell to 0.0
4. `below_budget_threshold`: positive percentile > 0.0, but below frozen budget threshold

Also includes the pure-eligibility control (`new_gate_eligible_only`) without percentile scoring,
ensures zero double-counting (if ANY entry triggers, the whole task is reviewed), and separates
FN-recovery (`Add`) vs FP-removal (`Remove`) opportunity loss.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, write_json
from .v51_oracle_analysis import _set_metrics, compute_five_oracles
from .v51_ranker import DualPoolRanker, mix_ranked_candidates
from .v51_rendered_delivery import export_gate_decisions_joined
from .v51_review_gate import (
    FrozenReviewGate,
    TARGET_TRIGGER_BUDGETS,
    compute_task_gate_raw_scores,
)

BLOCK_REASONS: tuple[str, ...] = (
    "triggered",
    "no_eligible_candidate",
    "empty_reference_dist",
    "zero_percentile_score",
    "below_budget_threshold",
)
DIAG_POLICIES: tuple[tuple[str, float | None], ...] = (
    ("new_gate_eligible_only", None),
    ("new_gate_all_eligible", 1e-9),
    ("new_gate_b50", 0.50),
    ("new_gate_b40", 0.40),
    ("new_gate_b30", 0.30),
)


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def run_t7a_gate_loss_diagnostics(
    *,
    public_features_jsonl: Path,
    ranked_oof_jsonl: Path,
    frozen_folds_json: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
    packs: tuple[str, ...] = ("R0", "B0", "B3"),
    widths_k: tuple[int, ...] = (6, 8, 12),
    selected_candidates_jsonl: Path | None = None,
    compute_ceiling: bool = False,
    export_gate_decisions_jsonl: Path | None = None,
) -> dict[str, Any]:
    """Run T7a gate loss decomposition and write `gate-loss.csv`, `gate-loss-per-task.csv`, and `gate-loss-summary.md`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)
    folds_doc = read_json(frozen_folds_json)
    outer_repos: list[str] = list(folds_doc["outer_repos"])
    l2_by_pack_fold: dict[str, dict[str, float]] = folds_doc.get("selected_l2_by_pack_and_fold") or {}

    # Load public features by (model, task_id) and by (model, task_id, test_id)
    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    feat_by_mtt: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        mt = (str(r["model_profile"]), str(r["task_id"]))
        feats_by_mt[mt].append(r)
        feat_by_mtt[(mt[0], mt[1], str(r["test_id"]))] = r

    # Load ranked-oof.jsonl scores & mixed_top_k
    oof_rec_by_mtr: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ln in ranked_oof_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        oof_rec_by_mtr[(str(r["model"]), str(r["task_id"]), str(r["ranker"]))] = r

    # Optional: override displayed IDs with actual 8 KiB rendered IDs from T6a
    rendered_disp_by_mtrk: dict[tuple[str, str, str, int], list[str]] = {}
    if selected_candidates_jsonl is not None and selected_candidates_jsonl.is_file():
        for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            if int(r.get("max_bytes", 0)) == 8192:
                rendered_disp_by_mtrk[(str(r["model"]), str(r["task_id"]), str(r["ranker"]), int(r["k"]))] = list(
                    r.get("displayed_candidate_ids") or []
                )

    # Build canonical tasks & training bundles (same anti-leakage protocol as Gate 2)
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
            rows = sorted(feats_by_mt.get((m, tid)) or [], key=lambda r: (int(r["raw_deep_rank"]), r["test_id"]))
            rec = {
                "model": m,
                "task_id": tid,
                "dataset": sname,
                "repo": _task_repo(tid),
                "sealed": is_sealed,
                "is_positive": is_pos,
                "is_negative": is_neg,
                "p0_set": p0_set,
                "gold_set": g_set,
                "rows": rows,
                "pr_weight": 1.0 / max(1, sealed_models_per_tid.get(tid, 1)),
            }
            t_list.append(rec)
            if is_sealed and (is_pos or is_neg):
                train_bundles_all.append(rec)
        all_tasks_by_model[m] = t_list

    # Fit training-fold rankers strictly on 6 training repos using frozen L2 to recover training-fold gate calibration
    fold_train_scores: dict[tuple[str, str], dict[tuple[str, str], tuple[dict[str, float], dict[str, float]]]] = {}
    for pack in packs:
        if pack == "R0":
            continue
        for held_out_repo in outer_repos:
            tr_bundles = [b for b in train_bundles_all if b["repo"] != held_out_repo]
            l2_val = float((l2_by_pack_fold.get(pack) or {}).get(held_out_repo, 10.0))
            rk = DualPoolRanker(pack=pack, l2=l2_val).fit(task_bundles=tr_bundles)
            fold_train_scores[(pack, held_out_repo)] = {
                (b["model"], b["task_id"]): rk.score_task_rows(b["rows"])
                for b in tr_bundles
            }

    gate_loss_rows: list[dict[str, Any]] = []
    per_task_rows: list[dict[str, Any]] = []
    ceiling_rows: list[dict[str, Any]] = []
    gate_decisions_records: list[dict[str, Any]] = []
    b0_k8_b40_by_model_tid: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)

    for pack in packs:
        for k in widths_k:
            # Fit FrozenReviewGate per outer fold strictly on training-fold tasks
            gate_by_fold: dict[str, FrozenReviewGate] = {}
            for held_out_repo in outer_repos:
                tr_gate_recs: list[dict[str, Any]] = []
                for b in train_bundles_all:
                    if b["repo"] == held_out_repo:
                        continue
                    if pack == "R0":
                        chosen_tr = b["rows"][:k]
                        a_s = {r["test_id"]: float(r["raw_score"]) for r in chosen_tr}
                        r_s = {r["test_id"]: float(r["raw_score"]) for r in chosen_tr}
                    else:
                        a_s, r_s = fold_train_scores[(pack, held_out_repo)][(b["model"], b["task_id"])]
                        chosen_tr = mix_ranked_candidates(task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=k, add_only=False)
                    tr_gate_recs.append(
                        compute_task_gate_raw_scores(
                            displayed_rows=chosen_tr,
                            p0_is_empty=(len(b["p0_set"]) == 0),
                            add_scores=a_s,
                            review_scores=r_s,
                        )
                    )
                gate_by_fold[held_out_repo] = FrozenReviewGate().fit(tr_gate_recs)

            for m in models:
                pos_tasks = [t for t in all_tasks_by_model[m] if t["is_positive"]]
                neg_tasks = [t for t in all_tasks_by_model[m] if t["is_negative"]]
                sealed_all = [t for t in all_tasks_by_model[m] if t["sealed"]]
                n_pos = len(pos_tasks)

                # Precompute displayed rows, OOF scores, and raw gate records per task
                disp_ids_by_tid: dict[str, list[str]] = {}
                raw_gate_by_tid: dict[str, dict[str, Any]] = {}
                for t in sealed_all:
                    tid = t["task_id"]
                    oof_rec = oof_rec_by_mtr.get((m, tid, pack)) or {}
                    if (m, tid, pack, k) in rendered_disp_by_mtrk:
                        disp_ids = rendered_disp_by_mtrk[(m, tid, pack, k)]
                    else:
                        disp_ids = list((oof_rec.get("mixed_top_k") or {}).get(str(k)) or [])
                    disp_ids_by_tid[tid] = disp_ids
                    d_rows = [feat_by_mtt[(m, tid, cid)] for cid in disp_ids if (m, tid, cid) in feat_by_mtt]
                    cands_scores = oof_rec.get("candidates") or []
                    a_s = {c["test_id"]: float(c["add_score"]) for c in cands_scores}
                    r_s = {c["test_id"]: float(c["review_score"]) for c in cands_scores}
                    raw_gate_by_tid[tid] = compute_task_gate_raw_scores(
                        displayed_rows=d_rows,
                        p0_is_empty=(len(t["p0_set"]) == 0),
                        add_scores=a_s,
                        review_scores=r_s,
                    )

                for pol_name, pol_budget in DIAG_POLICIES:
                    reason_pos_tasks = defaultdict(int)
                    reason_all_tasks = defaultdict(int)
                    reason_joint_pp = defaultdict(float)
                    reason_add_pp = defaultdict(float)
                    reason_remove_pp = defaultdict(float)
                    reason_fn_opp = defaultdict(int)
                    reason_fp_opp = defaultdict(int)
                    total_trig = 0
                    exact_total = 0
                    exact_trig = 0
                    neg_empty_total = 0
                    neg_empty_trig = 0
                    v_joint_total_pp = 0.0

                    # Evaluate all sealed tasks for trigger counts
                    diag_by_tid: dict[str, dict[str, Any]] = {}
                    for t in sealed_all:
                        tid = t["task_id"]
                        g_obj = gate_by_fold[t["repo"]]
                        if pol_name == "new_gate_eligible_only":
                            diag = g_obj.diagnose_task(raw_gate_by_tid[tid], threshold=0.0)
                            trig = diag["eligible_only_trigger"]
                            reason = "triggered" if trig else "no_eligible_candidate"
                        elif pol_name == "new_gate_all_eligible":
                            diag = g_obj.diagnose_task(raw_gate_by_tid[tid], threshold=1e-9)
                            trig = diag["triggered"]
                            reason = diag["block_reason"]
                        else:
                            thr = g_obj.budget_thresholds[float(pol_budget)]
                            diag = g_obj.diagnose_task(raw_gate_by_tid[tid], threshold=thr)
                            trig = diag["triggered"]
                            reason = diag["block_reason"]
                        diag_by_tid[tid] = {**diag, "final_triggered": trig, "final_reason": reason}
                        if export_gate_decisions_jsonl is not None:
                            gate_decisions_records.append({
                                "model": m,
                                "task_id": tid,
                                "ranker": pack,
                                "k": k,
                                "max_bytes": 8192,
                                "policy": pol_name,
                                "triggered": trig,
                                "winning_entry": diag["winning_entry"],
                                "block_reason": reason,
                            })
                        reason_all_tasks[reason] += 1
                        if trig:
                            total_trig += 1
                        if t["is_negative"] and len(t["p0_set"]) == 0:
                            neg_empty_total += 1
                            if trig:
                                neg_empty_trig += 1

                    # Evaluate positive tasks (156 denominator; zero double-counting: whole task either triggered or blocked)
                    for t in pos_tasks:
                        tid = t["task_id"]
                        p0_set = t["p0_set"]
                        g_set = t["gold_set"]
                        _, _, _, bf1 = _set_metrics(p0_set, g_set)
                        is_exact = (p0_set == g_set)
                        if is_exact:
                            exact_total += 1

                        if not t["sealed"]:
                            continue
                        ord_b = disp_ids_by_tid.get(tid) or []
                        b_set = set(ord_b)
                        oracles = compute_five_oracles(p0_set, g_set, ord_b)
                        j_pp = (_set_metrics(oracles["Joint"], g_set)[3] - bf1) * 100.0 / max(1, n_pos)
                        a_pp = (_set_metrics(oracles["Add"], g_set)[3] - bf1) * 100.0 / max(1, n_pos)
                        r_pp = (_set_metrics(oracles["Remove"], g_set)[3] - bf1) * 100.0 / max(1, n_pos)
                        v_joint_total_pp += j_pp

                        fn_vis = len((g_set - p0_set) & b_set)
                        fp_vis = len((p0_set - g_set) & b_set)
                        d_info = diag_by_tid[tid]
                        reason = d_info["final_reason"]
                        trig = d_info["final_triggered"]
                        if is_exact and trig:
                            exact_trig += 1

                        reason_pos_tasks[reason] += 1
                        reason_joint_pp[reason] += j_pp
                        reason_add_pp[reason] += a_pp
                        reason_remove_pp[reason] += r_pp
                        reason_fn_opp[reason] += fn_vis
                        reason_fp_opp[reason] += fp_vis

                        if pack == "B0" and k == 8 and pol_name == "new_gate_b40":
                            b0_k8_b40_by_model_tid[m][tid] = {
                                "repo": t["repo"],
                                "triggered": trig,
                                "block_reason": reason,
                                "winning_entry": d_info["winning_entry"],
                                "task_percentile": round(d_info["task_percentile"], 6),
                                "visible_fn": fn_vis,
                                "visible_fp": fp_vis,
                                "v_joint_contrib_pp": round(j_pp, 6),
                            }

                        if pack == "B0" and k == 8 and pol_name in ("new_gate_eligible_only", "new_gate_all_eligible", "new_gate_b40"):
                            e_map = d_info["entries"]
                            per_task_rows.append({
                                "model": m,
                                "task_id": tid,
                                "repo": t["repo"],
                                "pack": pack,
                                "k": k,
                                "policy": pol_name,
                                "p0_empty": len(p0_set) == 0,
                                "triggered": trig,
                                "block_reason": reason,
                                "winning_entry": d_info["winning_entry"],
                                "task_percentile": round(d_info["task_percentile"], 6),
                                "threshold": round(d_info["threshold"], 6),
                                "g_empty_elig": e_map["G-empty"]["eligible"],
                                "g_empty_ref_n": e_map["G-empty"]["ref_size"],
                                "g_empty_pct": round(e_map["G-empty"]["percentile"], 6),
                                "g_add_elig": e_map["G-add"]["eligible"],
                                "g_add_ref_n": e_map["G-add"]["ref_size"],
                                "g_add_pct": round(e_map["G-add"]["percentile"], 6),
                                "g_review_elig": e_map["G-review"]["eligible"],
                                "g_review_ref_n": e_map["G-review"]["ref_size"],
                                "g_review_pct": round(e_map["G-review"]["percentile"], 6),
                                "visible_fn": fn_vis,
                                "visible_fp": fp_vis,
                                "v_joint_contrib_pp": round(j_pp, 6),
                                "v_add_contrib_pp": round(a_pp, 6),
                                "v_remove_contrib_pp": round(r_pp, 6),
                            })

                    for br in BLOCK_REASONS:
                        gate_loss_rows.append({
                            "model": m,
                            "pack": pack,
                            "k": k,
                            "policy": pol_name,
                            "block_reason": br,
                            "all_sealed_tasks": reason_all_tasks[br],
                            "pos_tasks": reason_pos_tasks[br],
                            "joint_pp_in_bucket": round(reason_joint_pp[br], 4),
                            "add_pp_in_bucket": round(reason_add_pp[br], 4),
                            "remove_pp_in_bucket": round(reason_remove_pp[br], 4),
                            "fn_opp_in_bucket": reason_fn_opp[br],
                            "fp_opp_in_bucket": reason_fp_opp[br],
                            "v_joint_total_pp": round(v_joint_total_pp, 4),
                            "total_triggered": total_trig,
                            "total_trig_rate": round(total_trig / max(1, len(sealed_all)), 4),
                            "exact_trig_rate": round(exact_trig / max(1, exact_total), 4),
                            "neg_empty_trig_rate": round(neg_empty_trig / max(1, neg_empty_total), 4),
                        })

                # T7b: Equal-cost ideal ceiling curves (HOST-ONLY, never feeds back to dispatch!)
                if compute_ceiling:
                    all_task_gains: list[float] = []
                    elig_task_gains: list[float] = []
                    v_total_pp = 0.0
                    for t in sealed_all:
                        tid = t["task_id"]
                        g_obj = gate_by_fold[t["repo"]]
                        is_elig = g_obj.diagnose_task(raw_gate_by_tid[tid], threshold=0.0)["eligible_only_trigger"]
                        if t["is_positive"]:
                            p0_s, g_s = t["p0_set"], t["gold_set"]
                            _, _, _, bf1 = _set_metrics(p0_s, g_s)
                            ord_b = disp_ids_by_tid.get(tid) or []
                            jf1 = _set_metrics(compute_five_oracles(p0_s, g_s, ord_b)["Joint"], g_s)[3]
                            gain_pp = (jf1 - bf1) * 100.0 / max(1, n_pos)
                        else:
                            gain_pp = 0.0
                        v_total_pp += gain_pp
                        all_task_gains.append(gain_pp)
                        if is_elig:
                            elig_task_gains.append(gain_pp)
                    all_task_gains.sort(reverse=True)
                    elig_task_gains.sort(reverse=True)

                    # Match exact review counts of each evaluated policy
                    pol_actual = {
                        r["policy"]: (r["total_triggered"], r["joint_pp_in_bucket"])
                        for r in gate_loss_rows
                        if r["model"] == m and r["pack"] == pack and r["k"] == k and r["block_reason"] == "triggered"
                    }
                    for pol_name, _ in DIAG_POLICIES:
                        m_rev, cur_pp = pol_actual[pol_name]
                        ceil_all = sum(all_task_gains[:m_rev])
                        ceil_elig = sum(elig_task_gains[: min(m_rev, len(elig_task_gains))])
                        ceiling_rows.append({
                            "model": m,
                            "pack": pack,
                            "k": k,
                            "policy_ref": pol_name,
                            "review_count": m_rev,
                            "review_rate": round(m_rev / max(1, len(sealed_all)), 4),
                            "v_total_pp": round(v_total_pp, 4),
                            "oracle_all_tasks_pp": round(ceil_all, 4),
                            "oracle_eligible_only_pp": round(ceil_elig, 4),
                            "current_gate_pp": round(cur_pp, 4),
                            "gap_eligibility_pp": round(ceil_all - ceil_elig, 4),
                            "gap_scoring_pp": round(ceil_elig - cur_pp, 4),
                            "current_vs_oracle_all_ratio": round(cur_pp / ceil_all, 4) if ceil_all > 1e-12 else 0.0,
                            "current_vs_oracle_elig_ratio": round(cur_pp / ceil_elig, 4) if ceil_elig > 1e-12 else 0.0,
                        })

    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    loss_csv = output_dir / "gate-loss.csv"
    pt_csv = output_dir / "gate-loss-per-task.csv"
    _write_csv(loss_csv, gate_loss_rows)
    _write_csv(pt_csv, per_task_rows)

    # Render concise summary MD focusing on B0 k=8
    md = [
        "# T7a 门控损失诊断报告（只诊断，不改规则）",
        "",
        f"- 诊断时间：`{now_utc()}`",
        f"- 候选来源：`{'T6a 8 KiB 真实展示名单' if rendered_disp_by_mtrk else 'T5b ranked-oof.jsonl 前 k 名'}`",
        "",
        "## B0 Top-8 损失拆解（按互斥原因，整题复查无重复计损）",
        "",
        "| 模型 | 策略 | 原因桶 | 全部题数 | 正例题数 | Joint 贡献/损失 (pp) | Add 机会 (pp) | Remove 机会 (pp) | 可见 FN | 可见 FP | 总触发率 | Neg空答触发率 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for r in gate_loss_rows:
        if r["pack"] == "B0" and r["k"] == 8 and r["policy"] in ("new_gate_eligible_only", "new_gate_all_eligible", "new_gate_b40"):
            md.append(
                f"| `{r['model']}` | `{r['policy']}` | `{r['block_reason']}` | {r['all_sealed_tasks']} | {r['pos_tasks']} | "
                f"{r['joint_pp_in_bucket']:.4f} | {r['add_pp_in_bucket']:.4f} | {r['remove_pp_in_bucket']:.4f} | "
                f"{r['fn_opp_in_bucket']} | {r['fp_opp_in_bucket']} | {r['total_trig_rate']:.1%} | {r['neg_empty_trig_rate']:.1%} |"
            )
    (output_dir / "gate-loss-summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    # T7b outputs: gate-ceiling.csv, model-divergence-b0-k8.csv, gate-ceiling-summary.md
    divergence_rows: list[dict[str, Any]] = []
    if compute_ceiling:
        _write_csv(output_dir / "gate-ceiling.csv", ceiling_rows)
        if len(models) >= 2:
            m0, m1 = models[0], models[1]
            d0, d1 = b0_k8_b40_by_model_tid.get(m0) or {}, b0_k8_b40_by_model_tid.get(m1) or {}
            for tid in sorted(set(d0) & set(d1)):
                r0, r1 = d0[tid], d1[tid]
                if r0["triggered"] != r1["triggered"] or r0["block_reason"] != r1["block_reason"]:
                    divergence_rows.append({
                        "task_id": tid,
                        "repo": r0["repo"],
                        f"{m0}_triggered": r0["triggered"],
                        f"{m0}_reason": r0["block_reason"],
                        f"{m0}_pct": r0["task_percentile"],
                        f"{m0}_joint_pp": r0["v_joint_contrib_pp"],
                        f"{m1}_triggered": r1["triggered"],
                        f"{m1}_reason": r1["block_reason"],
                        f"{m1}_pct": r1["task_percentile"],
                        f"{m1}_joint_pp": r1["v_joint_contrib_pp"],
                    })
            divergence_rows.sort(
                key=lambda x: -max(float(x[f"{m0}_joint_pp"]), float(x[f"{m1}_joint_pp"]))
            )
            _write_csv(output_dir / "model-divergence-b0-k8.csv", divergence_rows)

        cmd = [
            "# T7b 同等成本理想上限曲线与双模型分歧报告（仅宿主诊断，严禁回流派题）",
            "",
            f"- 审计时间：`{now_utc()}`",
            "",
            "## B0 (k=6 / 8 / 12) 同复查题数三条曲线对比",
            "",
            "| 模型 | k | 参照策略 | 复查题数 (率) | V 总上限 | 理想上限(全部任务) | 理想上限(仅合格) | 现有门控 | 资格差距 | 打分差距 | 现有/合格上限 |",
            "|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ]
        for r in ceiling_rows:
            if r["pack"] == "B0" and r["policy_ref"] in ("new_gate_b30", "new_gate_b40", "new_gate_b50", "new_gate_eligible_only"):
                cmd.append(
                    f"| `{r['model']}` | {r['k']} | `{r['policy_ref']}` | {r['review_count']} ({r['review_rate']:.1%}) | "
                    f"{r['v_total_pp']:.4f} | {r['oracle_all_tasks_pp']:.4f} | {r['oracle_eligible_only_pp']:.4f} | "
                    f"{r['current_gate_pp']:.4f} | {r['gap_eligibility_pp']:.4f} | {r['gap_scoring_pp']:.4f} | "
                    f"{r['current_vs_oracle_elig_ratio']:.1%} |"
                )
        cmd.extend(["", f"## 双模型 B0 Top-8 (`b40`) 分歧正例题数：`{len(divergence_rows)}`（详见 `model-divergence-b0-k8.csv`）", ""])
        (output_dir / "gate-ceiling-summary.md").write_text("\n".join(cmd) + "\n", encoding="utf-8")

    # T6b: Optional joined public `gate-decisions.jsonl` export
    gate_decisions_audit: dict[str, Any] | None = None
    if export_gate_decisions_jsonl is not None and selected_candidates_jsonl is not None:
        gate_decisions_audit = export_gate_decisions_joined(
            selected_candidates_jsonl=selected_candidates_jsonl,
            gate_decisions_records=gate_decisions_records,
            output_path=export_gate_decisions_jsonl,
        )

    summary = {
        "schema": "v515-t7ab-gate-diagnostics-v1",
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "used_rendered_8kib_ids": bool(rendered_disp_by_mtrk),
        "gate_loss_rows": len(gate_loss_rows),
        "per_task_rows": len(per_task_rows),
        "ceiling_rows": len(ceiling_rows),
        "model_divergence_b0_k8_count": len(divergence_rows),
        "gate_decisions_audit": gate_decisions_audit,
        "gate_loss_csv": str(loss_csv),
    }
    write_json(output_dir / "gate-loss-summary.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T7a/T7b gate loss diagnostics & ideal ceiling")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--ranked-oof", type=Path, required=True)
    parser.add_argument("--frozen-folds-json", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--selected-candidates", type=Path, default=None)
    parser.add_argument("--packs", nargs="+", default=["R0", "R1", "B0", "B3"])
    parser.add_argument("--widths-k", nargs="+", type=int, default=[6, 8, 12])
    parser.add_argument("--compute-ceiling", action="store_true")
    parser.add_argument("--export-gate-decisions", type=Path, default=None)
    args = parser.parse_args()

    res = run_t7a_gate_loss_diagnostics(
        public_features_jsonl=args.public_features,
        ranked_oof_jsonl=args.ranked_oof,
        frozen_folds_json=args.frozen_folds_json,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
        packs=tuple(args.packs),
        widths_k=tuple(args.widths_k),
        selected_candidates_jsonl=args.selected_candidates,
        compute_ceiling=bool(args.compute_ceiling),
        export_gate_decisions_jsonl=args.export_gate_decisions,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
