"""v5.1.5 T7c.3: C2 margin loss reproduction and task-level expected-F1-recovery gate scoring.

Strict anti-leakage protocol:
1. Reproduces exact C2 margin table (`d <= 0.05`, `0.05 < d <= 0.15`, `d > 0.15`) on eligible-but-untriggered tasks.
2. Freezes `B0`, `Top-8` (`8 KiB` rendered lists), original eligibility rules (`C2`), and public features.
3. Outer loop: 7-repo leave-one-repo-out (same PR across both models ALWAYS in the same fold).
4. Inner loop (inside the 6 training repos):
   - Fits inner-LORO `B0` candidate rankers (5 repos -> predict 6th inner repo) so task-level features
     AND training targets (`delta_joint_f1`, `0.0` for negatives) are strictly out-of-fold.
   - Fits two simple regularized task-level models strictly on eligible inner-OOF training tasks:
     - `M1_ridge`: L2-regularized ridge regression predicting `delta_joint_f1`
     - `M2_two_stage`: L2 logistic regression `P(delta > 0 | x)` × L2 ridge `E[delta | delta > 0, x]`
       (automatically falls back to mean positive magnitude when positive-gain training tasks < 15)
   - Freezes budget thresholds (`b30`, `b40`, `b50`) strictly on the 6 training repos' predicted score
     distribution (ineligible tasks get `-inf`, never altering eligibility!).
   - Evaluates held-out repo directly without re-ranking or re-quotaing.
5. Outputs: `gate-margin.csv`, `gate-score-oof.csv`, `gate-score-frontier.csv`,
   `gate-score-by-repo.csv`, and `gate-score-summary.md`.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import json
import math
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_gate_ablation import _fit_inner_oof_scores_for_outer_fold
from .v51_oracle_analysis import _set_metrics, compute_five_oracles
from .v51_ranker import DualPoolRanker, mix_ranked_candidates
from .v51_review_gate import (
    compute_task_gate_raw_scores,
    is_eligible_g_add,
    is_eligible_g_empty,
    is_eligible_g_review,
)

BUDGET_TIERS_T7C3: tuple[tuple[str, float], ...] = (("b30", 0.30), ("b40", 0.40), ("b50", 0.50))
RIDGE_L2_GRID: tuple[float, ...] = (1.0, 10.0, 50.0, 200.0)


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def extract_task_gate_features(
    *,
    displayed_rows: list[dict[str, Any]],
    p0_len: int,
    add_scores: dict[str, float],
    review_scores: dict[str, float],
) -> tuple[list[float], bool]:
    """Extract purely public task-level features from displayed `V` rows and candidate scores.

    Returns `(feature_vector, is_eligible)`.
    """
    p0_empty = (p0_len == 0)
    grec = compute_task_gate_raw_scores(
        displayed_rows=displayed_rows,
        p0_is_empty=p0_empty,
        add_scores=add_scores,
        review_scores=review_scores,
    )
    elig_e = (grec["g_empty_score"] is not None) and bool(grec["g_empty_cands"])
    elig_a = (grec["g_add_score"] is not None) and bool(grec["g_add_cands"])
    elig_r = (grec["g_review_score"] is not None) and bool(grec["g_review_cands"])
    is_elig = bool(elig_e or elig_a or elig_r)

    # Sorted scores among eligible candidates per pool
    e_scores = sorted((float(add_scores.get(cid, 0.0)) for cid in grec["g_empty_cands"]), reverse=True)
    a_scores = sorted((float(add_scores.get(cid, 0.0)) for cid in grec["g_add_cands"]), reverse=True)
    r_scores = sorted((float(review_scores.get(cid, 0.0)) for cid in grec["g_review_cands"]), reverse=True)

    top1_e = e_scores[0] if e_scores else 0.0
    gap_e = (e_scores[0] - e_scores[1]) if len(e_scores) >= 2 else (abs(top1_e) * 0.5 if e_scores else 0.0)
    top1_a = a_scores[0] if a_scores else 0.0
    gap_a = (a_scores[0] - a_scores[1]) if len(a_scores) >= 2 else (abs(top1_a) * 0.5 if a_scores else 0.0)
    top1_r = r_scores[0] if r_scores else 0.0
    gap_r = (r_scores[0] - r_scores[1]) if len(r_scores) >= 2 else (abs(top1_r) * 0.5 if r_scores else 0.0)

    n_exact_prod = sum(1 for r in displayed_rows if r.get("a_target_call_match") == "exact_prod_binding")
    n_param_ge3 = sum(
        1 for r in displayed_rows
        if r.get("a_case_table_owner") == "parametrize_table" and (r.get("a_case_rows_known") or 0) >= 3
    )
    n_uncov_axis = sum(1 for r in displayed_rows if bool(r.get("a_p0_uncovered_axis")))
    n_flowing = sum(1 for r in displayed_rows if bool(r.get("has_flowing_boundary")))
    n_mock = sum(1 for r in displayed_rows if bool(r.get("has_mock_interception")))
    n_in_p0 = sum(1 for r in displayed_rows if bool(r.get("in_p0")))
    max_raw = max((float(r.get("raw_score") or 0.0) for r in displayed_rows), default=0.0)
    all_a = sorted((float(add_scores.get(r["test_id"], 0.0)) for r in displayed_rows if not r.get("in_p0")), reverse=True)
    mean_top3_a = (sum(all_a[:3]) / len(all_a[:3])) if all_a else 0.0

    vec = [
        1.0 if p0_empty else 0.0,
        math.log1p(max(0, p0_len)),
        float(len(displayed_rows)) / 8.0,
        1.0 if elig_e else 0.0,
        1.0 if elig_a else 0.0,
        1.0 if elig_r else 0.0,
        top1_e,
        gap_e,
        math.log1p(len(e_scores)),
        top1_a,
        gap_a,
        math.log1p(len(a_scores)),
        top1_r,
        gap_r,
        math.log1p(len(r_scores)),
        float(n_exact_prod) / 8.0,
        float(n_param_ge3) / 8.0,
        float(n_uncov_axis) / 8.0,
        float(n_flowing) / 8.0,
        float(n_mock) / 8.0,
        float(n_in_p0) / 8.0,
        math.log1p(max(0.0, max_raw)),
        mean_top3_a,
    ]
    return vec, is_elig


def _standardize_fit_transform(X: list[list[float]]) -> tuple[list[list[float]], list[float], list[float]]:
    if not X:
        return [], [], []
    d = len(X[0])
    n = len(X)
    means = [sum(row[j] for row in X) / n for j in range(d)]
    stds = []
    for j in range(d):
        var = sum((row[j] - means[j]) ** 2 for row in X) / n
        s = math.sqrt(var)
        stds.append(s if s > 1e-8 else 1.0)
    Xs = [[(row[j] - means[j]) / stds[j] for j in range(d)] for row in X]
    return Xs, means, stds


def _standardize_apply(X: list[list[float]], means: list[float], stds: list[float]) -> list[list[float]]:
    d = len(means)
    return [[(row[j] - means[j]) / stds[j] for j in range(d)] for row in X]


def _solve_linear_system(A: list[list[float]], b: list[float]) -> list[float]:
    """Deterministic Gaussian elimination with partial pivoting (pure Python)."""
    n = len(b)
    M = [list(A[i]) + [b[i]] for i in range(n)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            continue
        M[col], M[piv] = M[piv], M[col]
        pv = M[col][col]
        for j in range(col, n + 1):
            M[col][j] /= pv
        for r in range(n):
            if r != col and abs(M[r][col]) > 1e-15:
                fac = M[r][col]
                for j in range(col, n + 1):
                    M[r][j] -= fac * M[col][j]
    return [M[i][n] for i in range(n)]


class PureRidgeRegressor:
    """Deterministic weighted L2 ridge regression with intercept."""

    def __init__(self, l2: float = 10.0) -> None:
        self.l2 = float(l2)
        self.means: list[float] = []
        self.stds: list[float] = []
        self.w: list[float] = []
        self.bias: float = 0.0

    def fit(self, X: list[list[float]], y: list[float], weights: list[float] | None = None) -> "PureRidgeRegressor":
        if not X:
            return self
        Xs, self.means, self.stds = _standardize_fit_transform(X)
        n = len(Xs)
        d = len(Xs[0])
        ws = weights if weights is not None else [1.0] * n
        # Augment with intercept (unregularized) at index d
        p = d + 1
        A = [[0.0] * p for _ in range(p)]
        b = [0.0] * p
        for i in range(n):
            wi = float(ws[i])
            xi = Xs[i] + [1.0]
            yi = float(y[i])
            for r in range(p):
                b[r] += wi * xi[r] * yi
                xr = wi * xi[r]
                for c in range(r, p):
                    A[r][c] += xr * xi[c]
        for r in range(p):
            for c in range(r):
                A[r][c] = A[c][r]
        for j in range(d):
            A[j][j] += self.l2
        A[d][d] += 1e-8
        sol = _solve_linear_system(A, b)
        self.w = sol[:d]
        self.bias = sol[d]
        return self

    def predict(self, X: list[list[float]]) -> list[float]:
        if not X or not self.w:
            return [self.bias for _ in X]
        Xs = _standardize_apply(X, self.means, self.stds)
        return [self.bias + sum(w_j * x_j for w_j, x_j in zip(self.w, row)) for row in Xs]


class PureLogisticClassifier:
    """Deterministic weighted L2 logistic regression via Newton-IRLS (small d=23 -> ~8 iters, exact)."""

    def __init__(self, l2: float = 10.0, max_iter: int = 20) -> None:
        self.l2 = float(l2)
        self.max_iter = max_iter
        self.means: list[float] = []
        self.stds: list[float] = []
        self.w: list[float] = []
        self.bias: float = 0.0

    def fit(self, X: list[list[float]], y_bin: list[float], weights: list[float] | None = None) -> "PureLogisticClassifier":
        if not X:
            return self
        Xs, self.means, self.stds = _standardize_fit_transform(X)
        n = len(Xs)
        d = len(Xs[0])
        p = d + 1
        ws = weights if weights is not None else [1.0] * n
        theta = [0.0] * p

        for _ in range(self.max_iter):
            grad = [0.0] * p
            H = [[0.0] * p for _ in range(p)]
            for i in range(n):
                wi = float(ws[i])
                xi = Xs[i] + [1.0]
                z = max(-30.0, min(30.0, sum(theta[j] * xi[j] for j in range(p))))
                prob = 1.0 / (1.0 + math.exp(-z))
                diff = wi * (prob - float(y_bin[i]))
                w_var = wi * max(1e-6, prob * (1.0 - prob))
                for r in range(p):
                    grad[r] += diff * xi[r]
                    xr = w_var * xi[r]
                    for c in range(r, p):
                        H[r][c] += xr * xi[c]
            for r in range(p):
                for c in range(r):
                    H[r][c] = H[c][r]
            for j in range(d):
                grad[j] += self.l2 * theta[j]
                H[j][j] += self.l2
            H[d][d] += 1e-6
            step = _solve_linear_system(H, grad)
            max_step = max(abs(s) for s in step)
            for j in range(p):
                theta[j] -= step[j]
            if max_step < 1e-6:
                break

        self.w = theta[:d]
        self.bias = theta[d]
        return self

    def predict_proba(self, X: list[list[float]]) -> list[float]:
        if not X or not self.w:
            return [0.5 for _ in X]
        Xs = _standardize_apply(X, self.means, self.stds)
        out = []
        for row in Xs:
            z = max(-30.0, min(30.0, self.bias + sum(w_j * x_j for w_j, x_j in zip(self.w, row))))
            out.append(1.0 / (1.0 + math.exp(-z)))
        return out


class TwoStageExpectedGainModel:
    """`P(delta > 0 | x) * E[delta | delta > 0, x]` with automatic constant-magnitude fallback."""

    def __init__(self, l2: float = 10.0, min_pos_for_mag_reg: int = 15) -> None:
        self.l2 = float(l2)
        self.min_pos_for_mag_reg = min_pos_for_mag_reg
        self.clf = PureLogisticClassifier(l2=l2)
        self.mag_reg: PureRidgeRegressor | None = None
        self.const_mag: float = 0.0

    def fit(self, X: list[list[float]], y: list[float], weights: list[float] | None = None) -> "TwoStageExpectedGainModel":
        if not X:
            return self
        y_bin = [1.0 if v > 1e-12 else 0.0 for v in y]
        self.clf.fit(X, y_bin, weights=weights)
        pos_idx = [i for i, v in enumerate(y) if v > 1e-12]
        if not pos_idx:
            self.const_mag = 0.0
            self.mag_reg = None
            return self
        w_pos = [weights[i] if weights else 1.0 for i in pos_idx]
        self.const_mag = sum(y[i] * w for i, w in zip(pos_idx, w_pos)) / max(1e-12, sum(w_pos))
        if len(pos_idx) >= self.min_pos_for_mag_reg:
            self.mag_reg = PureRidgeRegressor(l2=self.l2).fit(
                [X[i] for i in pos_idx], [y[i] for i in pos_idx], weights=w_pos
            )
        else:
            self.mag_reg = None
        return self

    def predict(self, X: list[list[float]]) -> list[float]:
        probs = self.clf.predict_proba(X)
        if self.mag_reg is not None:
            mags = [max(0.0, m) for m in self.mag_reg.predict(X)]
        else:
            mags = [self.const_mag for _ in X]
        return [p * m for p, m in zip(probs, mags)]


def compute_c2_margin_table(t7c_oof_csv: Path, output_dir: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Reproduce exact C2 margin-to-threshold table (`d <= 0.05`, `0.05 < d <= 0.15`, `d > 0.15`)."""
    rows_raw: list[dict[str, str]] = []
    with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["group"] == "C2" and int(r["k"]) == 8 and r["budget"] == "b40":
                rows_raw.append(r)

    per_task_margins: list[dict[str, Any]] = []
    bucket_stats: dict[tuple[str, str], dict[str, float]] = defaultdict(lambda: defaultdict(float))

    for r in rows_raw:
        if r["triggered"] == "True" or r["block_reason"] == "no_eligible_candidate":
            continue
        diffs: list[float] = []
        for prefix in ("g_empty", "g_add", "g_review"):
            if r[f"{prefix}_elig"] == "True":
                thr = float(r[f"{prefix}_thr"])
                pct = float(r[f"{prefix}_pct"])
                diffs.append(thr - pct)
        if not diffs:
            continue
        d_min = min(diffs)
        if d_min <= 0.05 + 1e-12:
            bkt = "d_le_0.05"
        elif d_min <= 0.15 + 1e-12:
            bkt = "0.05_lt_d_le_0.15"
        else:
            bkt = "d_gt_0.15"

        j_pp = float(r["v_joint_contrib_pp"])
        m = r["model"]
        per_task_margins.append({
            "model": m,
            "task_id": r["task_id"],
            "repo": r["repo"],
            "dataset": r["dataset"],
            "p0_empty": r["p0_empty"],
            "min_margin_d": round(d_min, 6),
            "margin_bucket": bkt,
            "v_joint_contrib_pp": round(j_pp, 6),
        })
        for key_b in (bkt, "total"):
            st = bucket_stats[(m, key_b)]
            st["tasks"] += 1
            if j_pp > 1e-12:
                st["benefited_tasks"] += 1
            st["loss_pp"] += j_pp

    margin_csv = output_dir / "gate-margin.csv"
    if per_task_margins:
        with margin_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(per_task_margins[0].keys()))
            w.writeheader()
            w.writerows(per_task_margins)

    summary_map: dict[str, Any] = {}
    for (m, bkt), st in sorted(bucket_stats.items()):
        summary_map.setdefault(m, {})[bkt] = {
            "benefited_tasks": int(st["benefited_tasks"]),
            "total_tasks": int(st["tasks"]),
            "loss_pp": round(st["loss_pp"], 4),
        }
    return per_task_margins, summary_map


def run_t7c3_expected_gain_eval(
    *,
    public_features_jsonl: Path,
    ranked_oof_jsonl: Path,
    selected_candidates_jsonl: Path,
    frozen_folds_json: Path,
    t7c_oof_csv: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Run T7c.3 margin reproduction + strict nested 7-repo OOF expected-F1-recovery gate scoring."""
    output_dir.mkdir(parents=True, exist_ok=True)
    _, margin_summary = compute_c2_margin_table(t7c_oof_csv, output_dir)

    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)
    folds_doc = read_json(frozen_folds_json)
    outer_repos: list[str] = list(folds_doc["outer_repos"])
    l2_b0_by_fold: dict[str, float] = dict((folds_doc.get("selected_l2_by_pack_and_fold") or {}).get("B0") or {})

    # Load public features, B0 OOF scores, and T6b 8 KiB rendered B0 Top-8 lists
    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    feat_by_mtt: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            mt = (str(r["model_profile"]), str(r["task_id"]))
            feats_by_mt[mt].append(r)
            feat_by_mtt[(mt[0], mt[1], str(r["test_id"]))] = r

    oof_b0_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for ln in ranked_oof_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == "B0":
                oof_b0_by_mt[(str(r["model"]), str(r["task_id"]))] = r

    sel_b0_k8: dict[tuple[str, str], list[str]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == "B0" and int(r["k"]) == 8 and int(r["max_bytes"]) == 8192:
                sel_b0_k8[(str(r["model"]), str(r["task_id"]))] = list(r.get("displayed_candidate_ids") or [])

    # Build canonical tasks & training bundles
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
            lv = all_labels.get(tid) if sname == "train_pos157" else None
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or [])) if lv is not None else set()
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

    # Compute strict inner-LORO OOF candidate scores inside each outer training fold (zero leakage!)
    jobs = [
        (held_out_repo, outer_repos, [b for b in train_bundles_all if b["repo"] != held_out_repo], l2_b0_by_fold.get(held_out_repo, 10.0))
        for held_out_repo in outer_repos
    ]
    with ProcessPoolExecutor(max_workers=min(7, len(jobs))) as pool:
        fold_res = list(pool.map(_fit_inner_oof_scores_for_outer_fold, jobs))
    inner_oof_by_fold = {repo: oof_s for repo, _, oof_s in fold_res}

    # For each outer fold, fit M1_ridge and M2_two_stage strictly on inner-OOF eligible training tasks & freeze thresholds
    oof_preds: dict[tuple[str, str, str], tuple[bool, float, dict[str, float]]] = {}  # (model_kind, m, tid) -> (elig, pred_score, thr_by_b)
    for held_out_repo in outer_repos:
        tr_bundles = [b for b in train_bundles_all if b["repo"] != held_out_repo]
        in_scores = inner_oof_by_fold[held_out_repo]
        inner_repos = [r for r in outer_repos if r != held_out_repo]

        # Build inner-OOF task features & targets for training fold
        tr_records: list[dict[str, Any]] = []
        for b in tr_bundles:
            a_s, r_s = in_scores[(b["model"], b["task_id"])]
            chosen = mix_ranked_candidates(task_rows=b["rows"], add_scores=a_s, review_scores=r_s, k=8, add_only=False)
            vec, is_elig = extract_task_gate_features(
                displayed_rows=chosen,
                p0_len=len(b["p0_set"]),
                add_scores=a_s,
                review_scores=r_s,
            )
            if b["is_positive"]:
                _, _, _, bf1 = _set_metrics(b["p0_set"], b["gold_set"])
                disp_ids = [r["test_id"] for r in chosen]
                jf1 = _set_metrics(compute_five_oracles(b["p0_set"], b["gold_set"], disp_ids)["Joint"], b["gold_set"])[3]
                target = max(0.0, jf1 - bf1)
            else:
                target = 0.0
            tr_records.append({
                "repo": b["repo"],
                "vec": vec,
                "is_elig": is_elig,
                "target": target,
                "weight": b["pr_weight"],
            })

        elig_tr = [r for r in tr_records if r["is_elig"]]
        X_tr = [r["vec"] for r in elig_tr]
        y_tr = [r["target"] for r in elig_tr]
        w_tr = [r["weight"] for r in elig_tr]

        # Select L2 strictly via inner LORO MSE on the 6 training repos
        def _select_l2(model_cls: Any) -> float:
            best_l2 = 10.0
            best_mse = 1e18
            for l2 in RIDGE_L2_GRID:
                sq_err = 0.0
                w_sum = 0.0
                for rv in inner_repos:
                    sub_tr = [r for r in elig_tr if r["repo"] != rv]
                    sub_va = [r for r in elig_tr if r["repo"] == rv]
                    if not sub_tr or not sub_va:
                        continue
                    mdl = model_cls(l2=l2).fit([r["vec"] for r in sub_tr], [r["target"] for r in sub_tr], [r["weight"] for r in sub_tr])
                    preds = mdl.predict([r["vec"] for r in sub_va])
                    for r, pr in zip(sub_va, preds):
                        sq_err += r["weight"] * ((pr - r["target"]) ** 2)
                        w_sum += r["weight"]
                mse = sq_err / max(1e-12, w_sum)
                if mse < best_mse - 1e-12:
                    best_mse = mse
                    best_l2 = l2
            return best_l2

        l2_m1 = _select_l2(PureRidgeRegressor)
        l2_m2 = _select_l2(TwoStageExpectedGainModel)
        m1 = PureRidgeRegressor(l2=l2_m1).fit(X_tr, y_tr, weights=w_tr)
        m2 = TwoStageExpectedGainModel(l2=l2_m2).fit(X_tr, y_tr, weights=w_tr)

        # Freeze budget thresholds strictly on training fold's predicted scores (ineligible -> -inf!)
        def _freeze_thresholds(mdl: Any) -> dict[str, float]:
            all_tr_scores: list[float] = []
            for r in tr_records:
                if r["is_elig"]:
                    all_tr_scores.append(float(mdl.predict([r["vec"]])[0]))
                else:
                    all_tr_scores.append(-1e9)
            all_tr_scores.sort()
            n = len(all_tr_scores)
            out_t: dict[str, float] = {}
            for b_lbl, b_val in BUDGET_TIERS_T7C3:
                idx = max(0, min(n - 1, int((1.0 - b_val) * n)))
                out_t[b_lbl] = max(-1e8, all_tr_scores[idx])
            return out_t

        thrs_m1 = _freeze_thresholds(m1)
        thrs_m2 = _freeze_thresholds(m2)

        # Predict held-out repo tasks directly using held-out OOF B0 scores & T6b 8 KiB rendered lists
        for m in models:
            for t in all_tasks_by_model[m]:
                if t["repo"] != held_out_repo or not t["sealed"]:
                    continue
                tid = t["task_id"]
                disp_ids = sel_b0_k8[(m, tid)]
                d_rows = [feat_by_mtt[(m, tid, cid)] for cid in disp_ids if (m, tid, cid) in feat_by_mtt]
                oof_cands = (oof_b0_by_mt.get((m, tid)) or {}).get("candidates") or []
                a_s = {c["test_id"]: float(c["add_score"]) for c in oof_cands}
                r_s = {c["test_id"]: float(c["review_score"]) for c in oof_cands}
                vec, is_elig = extract_task_gate_features(
                    displayed_rows=d_rows,
                    p0_len=len(t["p0_set"]),
                    add_scores=a_s,
                    review_scores=r_s,
                )
                p1 = float(m1.predict([vec])[0]) if is_elig else -1e9
                p2 = float(m2.predict([vec])[0]) if is_elig else -1e9
                oof_preds[("M1_ridge", m, tid)] = (is_elig, p1, thrs_m1)
                oof_preds[("M2_two_stage", m, tid)] = (is_elig, p2, thrs_m2)

    # Load C0 & C2 baseline decisions from T7c.1 OOF CSV for exact side-by-side comparison
    c02_trig: dict[tuple[str, str, str], bool] = {}
    with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
        for r in csv.DictReader(fh):
            if r["group"] in ("C0", "C2") and int(r["k"]) == 8 and r["budget"] == "b40":
                c02_trig[(r["group"], r["model"], r["task_id"])] = (r["triggered"] == "True")

    # Evaluate frontier, per-task OOF, and per-repo breakdowns
    frontier_rows: list[dict[str, Any]] = []
    score_oof_rows: list[dict[str, Any]] = []
    by_repo_rows: list[dict[str, Any]] = []

    for m in models:
        pos_tasks = [t for t in all_tasks_by_model[m] if t["is_positive"]]
        neg_tasks = [t for t in all_tasks_by_model[m] if t["is_negative"]]
        sealed_all = [t for t in all_tasks_by_model[m] if t["sealed"]]
        n_pos = len(pos_tasks)

        gain_by_tid: dict[str, float] = {}
        for t in sealed_all:
            tid = t["task_id"]
            if t["is_positive"]:
                p0_s, g_s = t["p0_set"], t["gold_set"]
                _, _, _, bf1 = _set_metrics(p0_s, g_s)
                jf1 = _set_metrics(compute_five_oracles(p0_s, g_s, sel_b0_k8[(m, tid)])["Joint"], g_s)[3]
                gain_by_tid[tid] = (jf1 - bf1) * 100.0 / max(1, n_pos)
            else:
                gain_by_tid[tid] = 0.0

        v_total_pp = sum(gain_by_tid.values())
        elig_gains_sorted = sorted(
            (gain_by_tid[t["task_id"]] for t in sealed_all if oof_preds[("M1_ridge", m, t["task_id"])][0]),
            reverse=True,
        )
        exact_total = sum(1 for t in pos_tasks if t["p0_set"] == t["gold_set"])
        neg_empty_total = sum(1 for t in neg_tasks if t["sealed"] and len(t["p0_set"]) == 0)

        eval_specs: list[tuple[str, str, float]] = [
            ("C0", "b40", 0.40),
            ("C2", "b40", 0.40),
            *[("M1_ridge", b_lbl, b_val) for b_lbl, b_val in BUDGET_TIERS_T7C3],
            *[("M2_two_stage", b_lbl, b_val) for b_lbl, b_val in BUDGET_TIERS_T7C3],
        ]

        for mkind, b_lbl, b_val in eval_specs:
            trig_cnt = 0
            exact_trig = 0
            neg_empty_trig = 0
            trig_gains: list[float] = []
            repo_acc: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))

            for t in sealed_all:
                tid = t["task_id"]
                if mkind in ("C0", "C2"):
                    trig = c02_trig.get((mkind, m, tid), False)
                    is_elig = oof_preds[("M1_ridge", m, tid)][0]
                    pred_s = 0.0
                    thr = 0.0
                else:
                    is_elig, pred_s, thrs = oof_preds[(mkind, m, tid)]
                    thr = thrs[b_lbl]
                    trig = bool(is_elig and pred_s >= thr)

                g_pp = gain_by_tid[tid]
                if trig:
                    trig_cnt += 1
                    if t["is_positive"]:
                        trig_gains.append(g_pp)
                        if t["p0_set"] == t["gold_set"]:
                            exact_trig += 1
                    elif t["is_negative"] and len(t["p0_set"]) == 0:
                        neg_empty_trig += 1

                if b_lbl == "b40":
                    score_oof_rows.append({
                        "model": m,
                        "scorer": mkind,
                        "budget": b_lbl,
                        "task_id": tid,
                        "repo": t["repo"],
                        "dataset": t["dataset"],
                        "eligible": is_elig,
                        "pred_score": round(pred_s, 8) if pred_s > -1e8 else "",
                        "threshold": round(thr, 8) if thr > -1e8 else "",
                        "triggered": trig,
                        "v_joint_contrib_pp": round(g_pp, 6),
                    })
                    if t["is_positive"]:
                        ra = repo_acc[t["repo"]]
                        ra["pos_tasks"] += 1
                        ra["triggered"] += int(trig)
                        ra["v_pp"] += g_pp
                        if trig:
                            ra["trig_pp"] += g_pp

            trig_pp = sum(trig_gains)
            max_single_pp = max(trig_gains, default=0.0)
            minus_top1_pp = trig_pp - max_single_pp
            trig_rate = trig_cnt / max(1, len(sealed_all))
            exact_rate = exact_trig / max(1, exact_total)
            neg_empty_rate = neg_empty_trig / max(1, neg_empty_total)
            retention = (trig_pp / v_total_pp) if v_total_pp > 1e-12 else 0.0
            ceil_elig = sum(elig_gains_sorted[: min(trig_cnt, len(elig_gains_sorted))])
            meets = (
                trig_rate <= 0.50
                and exact_rate <= 0.40
                and neg_empty_rate <= 0.40
                and retention >= 0.85
            )
            frontier_rows.append({
                "model": m,
                "scorer": mkind,
                "budget": b_lbl,
                "review_count": trig_cnt,
                "sealed_total": len(sealed_all),
                "review_rate": round(trig_rate, 4),
                "budget_overshoot": round(trig_rate - b_val, 4),
                "exact_trig_rate": round(exact_rate, 4),
                "neg40_empty_trig_rate": round(neg_empty_rate, 4),
                "v_total_pp": round(v_total_pp, 4),
                "triggered_gain_pp": round(trig_pp, 4),
                "max_single_pr_pp": round(max_single_pp, 4),
                "minus_top1_pr_pp": round(minus_top1_pp, 4),
                "retention": round(retention, 4),
                "oracle_elig_at_same_cost_pp": round(ceil_elig, 4),
                "gap_scoring_pp": round(ceil_elig - trig_pp, 4),
                "meets_4_targets": meets,
            })

            if b_lbl == "b40":
                for rp, ra in sorted(repo_acc.items()):
                    by_repo_rows.append({
                        "model": m,
                        "scorer": mkind,
                        "repo": rp,
                        "pos_tasks": int(ra["pos_tasks"]),
                        "triggered": int(ra["triggered"]),
                        "v_pp": round(ra["v_pp"], 4),
                        "triggered_pp": round(ra["trig_pp"], 4),
                    })

    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    _write_csv(output_dir / "gate-score-frontier.csv", frontier_rows)
    _write_csv(output_dir / "gate-score-oof.csv", score_oof_rows)
    _write_csv(output_dir / "gate-score-by-repo.csv", by_repo_rows)

    md = [
        "# T7c.3 门控距离复现与预期可恢复 F1 打分单因素实验报告（固定 B0 Top-8 与原资格）",
        "",
        f"- 审计时间：`{now_utc()}`",
        f"- C2 距离阈值复现：`{margin_summary}`",
        "",
        "## 主对照 B0 Top-8 (8 KiB, b40) — C0 / C2 vs M1_ridge / M2_two_stage",
        "",
        "| 模型 | 打分器 | 复查数(率/偏差) | 满分触发 | Neg空答触发 | 放行收益(pp) | 去最大单题后(pp) | 保留率 | 同名额合格上限 | 打分差距 | 达4标 |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in frontier_rows:
        if r["budget"] == "b40":
            md.append(
                f"| `{r['model']}` | `{r['scorer']}` | {r['review_count']}/{r['sealed_total']} ({r['review_rate']:.1%}, {r['budget_overshoot']:+.1%}) | "
                f"{r['exact_trig_rate']:.1%} | {r['neg40_empty_trig_rate']:.1%} | {r['triggered_gain_pp']:.4f} | "
                f"{r['minus_top1_pr_pp']:.4f} | {r['retention']:.1%} | {r['oracle_elig_at_same_cost_pp']:.4f} | "
                f"{r['gap_scoring_pp']:.4f} | `{'YES' if r['meets_4_targets'] else 'no'}` |"
            )
    (output_dir / "gate-score-summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    return {
        "schema": "v515-t7c3-score-eval-summary-v1",
        "live_model_calls_made": 0,
        "margin_summary": margin_summary,
        "frontier_rows": len(frontier_rows),
        "oof_rows": len(score_oof_rows),
        "passed": True,
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T7c.3 margin reproduction & expected-F1-recovery gate scoring")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--ranked-oof", type=Path, required=True)
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--frozen-folds-json", type=Path, required=True)
    parser.add_argument("--t7c-oof-csv", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    res = run_t7c3_expected_gain_eval(
        public_features_jsonl=args.public_features,
        ranked_oof_jsonl=args.ranked_oof,
        selected_candidates_jsonl=args.selected_candidates,
        frozen_folds_json=args.frozen_folds_json,
        t7c_oof_csv=args.t7c_oof_csv,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
