"""Multi-width (`N in {4, 6, 8, 12}`) dual-pool Top-N ranker (`W6`, `v5.2` TN3 finalist).

Finalized offline dual-pool ranking, quota allocation, and rank-banded tail-pruning policy
selected in `experiment-artifacts/analysis/v52-top-n-20261223/tn3-selection.md`:
- `W6@8` (`n_budget = 8`): primary full-budget configuration.
- `W6@6` (`n_budget = 6`): low-distractor, low-`TP`-exposure short-list finalist control.

Design invariants:
- Zero external ML dependencies (deterministic pure-Python damped Newton-IRLS L2 logistic regression).
- Strict zero-leakage: fits strictly on inner repository folds (`repo_fold`), never inspecting
  repository names, PR numbers, raw test paths, or held-out labels.
- Four mechanisms:
  1. Base review cap `floor(N / 4)` with cross-pool backfill.
  2. Equal-capacity (`<= orig_d_capacity`) `D_old + EqRRF` RRF addition pool + pool-origin-invariant
     9-feature EqRRF inner-CV probability blend (`N <= 6` non-degradation head constraint; `N >= 8` deep recall).
  3. Two-tier review priority (`Tier-1`: `D & P0 & review_hook` > `Tier-2`: `P0 \\ D` with 0/5 EqRRF channel hits)
     protected by conjunctive `TP` exemption (`exact_prod_binding` AND `b_has_explicit_task_kwarg`).
  4. Rank-banded zero-train-FN-loss tail-noise pruning (`0.85 / 0.78 / 0.80` safety factors) with
     monotonic dead-slot transfer strictly to remaining qualified `Tier-1/2` review items.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from operator import mul
from pathlib import Path
import re
from typing import Any, Sequence

WIDTHS_N: tuple[int, ...] = (4, 6, 8, 12)
POOL_RRF_K: float = 60.0
W6_POLICY_NAME: str = "tn3n_w6_strict_zero_fnslip_rankband_freeslot"


def compute_eqrrf_5channel_ranks(
    index: Any,
    clues: Any,
    canonical_p0: list[str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]]]:
    """Compute zero-oracle 5-channel Equal-Weight Reciprocal Rank Fusion (`EqRRF`, k=60) over `index.all_tests`."""
    from public_static_evidence.analyzers import _bm25_prose_top_k  # type: ignore

    explicit_leaves: dict[str, dict[str, Any]] = {}
    matched_prod_defs: dict[str, list[dict[str, Any]]] = {}
    for item in clues.explicit_symbols:
        sym = item["symbol"]
        leaf = sym.rsplit(".", 1)[-1].lower()
        if len(leaf) >= 3:
            explicit_leaves.setdefault(leaf, item)
            pdefs = index.prod_by_leaf_lower.get(leaf)
            if pdefs:
                matched_prod_defs[leaf] = pdefs[:8]
    for inf in clues.inferred_symbol_stems:
        st = inf["stem"].lower()
        for pleaf, pdefs in index.prod_by_leaf_lower.items():
            if pleaf.startswith(st) and len(pleaf) <= len(st) + 4:
                matched_prod_defs.setdefault(pleaf, pdefs[:6])
                explicit_leaves.setdefault(
                    pleaf, {"symbol": pdefs[0]["leaf"], "source": "inferred_stem", "span": inf["span"]}
                )
    if canonical_p0:
        default_sp = (
            clues.explicit_symbols[0]["span"]
            if clues.explicit_symbols
            else {"line_start": 1, "line_end": 1, "quote": ""}
        )
        p0_prod_freq: Counter[str] = Counter()
        for pid in canonical_p0:
            t_m = index.tests_by_id.get(pid)
            if not t_m:
                continue
            for lf in t_m.get("called_leaves") or []:
                lf_low = lf.lower()
                if len(lf_low) >= 4 and lf_low in index.prod_by_leaf_lower:
                    callers_cnt = len(index.tests_by_called_leaf_lower.get(lf_low) or [])
                    if 1 <= callers_cnt <= 180:
                        p0_prod_freq[lf_low] += 1
        for lf_low, _cnt in p0_prod_freq.most_common(6):
            pdefs = index.prod_by_leaf_lower.get(lf_low) or []
            if pdefs:
                matched_prod_defs.setdefault(lf_low, pdefs[:6])
                explicit_leaves.setdefault(
                    lf_low, {"symbol": pdefs[0]["leaf"], "source": "p0_inferred_anchor", "span": default_sp}
                )

    ch_call_sc: dict[str, float] = defaultdict(float)
    for leaf_low, clue_meta in explicit_leaves.items():
        weight = 6.5 if leaf_low in matched_prod_defs else 4.0
        if clue_meta.get("source") == "inferred_stem":
            weight *= 0.8
        callers = index.tests_by_called_leaf_lower.get(leaf_low) or []
        idf = 1.0 if len(callers) <= 25 else (0.55 if len(callers) <= 120 else 0.22)
        for tid in callers:
            ch_call_sc[tid] += weight * idf

    explicit_file_stems: set[str] = set()
    for p_item in clues.explicit_paths:
        stem = re.sub(r"^test_|_test$", "", Path(p_item["path"]).stem.lower())
        if len(stem) >= 3 and stem not in {"init", "__init__", "base", "common", "utils", "tests"}:
            explicit_file_stems.add(stem)

    kw_set = set(clues.keywords[:24])
    kwarg_names = {x["param"].lower() for x in clues.explicit_kwargs}
    kwarg_vals = {x["value"].lower() for x in clues.explicit_kwargs if len(x["value"]) >= 2}
    exc_names = {x["name"].lower() for x in clues.exceptions_and_warnings}
    guard_tokens = {x["guard"].lower() for x in clues.backends_and_guards}
    pred_ids = {p["predicate_id"] for p in clues.boundary_predicates}
    want_ns = any(k in kw_set for k in ("__lazy_modules__", "lazy", "import", "serializable", "__all__"))

    ch_path_sc: dict[str, float] = defaultdict(float)
    ch_kw_sc: dict[str, float] = defaultdict(float)
    ch_guard_sc: dict[str, float] = defaultdict(float)

    for t in index.all_tests:
        tid = t["test_id"]
        rel_low = t["rel_path"].lower()
        q_low = t["qual_name"].lower()

        p_sc = 0.0
        for p_item in clues.explicit_paths:
            if rel_low.endswith(p_item["path"].lower()):
                p_sc += 10.0
        for st in explicit_file_stems:
            if st in rel_low:
                p_sc += 3.5
        for leaf_low, c_meta in explicit_leaves.items():
            if len(leaf_low) >= 4 and (leaf_low in q_low or leaf_low in rel_low):
                p_sc += 4.5 if c_meta.get("source") in {"backtick_call", "call_expr", "backtick_ident"} else 2.6
        if kw_set:
            toks = set(re.findall(r"[a-z0-9]{3,}", f"{rel_low} {q_low}"))
            ov = kw_set & toks
            if ov:
                p_sc += 1.0 * min(5, len(ov))
        if p_sc > 0.0:
            ch_path_sc[tid] = p_sc

        k_sc = 0.0
        if "SINGLE_LINE_NO_TRAILING_NEWLINE" in pred_ids and t.get("has_single_line_no_nl_str"):
            k_sc += 4.8
        if "DUPLICATE_OR_MANGLED_KEYS" in pred_ids and t.get("has_dup_csv_or_mangled_key"):
            k_sc += 3.5
        if "NUMERIC_TYPE_OR_SCALAR_VALIDATION" in pred_ids and t.get("has_float_int_literal"):
            k_sc += 4.2
        t_kws = {k.lower() for k in t["kw_names"]}
        kw_ov = kwarg_names & t_kws
        if kw_ov:
            k_sc += 2.2 * len(kw_ov)
        if kwarg_vals:
            t_strs_low = " ".join(t["str_samples"]).lower()
            if any(v in t_strs_low for v in kwarg_vals):
                k_sc += 2.0
        if k_sc > 0.0:
            ch_kw_sc[tid] = k_sc

        g_sc = 0.0
        if exc_names and (exc_names & {x.lower() for x in t["raises_warns"]}):
            g_sc += 3.0
        if guard_tokens:
            decs_low = " ".join(t["decorators"]).lower()
            args_low = " ".join([*t["direct_usefixtures"], *t["arg_names"]]).lower()
            if any(gt in decs_low or gt in args_low for gt in guard_tokens):
                g_sc += 4.0
        if want_ns and t.get("has_namespace_dict"):
            g_sc += 4.8
        if g_sc > 0.0:
            ch_guard_sc[tid] = g_sc

    bm25_top = _bm25_prose_top_k(index, clues, top_k=150)
    ch_bm25_sc = {tid: float(bsc) for tid, bsc in bm25_top if bsc > 0.0}

    def _to_ranks(sc_map: dict[str, float], cap: int = 200) -> dict[str, int]:
        ordered = sorted(sc_map.items(), key=lambda kv: (-kv[1], kv[0]))[:cap]
        return {tid: r_idx for r_idx, (tid, _) in enumerate(ordered, start=1)}

    r_call = _to_ranks(ch_call_sc, 200)
    r_path = _to_ranks(ch_path_sc, 200)
    r_kw = _to_ranks(ch_kw_sc, 200)
    r_guard = _to_ranks(ch_guard_sc, 200)
    r_bm25 = _to_ranks(ch_bm25_sc, 150)

    all_hit_tids = set(r_call) | set(r_path) | set(r_kw) | set(r_guard) | set(r_bm25)
    rrf_entries: list[tuple[float, int, str]] = []
    per_tid_meta: dict[str, dict[str, Any]] = {}
    for tid in all_hit_tids:
        rrf_val = 0.0
        n_hit = 0
        for rmap in (r_call, r_path, r_kw, r_guard, r_bm25):
            rk = rmap.get(tid)
            if rk is not None:
                rrf_val += 1.0 / (POOL_RRF_K + rk)
                n_hit += 1
        rrf_entries.append((rrf_val, n_hit, tid))
        per_tid_meta[tid] = {
            "eqrrf_score": round(rrf_val, 8),
            "eqrrf_channels_hit": n_hit,
            "ch_call_rank": r_call.get(tid, 999),
            "ch_path_rank": r_path.get(tid, 999),
            "ch_kwarg_rank": r_kw.get(tid, 999),
            "ch_guard_rank": r_guard.get(tid, 999),
            "ch_bm25_rank": r_bm25.get(tid, 999),
        }

    rrf_entries.sort(key=lambda x: (-x[0], -x[1], x[2]))
    for full_rk, (_, _, tid) in enumerate(rrf_entries, start=1):
        per_tid_meta[tid]["eqrrf_full_rank"] = full_rk
    return per_tid_meta, matched_prod_defs


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + ez)
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


def _solve_linear(A: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            M[col][col] += 1e-6
            piv = col
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        for r in range(col + 1, n):
            fac = M[r][col] / diag
            if fac == 0.0:
                continue
            mr = M[r]
            mc = M[col]
            for c in range(col, n + 1):
                mr[c] -= fac * mc[c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = M[r][n]
        mr = M[r]
        for c in range(r + 1, n):
            s -= mr[c] * x[c]
        denom = mr[r] if abs(mr[r]) > 1e-12 else 1e-12
        x[r] = s / denom
    return x


def _fit_fast_l2_logistic(
    X: list[list[float]],
    y: list[int],
    sw: list[float],
    l2: float = 15.0,
    n_iter: int = 5,
) -> dict[str, Any]:
    n = len(X)
    if n == 0:
        return {"deg": 0.0}
    d = len(X[0])
    w_sum = sum(sw)
    if w_sum <= 0.0:
        return {"deg": 0.0}
    nw = [w / w_sum for w in sw]
    pos_w = sum(w for w, yi in zip(nw, y) if yi == 1)
    if pos_w <= 1e-12 or pos_w >= 1.0 - 1e-12:
        return {"deg": pos_w}

    means = [0.0] * d
    for row, w in zip(X, nw):
        for j in range(d):
            means[j] += w * row[j]
    stds = [0.0] * d
    for row, w in zip(X, nw):
        for j in range(d):
            diff = row[j] - means[j]
            stds[j] += w * diff * diff
    stds = [math.sqrt(v) if v > 1e-12 else 1.0 for v in stds]
    inv_stds = [1.0 / s for s in stds]

    Z = [[(row[j] - means[j]) * inv_stds[j] for j in range(d)] + [1.0] for row in X]
    p = d + 1
    theta = [0.0] * p
    theta[d] = math.log(pos_w / (1.0 - pos_w))
    lam = float(l2) / max(1.0, float(n))

    for _ in range(n_iter):
        grad = [0.0] * p
        H = [[0.0] * p for _ in range(p)]
        for zi, yi, wi in zip(Z, y, nw):
            s = sum(map(mul, theta, zi))
            pr = _sigmoid(s)
            g_i = wi * (pr - yi)
            h_i = wi * max(pr * (1.0 - pr), 1e-8)
            for j in range(p):
                zj = zi[j]
                grad[j] += g_i * zj
                hzj = h_i * zj
                hj = H[j]
                for k in range(j, p):
                    hj[k] += hzj * zi[k]
        for j in range(d):
            grad[j] += lam * theta[j]
            H[j][j] += lam
        H[d][d] += 1e-8
        for j in range(p):
            for k in range(j):
                H[j][k] = H[k][j]
        step = _solve_linear(H, grad)
        max_st = 0.0
        for j in range(p):
            st = max(-2.5, min(2.5, step[j]))
            theta[j] -= st
            if abs(st) > max_st:
                max_st = abs(st)
        if max_st < 1e-5:
            break

    return {"deg": None, "means": means, "inv_stds": inv_stds, "theta": theta}


def _predict_l2_logistic(model: dict[str, Any], row: list[float]) -> float:
    if model.get("deg") is not None:
        return float(model["deg"])
    means = model["means"]
    inv_stds = model["inv_stds"]
    th = model["theta"]
    d = len(means)
    s = th[d]
    for j in range(d):
        s += th[j] * ((row[j] - means[j]) * inv_stds[j])
    return _sigmoid(s)


def equal_cap_fused_addition_pool(task: dict[str, Any]) -> list[tuple[str, dict[str, Any], float]]:
    """Build equal-capacity (`<= orig_d_capacity`) `D_old + EqRRF` RRF pool excluding `P0`."""
    cap = int(task["orig_d_capacity"])
    if cap <= 0:
        return []
    cands = task["candidates"]
    fused_all: list[tuple[float, int, str, dict[str, Any]]] = []
    for mid, info in cands.items():
        in_d = bool(info.get("in_orig_d"))
        in_eq = bool(info.get("in_eqrrf_d"))
        if not (in_d or in_eq):
            continue
        rrf = 0.0
        best_rk = 999
        if in_d:
            dr = max(1, int(info.get("raw_deep_rank") or 999))
            rrf += 1.0 / (POOL_RRF_K + dr)
            if dr < best_rk:
                best_rk = dr
        if in_eq:
            er = max(1, int(info.get("eqrrf_pool_rank") or 999))
            rrf += 1.0 / (POOL_RRF_K + er)
            if er < best_rk:
                best_rk = er
        fused_all.append((rrf, best_rk, mid, info))

    fused_all.sort(key=lambda x: (-x[0], x[1], x[2]))
    capped = fused_all[:cap]
    return [(mid, info, rrf) for rrf, _, mid, info in capped if not info.get("in_p0")]


def featurize_w6_eqrrf(info: dict[str, Any]) -> list[float]:
    """Pool-origin-invariant 9-feature multi-channel EqRRF vector."""
    eq_sc = float(info.get("eqrrf_score") or 0.0)
    full_rk = int(info.get("eqrrf_full_rank") or 999)
    n_ch = float(int(info.get("eqrrf_channels_hit") or 0))
    call_rk = int(info.get("ch_call_rank") or 999)
    path_rk = int(info.get("ch_path_rank") or 999)
    kw_rk = int(info.get("ch_kwarg_rank") or 999)
    guard_rk = int(info.get("ch_guard_rank") or 999)
    bm25_rk = int(info.get("ch_bm25_rank") or 999)
    return [
        eq_sc,
        (1.0 / max(1, full_rk)) if full_rk < 999 else 0.0,
        n_ch,
        float(call_rk < 999),
        (1.0 / max(1, call_rk)) if call_rk < 999 else 0.0,
        (1.0 / max(1, path_rk)) if path_rk < 999 else 0.0,
        (1.0 / max(1, kw_rk)) if kw_rk < 999 else 0.0,
        (1.0 / max(1, guard_rk)) if guard_rk < 999 else 0.0,
        (1.0 / max(1, bm25_rk)) if bm25_rk < 999 else 0.0,
    ]


def b0_split_for_width(task: dict[str, Any], n_budget: int) -> tuple[list[str], list[str]]:
    """Reproduce exact reference `B0@N` `(addition_ids, review_ids)` split for width `n_budget`."""
    cands = task["candidates"]
    unselected = [(mid, info) for mid, info in cands.items() if info.get("in_orig_d") and not info.get("in_p0")]
    selected_in_d = [(mid, info) for mid, info in cands.items() if info.get("in_orig_d") and info.get("in_p0")]
    unselected.sort(key=lambda kv: (-float(kv[1]["b0_add_score"]), int(kv[1]["raw_deep_rank"]), kv[0]))
    qual_rev = [kv for kv in selected_in_d if kv[1].get("qualified_review_hook")]
    qual_rev.sort(key=lambda kv: (-float(kv[1]["b0_rev_score"]), int(kv[1]["raw_deep_rank"]), kv[0]))

    max_rev = 0 if not selected_in_d else (n_budget // 4)
    chosen_rev = [mid for mid, _ in qual_rev[:max_rev]]
    rem = max(0, n_budget - len(chosen_rev))
    chosen_add = [mid for mid, _ in unselected[:rem]]
    if len(chosen_add) + len(chosen_rev) < n_budget:
        used = set(chosen_rev)
        rest = [kv for kv in selected_in_d if kv[0] not in used]
        rest.sort(key=lambda kv: (-float(kv[1]["b0_rev_score"]), int(kv[1]["raw_deep_rank"]), kv[0]))
        need = n_budget - len(chosen_add) - len(chosen_rev)
        chosen_rev.extend(mid for mid, _ in rest[:need])
    return chosen_add, chosen_rev


def is_pure_tp_conjunction(info: dict[str, Any]) -> bool:
    """Conjunctive `TP` exemption shield: exact production binding AND explicit modified task kwarg."""
    return str(info.get("a_target_call_match") or "none") == "exact_prod_binding" and bool(
        info.get("b_has_explicit_task_kwarg")
    )


def rank_tiered_review_candidates(task: dict[str, Any]) -> list[str]:
    """Two-tier review ranking (`Tier-1` hooked `D & P0` > `Tier-2` isolated `P0 \\ D`, both with `TP` shield)."""
    cands = task["candidates"]
    tier1 = [
        (mid, info)
        for mid, info in cands.items()
        if info.get("in_orig_d")
        and info.get("in_p0")
        and info.get("qualified_review_hook")
        and (not is_pure_tp_conjunction(info))
    ]
    tier1.sort(key=lambda kv: (-float(kv[1]["b0_rev_score"]), int(kv[1]["raw_deep_rank"]), kv[0]))

    tier2 = [
        (mid, info)
        for mid, info in cands.items()
        if (not info.get("in_orig_d"))
        and info.get("in_p0")
        and (not is_pure_tp_conjunction(info))
        and (
            bool(info.get("qualified_review_hook"))
            or ((not info.get("in_eqrrf_d")) and int(info.get("ch_call_rank") or 999) == 999)
        )
    ]
    tier2.sort(key=lambda kv: (-float(kv[1]["b0_rev_score"]), kv[0]))
    return [mid for mid, _ in (tier1 + tier2)]


def _rank_band(rk_i: int) -> int:
    if rk_i < 4:
        return 0
    if rk_i < 7:
        return 1
    return 2


def fit_w6_policy(
    train_fold: Sequence[dict[str, Any]],
    widths: Sequence[int] = WIDTHS_N,
) -> dict[str, Any]:
    """Fit `W6` width-regime ranker and rank-banded zero-train-FN-loss tail floors strictly on `train_fold`."""
    task_records: list[dict[str, Any]] = []
    folds_seen: set[str] = set()
    width_tuple = tuple(int(w) for w in widths)

    for idx, entry in enumerate(train_fold):
        rfold = str(entry["repo_fold"])
        folds_seen.add(rfold)
        task = entry["task"]
        tgt = entry["target"]
        fn_set = set(tgt["fn_candidate_ids"])
        pool = equal_cap_fused_addition_pool(task)
        if not pool:
            continue
        pr_w = float(task.get("pr_weight", 1.0)) / len(pool)
        feats = [featurize_w6_eqrrf(info) for _, info, _ in pool]
        ys = [1 if mid in fn_set else 0 for mid, _, _ in pool]
        b0_by_n: dict[int, tuple[int, int]] = {}
        rem_by_n: dict[int, int] = {}
        tiered_all = rank_tiered_review_candidates(task)
        for nv in width_tuple:
            b0_a, _ = b0_split_for_width(task, nv)
            b0_by_n[nv] = (len(b0_a), len(set(b0_a) & fn_set))
            rev_n = tiered_all[: (nv // 4)]
            rem_by_n[nv] = max(0, nv - len(rev_n))
        task_records.append(
            {
                "idx": idx,
                "repo_fold": rfold,
                "model_slot": str(task["model_slot"]),
                "is_positive": bool(tgt.get("is_positive")),
                "fn_set": fn_set,
                "b0_by_n": b0_by_n,
                "rem_by_n": rem_by_n,
                "pr_w": pr_w,
                "pool": pool,
                "feats": feats,
                "ys": ys,
            }
        )

    oof_peq: dict[int, list[float]] = {}
    if len(folds_seen) >= 2:
        for val_fold in sorted(folds_seen):
            X_tr: list[list[float]] = []
            y_tr: list[int] = []
            w_tr: list[float] = []
            for tr in task_records:
                if tr["repo_fold"] == val_fold:
                    continue
                X_tr.extend(tr["feats"])
                y_tr.extend(tr["ys"])
                w_tr.extend([tr["pr_w"]] * len(tr["ys"]))
            inner_m = _fit_fast_l2_logistic(X_tr, y_tr, w_tr, l2=15.0, n_iter=4)
            for tr in task_records:
                if tr["repo_fold"] == val_fold:
                    oof_peq[tr["idx"]] = [_predict_l2_logistic(inner_m, f) for f in tr["feats"]]
    else:
        X_tr = [f for tr in task_records for f in tr["feats"]]
        y_tr = [y for tr in task_records for y in tr["ys"]]
        w_tr = [tr["pr_w"] for tr in task_records for _ in tr["ys"]]
        inner_m = _fit_fast_l2_logistic(X_tr, y_tr, w_tr, l2=15.0, n_iter=4)
        for tr in task_records:
            oof_peq[tr["idx"]] = [_predict_l2_logistic(inner_m, f) for f in tr["feats"]]

    ab_by_n: dict[int, tuple[float, float]] = {}
    tau_bands_by_n: dict[int, tuple[float, float, float]] = {}
    pos_trs = [tr for tr in task_records if tr["is_positive"]]

    for nv in width_tuple:
        tight_head = nv <= 6
        best_ab = (0.0, 0.0) if tight_head else (0.15, 0.90)
        best_obj = -1e9
        beta_grid = (
            (0.0, 0.25, 0.40, 0.55, 0.75, 0.90, 1.00, 1.15)
            if tight_head
            else (0.50, 0.75, 0.90, 1.00, 1.15)
        )
        for alpha in (0.0, 0.08, 0.15, 0.25, 0.35):
            for beta in beta_grid:
                ds_dfn = glm_dfn = ds_dpr = glm_dpr = lost_sole = 0
                for tr in pos_trs:
                    a_slots, b0_h = tr["b0_by_n"][nv]
                    if a_slots <= 0:
                        continue
                    peqs = oof_peq[tr["idx"]]
                    scored: list[tuple[float, int, int, str]] = []
                    for (mid, info, _), peq in zip(tr["pool"], peqs):
                        sc = (
                            ((1.0 - alpha) * float(info["b0_add_score"]) + alpha * peq)
                            if info.get("in_orig_d")
                            else (beta * peq)
                        )
                        scored.append(
                            (-sc, int(info.get("raw_deep_rank") or 999), int(info.get("eqrrf_pool_rank") or 999), mid)
                        )
                    scored.sort()
                    chosen = {mid for _, _, _, mid in scored[:a_slots]}
                    hits = len(chosen & tr["fn_set"])
                    dh = hits - b0_h
                    dpr = int(hits > 0) - int(b0_h > 0)
                    if b0_h > 0 and hits == 0:
                        lost_sole += 1
                    if tr["model_slot"] == "M_DS":
                        ds_dfn += dh
                        ds_dpr += dpr
                    else:
                        glm_dfn += dh
                        glm_dpr += dpr
                if tight_head and (ds_dfn < 0 or glm_dfn < 0 or ds_dpr < 0 or glm_dpr < 0):
                    continue
                obj = (
                    2.0 * min(ds_dfn, glm_dfn)
                    + float(ds_dfn + glm_dfn)
                    + 0.75 * float(ds_dpr + glm_dpr)
                    - 0.75 * float(lost_sole)
                )
                if obj > best_obj:
                    best_obj = obj
                    best_ab = (alpha, beta)
        ab_by_n[nv] = best_ab

        alpha_n, beta_n = best_ab
        min_pos = [1.0, 1.0, 1.0]
        found_pos = [False, False, False]
        for tr in pos_trs:
            rem_slots = tr["rem_by_n"][nv]
            if rem_slots <= 0:
                continue
            peqs = oof_peq[tr["idx"]]
            scored_n: list[tuple[float, int, int, str]] = []
            for (mid, info, _), peq in zip(tr["pool"], peqs):
                sc = (
                    ((1.0 - alpha_n) * float(info["b0_add_score"]) + alpha_n * peq)
                    if info.get("in_orig_d")
                    else (beta_n * peq)
                )
                scored_n.append(
                    (-sc, int(info.get("raw_deep_rank") or 999), int(info.get("eqrrf_pool_rank") or 999), mid)
                )
            scored_n.sort()
            for rk_i, (neg_sc, _, _, mid) in enumerate(scored_n[:rem_slots]):
                if rk_i >= 1 and mid in tr["fn_set"]:
                    b_idx = _rank_band(rk_i)
                    sc_val = -neg_sc
                    if sc_val < min_pos[b_idx]:
                        min_pos[b_idx] = sc_val
                    found_pos[b_idx] = True

        t0 = min(0.85 * min_pos[0], 0.0080) if found_pos[0] else 0.0
        t1 = min(0.78 * min_pos[1], 0.0095) if found_pos[1] else t0
        t2 = min(0.80 * min_pos[2], 0.0135) if found_pos[2] else t1
        tau_bands_by_n[nv] = (t0, max(t0, t1), max(t0, t1, t2))

    X_all: list[list[float]] = []
    y_all: list[int] = []
    w_all: list[float] = []
    for tr in task_records:
        X_all.extend(tr["feats"])
        y_all.extend(tr["ys"])
        w_all.extend([tr["pr_w"]] * len(tr["ys"]))
    full_eq_model = _fit_fast_l2_logistic(X_all, y_all, w_all, l2=15.0, n_iter=5)

    return {
        "name": W6_POLICY_NAME,
        "eq_model": full_eq_model,
        "ab_by_n": ab_by_n,
        "tau_bands_by_n": tau_bands_by_n,
    }


def _rank_addition_pool_with_scores(
    state: dict[str, Any],
    task: dict[str, Any],
    n_budget: int,
) -> list[tuple[str, float]]:
    eq_model = state["eq_model"]
    alpha, beta = state["ab_by_n"][n_budget]
    pool = equal_cap_fused_addition_pool(task)
    scored: list[tuple[float, int, int, str]] = []
    for mid, info, _ in pool:
        peq = _predict_l2_logistic(eq_model, featurize_w6_eqrrf(info))
        sc = ((1.0 - alpha) * float(info["b0_add_score"]) + alpha * peq) if info.get("in_orig_d") else (beta * peq)
        scored.append((-sc, int(info.get("raw_deep_rank") or 999), int(info.get("eqrrf_pool_rank") or 999), mid))
    scored.sort()
    return [(mid, -neg_sc) for neg_sc, _, _, mid in scored]


def select_w6_topn_for_width(
    state: dict[str, Any],
    task: dict[str, Any],
    n_budget: int = 8,
) -> tuple[list[str], list[str]]:
    """Return `(addition_ids, review_ids)` under `W6@n_budget` (`|A| + |R| <= n_budget`, `A & R == empty`)."""
    cands = task["candidates"]
    b_max = n_budget // 4
    all_tiered_rev = rank_tiered_review_candidates(task)
    chosen_rev = list(all_tiered_rev[:b_max])

    rem = max(0, n_budget - len(chosen_rev))
    raw_scored_add = _rank_addition_pool_with_scores(state, task, n_budget)[:rem]

    if len(raw_scored_add) + len(chosen_rev) < n_budget:
        used = set(chosen_rev)
        rest = [
            (mid, info)
            for mid, info in cands.items()
            if info.get("in_p0") and mid not in used and (not is_pure_tp_conjunction(info))
        ]
        rest.sort(key=lambda kv: (-float(kv[1]["b0_rev_score"]), int(kv[1]["raw_deep_rank"]), kv[0]))
        need = n_budget - len(raw_scored_add) - len(chosen_rev)
        chosen_rev.extend(mid for mid, _ in rest[:need])

    taus = state.get("tau_bands_by_n", {}).get(n_budget, (0.0, 0.0, 0.0))
    min_keep = 0 if chosen_rev else 1
    chosen_add = [
        mid
        for idx, (mid, sc) in enumerate(raw_scored_add)
        if idx < min_keep or sc >= float(taus[_rank_band(idx)])
    ]

    free_slots = n_budget - len(chosen_add) - len(chosen_rev)
    if free_slots > 0 and len(all_tiered_rev) > b_max:
        used_r = set(chosen_rev)
        extra_qual = [m for m in all_tiered_rev[b_max:] if m not in used_r]
        chosen_rev.extend(extra_qual[:free_slots])

    return chosen_add, chosen_rev


def build_w6_ordered_candidates(
    state: dict[str, Any],
    task: dict[str, Any],
    n_budget: int = 8,
) -> list[str]:
    """Return ordered deduplicated `W6@n_budget` display list (`addition_ids + review_ids`) for renderer."""
    add_ids, rev_ids = select_w6_topn_for_width(state, task, n_budget=n_budget)
    seen: set[str] = set()
    ordered: list[str] = []
    for cid in add_ids + rev_ids:
        if cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered


# =============================================================================
# Unified Single-Pool Ranker (`D_unified` single-pass RRF + single L2 model;
# ZERO `D_old` vs `EqRRF` two-pool split, ZERO `raw_deep_rank=999` sentinel,
# ZERO `if in_orig_d` piecewise dual-formula patch!)
# =============================================================================

UNIFIED_W6_POLICY_NAME: str = "w6_unified_single_pool_l2_v1"


def featurize_unified_single_pool_row(row: dict[str, Any]) -> list[float]:
    """Pool-origin-free 30-feature vector over a single homogeneously inspected pool (`D_unified U P0`).

    Never reads `in_orig_d`, `in_eqrrf_d`, `b0_add_score`, or `b0_rev_score`.
    """
    d_rk = max(1, int(row.get("raw_deep_rank") or 1))
    p_rk = row.get("pool_rank")
    u_rrf = float(row.get("unified_rrf_score") if row.get("unified_rrf_score") is not None else (row.get("eqrrf_score") or 0.0))
    return [
        1.0 / d_rk,
        math.log1p(d_rk),
        float(row.get("raw_score") or 0.0),
        1.0 if p_rk is not None else 0.0,
        (1.0 / max(1, int(p_rk))) if p_rk is not None else 0.0,
        float(bool(row.get("ep_symbol_call"))),
        float(bool(row.get("ep_explicit_file"))),
        float(bool(row.get("ep_module_stem"))),
        float(bool(row.get("ep_symbol_name"))),
        float(bool(row.get("ep_boundary_literal"))),
        float(bool(row.get("ep_kwarg"))),
        float(bool(row.get("ep_literal"))),
        float(bool(row.get("ep_env_guard"))),
        float(bool(row.get("ep_exception"))),
        float(bool(row.get("ep_bm25_lexical"))),
        float(row.get("path_clue_jaccard") or 0.0),
        float(row.get("qualname_clue_jaccard") or 0.0),
        math.log1p(max(0, int(row.get("fact_count_01") or 0))),
        math.log1p(max(0, int(row.get("fact_count_02") or 0))),
        math.log1p(max(0, int(row.get("fact_count_03") or 0))),
        math.log1p(max(0, int(row.get("fact_count_04") or 0))),
        float(int(row.get("cat_count") or 0)),
        math.log1p(max(0, int(row.get("resolved_fact_count") or 0))),
        math.log1p(max(0, int(row.get("ambiguous_fact_count") or 0))),
        float(bool(row.get("has_flowing_boundary"))),
        float(bool(row.get("has_mock_interception"))),
        float(bool(row.get("p0_same_file"))),
        float(row.get("p0_callee_overlap_ratio") or 0.0),
        u_rrf,
        float(int(row.get("eqrrf_channels_hit") or 0)),
    ]


def rank_unified_review_candidates(
    cands: dict[str, dict[str, Any]],
    rev_scores: dict[str, float],
) -> tuple[list[str], list[str]]:
    """Origin-free two-tier `P0` review ordering (`Tier-1` hooked in `D_unified` > `Tier-2` isolated/hooked `P0`)."""
    tier1: list[tuple[float, int, str]] = []
    tier2: list[tuple[float, int, str]] = []
    rest: list[tuple[float, int, str]] = []

    for mid, info in cands.items():
        if not info.get("in_p0") or is_pure_tp_conjunction(info):
            continue
        key = (-float(rev_scores.get(mid, 0.0)), int(info.get("raw_deep_rank") or 999), mid)
        in_u = bool(info.get("in_unified_d"))
        hooked = bool(info.get("qualified_review_hook"))
        if in_u and hooked:
            tier1.append(key)
        elif hooked or ((not in_u) and int(info.get("ch_call_rank") or 999) == 999):
            tier2.append(key)
        else:
            rest.append(key)

    tier1.sort()
    tier2.sort()
    rest.sort()
    return [m for _, _, m in (tier1 + tier2)], [m for _, _, m in rest]


def fit_unified_single_pool_policy(
    train_fold: Sequence[dict[str, Any]],
    *,
    widths: Sequence[int] = WIDTHS_N,
    l2: float = 50.0,
) -> dict[str, Any]:
    """Fit ONE unified addition L2 model + ONE unified review L2 model directly on `D_unified` (`0` two-pool merge).

    Each `entry` in `train_fold` contains:
    - `repo_fold`: outer/inner repository fold tag;
    - `task`: `{"pr_weight": float, "candidates": {mid: unified_row_dict}}`;
    - `target`: `{"is_positive": bool, "fn_candidate_ids": [...], "fp_candidate_ids": [...] (optional)}`.
    """
    from .v51_ranker import L2LogisticModel

    width_tuple = tuple(int(w) for w in widths)
    X_add: list[list[float]] = []
    y_add: list[int] = []
    w_add: list[float] = []

    X_rev: list[list[float]] = []
    y_rev: list[int] = []
    w_rev: list[float] = []

    by_fold_add: list[tuple[str, list[list[float]], list[int], list[float]]] = []
    pos_records: list[tuple[str, list[tuple[str, dict[str, Any]]], list[list[float]], int, set[str]]] = []

    for entry in train_fold:
        rfold = str(entry["repo_fold"])
        task = entry["task"]
        tgt = entry["target"]
        cands: dict[str, dict[str, Any]] = task["candidates"]
        fn_set = set(tgt.get("fn_candidate_ids") or [])
        fp_set = set(tgt.get("fp_candidate_ids") or [])
        gold_set = set(tgt.get("gold_candidate_ids") or [])
        pr_w = float(task.get("pr_weight", 1.0))

        add_pool = [(mid, info) for mid, info in cands.items() if info.get("in_unified_d") and not info.get("in_p0")]
        rev_pool = [(mid, info) for mid, info in cands.items() if info.get("in_p0") and info.get("in_unified_d")]

        if add_pool:
            wa = pr_w / len(add_pool)
            fa = [featurize_unified_single_pool_row(info) for _, info in add_pool]
            ya = [1 if mid in fn_set else 0 for mid, _ in add_pool]
            X_add.extend(fa)
            y_add.extend(ya)
            w_add.extend([wa] * len(add_pool))
            by_fold_add.append((rfold, fa, ya, [wa] * len(add_pool)))

        if rev_pool:
            wr = pr_w / len(rev_pool)
            fr = [featurize_unified_single_pool_row(info) for _, info in rev_pool]
            if fp_set or gold_set:
                yr = [1 if (mid in fp_set or (gold_set and mid not in gold_set)) else 0 for mid, _ in rev_pool]
            else:
                yr = [0 for _ in rev_pool]
            X_rev.extend(fr)
            y_rev.extend(yr)
            w_rev.extend([wr] * len(rev_pool))

        if tgt.get("is_positive") and add_pool:
            qual_rev_cnt = sum(
                1
                for _, info in cands.items()
                if info.get("in_p0")
                and (not is_pure_tp_conjunction(info))
                and (
                    bool(info.get("qualified_review_hook"))
                    or ((not info.get("in_unified_d")) and int(info.get("ch_call_rank") or 999) == 999)
                )
            )
            pos_records.append(
                (rfold, add_pool, [featurize_unified_single_pool_row(info) for _, info in add_pool], qual_rev_cnt, fn_set)
            )

    add_model = L2LogisticModel(l2=float(l2)).fit(X_add, y_add, w_add)
    rev_model = L2LogisticModel(l2=float(l2)).fit(X_rev, y_rev, w_rev)

    folds_seen = sorted({rf for rf, _, _, _ in by_fold_add})
    inner_models: dict[str, L2LogisticModel] = {}
    if len(folds_seen) >= 2:
        for val_f in folds_seen:
            Xi: list[list[float]] = []
            yi: list[int] = []
            wi: list[float] = []
            for rf, fa, ya, wa_l in by_fold_add:
                if rf != val_f:
                    Xi.extend(fa)
                    yi.extend(ya)
                    wi.extend(wa_l)
            inner_models[val_f] = L2LogisticModel(l2=float(l2), max_iter=25).fit(Xi, yi, wi)

    tau_bands_by_n: dict[int, tuple[float, float, float]] = {}
    for nv in width_tuple:
        min_pos = [1.0, 1.0, 1.0]
        found_pos = [False, False, False]
        for rf, add_pool, fa, q_cnt, fn_set in pos_records:
            rem = max(0, nv - min(nv // 4, q_cnt))
            if rem <= 0:
                continue
            im = inner_models.get(rf, add_model)
            prs = im.predict_proba(fa)
            scored_n = sorted(
                [
                    (-p, int(info.get("raw_deep_rank") or 999), int(info.get("unified_pool_rank") or 999), mid)
                    for (mid, info), p in zip(add_pool, prs)
                ]
            )
            for rk_i, (neg_sc, _, _, mid) in enumerate(scored_n[:rem]):
                if rk_i >= 1 and mid in fn_set:
                    bi = _rank_band(rk_i)
                    sv = -neg_sc
                    if sv < min_pos[bi]:
                        min_pos[bi] = sv
                    found_pos[bi] = True
        t0 = min(0.85 * min_pos[0], 0.0080) if found_pos[0] else 0.0
        t1 = min(0.78 * min_pos[1], 0.0095) if found_pos[1] else t0
        t2 = min(0.80 * min_pos[2], 0.0135) if found_pos[2] else t1
        tau_bands_by_n[nv] = (t0, max(t0, t1), max(t0, t1, t2))

    return {
        "name": UNIFIED_W6_POLICY_NAME,
        "l2": float(l2),
        "add_model": add_model,
        "rev_model": rev_model,
        "tau_bands_by_n": tau_bands_by_n,
    }


def select_unified_topn_for_width(
    state: dict[str, Any],
    task: dict[str, Any],
    n_budget: int = 8,
) -> tuple[list[str], list[str]]:
    """Select `(addition_ids, review_ids)` from the single unified pool `D_unified` (`0` piecewise dual-pool blend)."""
    cands: dict[str, dict[str, Any]] = task["candidates"]
    add_model = state["add_model"]
    rev_model = state["rev_model"]

    add_pool = [(mid, info) for mid, info in cands.items() if info.get("in_unified_d") and not info.get("in_p0")]
    add_probs = (
        add_model.predict_proba([featurize_unified_single_pool_row(info) for _, info in add_pool])
        if add_pool
        else []
    )
    add_scored = sorted(
        [
            (-p, int(info.get("raw_deep_rank") or 999), int(info.get("unified_pool_rank") or 999), mid)
            for (mid, info), p in zip(add_pool, add_probs)
        ]
    )

    p0_items = [(mid, info) for mid, info in cands.items() if info.get("in_p0")]
    rev_probs = (
        rev_model.predict_proba([featurize_unified_single_pool_row(info) for _, info in p0_items])
        if p0_items
        else []
    )
    rev_score_map = {mid: float(p) for (mid, _), p in zip(p0_items, rev_probs)}
    all_tiered_rev, rest_rev = rank_unified_review_candidates(cands, rev_score_map)

    b_max = n_budget // 4
    chosen_rev = list(all_tiered_rev[:b_max])
    rem = max(0, n_budget - len(chosen_rev))
    raw_scored_add = [(mid, -neg_sc) for neg_sc, _, _, mid in add_scored[:rem]]

    if len(raw_scored_add) + len(chosen_rev) < n_budget:
        used_r = set(chosen_rev)
        need = n_budget - len(raw_scored_add) - len(chosen_rev)
        chosen_rev.extend([m for m in rest_rev if m not in used_r][:need])

    taus = state.get("tau_bands_by_n", {}).get(n_budget, (0.0, 0.0, 0.0))
    min_keep = 0 if chosen_rev else 1
    chosen_add = [
        mid
        for idx, (mid, sc) in enumerate(raw_scored_add)
        if idx < min_keep or sc >= float(taus[_rank_band(idx)])
    ]

    free_slots = n_budget - len(chosen_add) - len(chosen_rev)
    if free_slots > 0 and len(all_tiered_rev) > b_max:
        used_r = set(chosen_rev)
        extra_qual = [m for m in all_tiered_rev[b_max:] if m not in used_r]
        chosen_rev.extend(extra_qual[:free_slots])

    return chosen_add, chosen_rev


def build_unified_ordered_candidates(
    state: dict[str, Any],
    task: dict[str, Any],
    n_budget: int = 8,
) -> list[str]:
    """Return ordered deduplicated unified display list (`addition_ids + review_ids`, `<= n_budget`)."""
    add_ids, rev_ids = select_unified_topn_for_width(state, task, n_budget=n_budget)
    seen: set[str] = set()
    ordered: list[str] = []
    for cid in add_ids + rev_ids:
        if cid not in seen:
            seen.add(cid)
            ordered.append(cid)
    return ordered
