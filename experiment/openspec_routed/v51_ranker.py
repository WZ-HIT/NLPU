"""Pure-Python L2-regularized dual-pool candidate ranker for v5.1.5 Gate 2 (P8).

Design invariants:
- Strictly zero-leakage: reads ONLY public numeric/boolean/enum features from
  `public-features.jsonl` (zero repo names, zero PR numbers, zero model IDs,
  zero raw paths/test IDs, zero gold/Q-tag fields).
- Deterministic convex optimization: L2-regularized logistic regression via damped
  Newton-Raphson (IRLS) with exact Hessian + backtracking line search; zero external
  dependencies (`numpy`/`sklearn` not required).
- Dual-pool architecture:
  1. `add_model` on unselected pool (`D - P0`): FN (1) vs unselected non-target (0).
  2. `review_model` on selected pool (`D & P0`): FP (1) vs TP (0).
- Equal per-PR sample weighting (split across models if both models present, normalized
  by pool size per PR so large-D PRs never dominate).
- Deterministic mixing: reserves at most `floor(k / 4)` slots for qualified `P0` review
  candidates with traceable review hooks, filling remaining slots with unselected `add`
  candidates (with `add_only` ablation supported).
"""
from __future__ import annotations

import math
from typing import Any

FEATURE_PACK_NAMES: tuple[str, ...] = ("R0", "R1", "B0", "B1", "B2", "B3")

_R1_KEYS: tuple[str, ...] = (
    "inv_deep_rank",
    "log_deep_rank",
    "raw_score",
    "has_pool_rank",
    "inv_pool_rank",
    "ep_symbol_call",
    "ep_explicit_file",
    "ep_module_stem",
    "ep_symbol_name",
    "ep_boundary_literal",
    "ep_kwarg",
    "ep_literal",
    "ep_env_guard",
    "ep_exception",
    "ep_bm25_lexical",
    "path_clue_jaccard",
    "qualname_clue_jaccard",
)

_B0_EXTRA_KEYS: tuple[str, ...] = (
    "fact_count_01",
    "fact_count_02",
    "fact_count_03",
    "fact_count_04",
    "cat_count",
    "resolved_fact_count",
    "ambiguous_fact_count",
    "has_flowing_boundary",
    "has_mock_interception",
    "p0_same_file",
    "p0_callee_overlap_ratio",
)

_PACK_A_KEYS: tuple[str, ...] = (
    "a_exact_prod_binding",
    "a_callee_leaf_match",
    "a_helper_forwarded",
    "a_lexical_only",
    "a_parametrize_table",
    "a_explicit_case_list",
    "a_input_loop",
    "a_repeated_assertions",
    "a_case_rows_log",
    "a_case_rows_missing",
    "a_case_rows_truncated",
    "a_same_axis_sibling_log",
    "a_local_assertion",
    "a_shared_check_only",
    "a_method_owns_input",
    "a_has_membership_assert",
    "a_has_exact_count_assert",
    "a_has_equality_assert",
    "a_has_type_assert",
    "a_p0_uncovered_callee",
    "a_p0_uncovered_assert_dim",
)

_PACK_B_KEYS: tuple[str, ...] = (
    "b_has_omitted_default",
    "b_has_omitted_task_kwarg",
    "b_has_explicit_task_kwarg",
    "b_multi_callsite_mix",
    "b_receiver_resolved",
    "b_receiver_missing",
    "b_warning_capture_any",
    "b_guard_applies_any",
    "b_fixture_scope_resolved",
    "b_pass_body_with_guard",
)

FEATURE_KEYS_BY_PACK: dict[str, tuple[str, ...]] = {
    "R1": _R1_KEYS,
    "B0": _R1_KEYS + _B0_EXTRA_KEYS,
    "B1": _R1_KEYS + _B0_EXTRA_KEYS + _PACK_A_KEYS,
    "B2": _R1_KEYS + _B0_EXTRA_KEYS + _PACK_B_KEYS,
    "B3": _R1_KEYS + _B0_EXTRA_KEYS + _PACK_A_KEYS + _PACK_B_KEYS,
}


def featurize_public_row(row: dict[str, Any], pack: str) -> list[float]:
    """Deterministically map one `public-features.jsonl` row to a float feature vector for `pack`."""
    keys = FEATURE_KEYS_BY_PACK[pack]
    d_rank = max(1, int(row.get("raw_deep_rank") or 1))
    p_rank = row.get("pool_rank")
    c_rows = row.get("a_case_rows_known")
    tcm = str(row.get("a_target_call_match") or "none")
    cto = str(row.get("a_case_table_owner") or "unknown")
    rres = str(row.get("b_receiver_resolution") or "none")

    derived: dict[str, float] = {
        # R1
        "inv_deep_rank": 1.0 / d_rank,
        "log_deep_rank": math.log1p(d_rank),
        "raw_score": float(row.get("raw_score") or 0.0),
        "has_pool_rank": 1.0 if p_rank is not None else 0.0,
        "inv_pool_rank": (1.0 / max(1, int(p_rank))) if p_rank is not None else 0.0,
        "ep_symbol_call": float(bool(row.get("ep_symbol_call"))),
        "ep_explicit_file": float(bool(row.get("ep_explicit_file"))),
        "ep_module_stem": float(bool(row.get("ep_module_stem"))),
        "ep_symbol_name": float(bool(row.get("ep_symbol_name"))),
        "ep_boundary_literal": float(bool(row.get("ep_boundary_literal"))),
        "ep_kwarg": float(bool(row.get("ep_kwarg"))),
        "ep_literal": float(bool(row.get("ep_literal"))),
        "ep_env_guard": float(bool(row.get("ep_env_guard"))),
        "ep_exception": float(bool(row.get("ep_exception"))),
        "ep_bm25_lexical": float(bool(row.get("ep_bm25_lexical"))),
        "path_clue_jaccard": float(row.get("path_clue_jaccard") or 0.0),
        "qualname_clue_jaccard": float(row.get("qualname_clue_jaccard") or 0.0),
        # B0 extra
        "fact_count_01": math.log1p(max(0, int(row.get("fact_count_01") or 0))),
        "fact_count_02": math.log1p(max(0, int(row.get("fact_count_02") or 0))),
        "fact_count_03": math.log1p(max(0, int(row.get("fact_count_03") or 0))),
        "fact_count_04": math.log1p(max(0, int(row.get("fact_count_04") or 0))),
        "cat_count": float(int(row.get("cat_count") or 0)),
        "resolved_fact_count": math.log1p(max(0, int(row.get("resolved_fact_count") or 0))),
        "ambiguous_fact_count": math.log1p(max(0, int(row.get("ambiguous_fact_count") or 0))),
        "has_flowing_boundary": float(bool(row.get("has_flowing_boundary"))),
        "has_mock_interception": float(bool(row.get("has_mock_interception"))),
        "p0_same_file": float(bool(row.get("p0_same_file"))),
        "p0_callee_overlap_ratio": float(row.get("p0_callee_overlap_ratio") or 0.0),
        # Pack A
        "a_exact_prod_binding": float(tcm == "exact_prod_binding"),
        "a_callee_leaf_match": float(tcm == "callee_leaf_match"),
        "a_helper_forwarded": float(tcm == "helper_forwarded"),
        "a_lexical_only": float(tcm == "lexical_only"),
        "a_parametrize_table": float(cto == "parametrize_table"),
        "a_explicit_case_list": float(cto == "explicit_case_list"),
        "a_input_loop": float(cto == "input_loop"),
        "a_repeated_assertions": float(cto == "repeated_assertions"),
        "a_case_rows_log": math.log1p(max(0, int(c_rows))) if c_rows is not None else 0.0,
        "a_case_rows_missing": float(c_rows is None),
        "a_case_rows_truncated": float(bool(row.get("a_case_rows_truncated"))),
        "a_same_axis_sibling_log": math.log1p(max(0, int(row.get("a_same_axis_sibling_count") or 0))),
        "a_local_assertion": float(bool(row.get("a_local_assertion"))),
        "a_shared_check_only": float(bool(row.get("a_shared_check_only"))),
        "a_method_owns_input": float(bool(row.get("a_method_owns_input"))),
        "a_has_membership_assert": float(bool(row.get("a_has_membership_assert"))),
        "a_has_exact_count_assert": float(bool(row.get("a_has_exact_count_assert"))),
        "a_has_equality_assert": float(bool(row.get("a_has_equality_assert"))),
        "a_has_type_assert": float(bool(row.get("a_has_type_assert"))),
        "a_p0_uncovered_callee": float(bool(row.get("a_p0_uncovered_callee"))),
        "a_p0_uncovered_assert_dim": float(bool(row.get("a_p0_uncovered_assert_dim"))),
        # Pack B
        "b_has_omitted_default": float(bool(row.get("b_has_omitted_default"))),
        "b_has_omitted_task_kwarg": float(bool(row.get("b_has_omitted_task_kwarg"))),
        "b_has_explicit_task_kwarg": float(bool(row.get("b_has_explicit_task_kwarg"))),
        "b_multi_callsite_mix": float(bool(row.get("b_multi_callsite_mix"))),
        "b_receiver_resolved": float(rres == "resolved"),
        "b_receiver_missing": float(rres == "none"),
        "b_warning_capture_any": float(str(row.get("b_warning_capture_mode") or "none") != "none"),
        "b_guard_applies_any": float(str(row.get("b_guard_applies") or "none") != "none"),
        "b_fixture_scope_resolved": float(str(row.get("b_fixture_scope_match") or "none") == "resolved_local_or_conftest"),
        "b_pass_body_with_guard": float(bool(row.get("b_pass_body_with_guard"))),
    }
    return [derived[k] for k in keys]


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-min(z, 60.0))
        return 1.0 / (1.0 + ez)
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


def _solve_linear_system(A: list[list[float]], b: list[float]) -> list[float]:
    """Solve `A x = b` via Gaussian elimination with partial pivoting (for small d <= 64)."""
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
            factor = M[r][col] / diag
            if factor == 0.0:
                continue
            for c in range(col, n + 1):
                M[r][c] -= factor * M[col][c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = M[r][n]
        for c in range(r + 1, n):
            s -= M[r][c] * x[c]
        x[r] = s / (M[r][r] if abs(M[r][r]) > 1e-12 else 1e-12)
    return x


class L2LogisticModel:
    """Deterministic pure-Python L2-regularized Logistic Regression (standardizer + IRLS/Newton)."""

    def __init__(self, l2: float = 1.0, max_iter: int = 25, tol: float = 1e-7) -> None:
        self.l2 = float(l2)
        self.max_iter = int(max_iter)
        self.tol = float(tol)
        self.means: list[float] = []
        self.stds: list[float] = []
        self.weights: list[float] = []  # length d + 1 (last entry is intercept)
        self.degenerate_prob: float | None = None

    def fit(self, X: list[list[float]], y: list[int], sample_weight: list[float] | None = None) -> "L2LogisticModel":
        n = len(X)
        if n == 0:
            self.degenerate_prob = 0.0
            return self
        d = len(X[0])
        sw = [1.0] * n if sample_weight is None else [float(w) for w in sample_weight]
        w_sum = sum(sw)
        if w_sum <= 0.0:
            self.degenerate_prob = 0.0
            return self
        sw = [w / w_sum for w in sw]

        pos_w = sum(w for w, yi in zip(sw, y) if yi == 1)
        if pos_w <= 1e-12 or pos_w >= 1.0 - 1e-12:
            self.degenerate_prob = pos_w
            self.means = [0.0] * d
            self.stds = [1.0] * d
            self.weights = [0.0] * (d + 1)
            return self

        # Fit weighted standardization strictly on training fold
        means = [0.0] * d
        for row, w in zip(X, sw):
            for j in range(d):
                means[j] += w * row[j]
        stds = [0.0] * d
        for row, w in zip(X, sw):
            for j in range(d):
                diff = row[j] - means[j]
                stds[j] += w * diff * diff
        stds = [math.sqrt(v) if v > 1e-12 else 1.0 for v in stds]
        self.means = means
        self.stds = stds

        # Standardized design matrix with bias column = 1.0
        Z = [[(row[j] - means[j]) / stds[j] for j in range(d)] + [1.0] for row in X]
        p = d + 1
        theta = [0.0] * p
        theta[d] = math.log(pos_w / (1.0 - pos_w))

        lam = self.l2 / max(1.0, float(n))

        def _loss_and_grad(th: list[float]) -> tuple[float, list[float]]:
            val = 0.0
            grad = [0.0] * p
            for zi, yi, wi in zip(Z, y, sw):
                s = 0.0
                for j in range(p):
                    s += th[j] * zi[j]
                if s > 0.0:
                    ez = math.exp(-min(s, 60.0))
                    val += wi * (s + math.log1p(ez) - yi * s)
                    pr = 1.0 / (1.0 + ez)
                else:
                    ez = math.exp(max(s, -60.0))
                    val += wi * (math.log1p(ez) - yi * s)
                    pr = ez / (1.0 + ez)
                diff = wi * (pr - yi)
                for j in range(p):
                    grad[j] += diff * zi[j]
            reg = 0.0
            for j in range(d):
                tj = th[j]
                reg += tj * tj
                grad[j] += lam * tj
            return val + 0.5 * lam * reg, grad

        # Deterministic two-loop L-BFGS (m=7) with Armijo backtracking line search
        m_hist = 7
        s_list: list[list[float]] = []
        y_list: list[list[float]] = []
        rho_list: list[float] = []

        cur_loss, grad = _loss_and_grad(theta)
        for _ in range(max(self.max_iter, 40)):
            gnorm = math.sqrt(sum(g * g for g in grad))
            if gnorm < self.tol:
                break

            q = grad[:]
            alphas: list[float] = []
            for s_k, y_k, rho_k in zip(reversed(s_list), reversed(y_list), reversed(rho_list)):
                a = rho_k * sum(s_k[j] * q[j] for j in range(p))
                alphas.append(a)
                for j in range(p):
                    q[j] -= a * y_k[j]
            if y_list:
                s_last, y_last = s_list[-1], y_list[-1]
                yy = sum(y_last[j] * y_last[j] for j in range(p))
                gamma = (sum(s_last[j] * y_last[j] for j in range(p)) / yy) if yy > 1e-18 else 1.0
                r_vec = [gamma * q[j] for j in range(p)]
            else:
                r_vec = q[:]
            for (s_k, y_k, rho_k), a in zip(zip(s_list, y_list, rho_list), reversed(alphas)):
                b = rho_k * sum(y_k[j] * r_vec[j] for j in range(p))
                diff_ab = a - b
                for j in range(p):
                    r_vec[j] += s_k[j] * diff_ab

            direction = [-v for v in r_vec]
            dg = sum(direction[j] * grad[j] for j in range(p))
            if dg >= 0.0:
                direction = [-g for g in grad]
                dg = -gnorm * gnorm

            step_len = 1.0
            accepted = False
            new_theta = theta
            new_loss = cur_loss
            new_grad = grad
            for _ls in range(15):
                cand = [theta[j] + step_len * direction[j] for j in range(p)]
                c_loss, c_grad = _loss_and_grad(cand)
                if c_loss <= cur_loss + 1e-4 * step_len * dg:
                    new_theta, new_loss, new_grad = cand, c_loss, c_grad
                    accepted = True
                    break
                step_len *= 0.5
            if not accepted:
                break

            s_k = [new_theta[j] - theta[j] for j in range(p)]
            y_k = [new_grad[j] - grad[j] for j in range(p)]
            sy = sum(s_k[j] * y_k[j] for j in range(p))
            if sy > 1e-14:
                if len(s_list) >= m_hist:
                    s_list.pop(0)
                    y_list.pop(0)
                    rho_list.pop(0)
                s_list.append(s_k)
                y_list.append(y_k)
                rho_list.append(1.0 / sy)

            theta, cur_loss, grad = new_theta, new_loss, new_grad
            if max(abs(v) for v in s_k) < self.tol:
                break

        self.weights = theta
        self.degenerate_prob = None
        return self

    def predict_proba(self, X: list[list[float]]) -> list[float]:
        if self.degenerate_prob is not None:
            return [self.degenerate_prob] * len(X)
        d = len(self.means)
        th = self.weights
        out: list[float] = []
        for row in X:
            s = th[d]
            for j in range(d):
                s += th[j] * ((row[j] - self.means[j]) / self.stds[j])
            out.append(_sigmoid(s))
        return out


def has_qualified_review_hook(row: dict[str, Any]) -> bool:
    """Return True if a selected `P0` candidate has a traceable review/counterevidence hook."""
    return bool(
        row.get("has_mock_interception")
        or str(row.get("b_guard_applies") or "none") != "none"
        or bool(row.get("a_shared_check_only"))
        or str(row.get("b_warning_capture_mode") or "none") != "none"
        or bool(row.get("b_has_omitted_default"))
    )


def mix_ranked_candidates(
    *,
    task_rows: list[dict[str, Any]],
    add_scores: dict[str, float],
    review_scores: dict[str, float],
    k: int,
    add_only: bool = False,
) -> list[dict[str, Any]]:
    """Deterministically mix top unselected (`add`) and qualified selected (`review`) candidates up to `k`.

    - Reserves at most `floor(k / 4)` slots for qualified `P0` review candidates (0 if `P0` empty or `add_only`).
    - Unused review slots revert to `add` candidates.
    - Final order: `add` candidates first, then `review` candidates (tie-break: `raw_deep_rank`, `test_id`).
    """
    unselected = [r for r in task_rows if not r.get("in_p0")]
    selected = [r for r in task_rows if r.get("in_p0")]

    unselected.sort(key=lambda r: (-add_scores.get(r["test_id"], 0.0), int(r["raw_deep_rank"]), r["test_id"]))
    qualified_review = [r for r in selected if has_qualified_review_hook(r)]
    qualified_review.sort(key=lambda r: (-review_scores.get(r["test_id"], 0.0), int(r["raw_deep_rank"]), r["test_id"]))

    max_review_slots = 0 if (add_only or not selected) else (k // 4)
    chosen_review = qualified_review[:max_review_slots]
    rem_slots = max(0, k - len(chosen_review))
    chosen_add = unselected[:rem_slots]

    # If still under k (rare, small D), allow remaining selected candidates only if unselected exhausted
    out = [*chosen_add, *chosen_review]
    if len(out) < k:
        used = {r["test_id"] for r in out}
        rest = [r for r in selected if r["test_id"] not in used]
        rest.sort(key=lambda r: (-review_scores.get(r["test_id"], 0.0), int(r["raw_deep_rank"]), r["test_id"]))
        out.extend(rest[: k - len(out)])
    return out


class DualPoolRanker:
    """Two L2 logistic models (`add` on `D - P0`, `review` on `D & P0`) trained strictly on training-fold repos."""

    def __init__(self, pack: str, l2: float = 10.0) -> None:
        if pack not in FEATURE_KEYS_BY_PACK:
            raise ValueError(f"Unsupported pack: {pack!r}")
        self.pack = pack
        self.l2 = float(l2)
        self.add_model = L2LogisticModel(l2=self.l2)
        self.review_model = L2LogisticModel(l2=self.l2)

    def fit(
        self,
        *,
        task_bundles: list[dict[str, Any]],
    ) -> "DualPoolRanker":
        """Fit both models on a list of training task bundles `{task_id, model, rows, gold_set, p0_set, pr_weight}`."""
        X_add: list[list[float]] = []
        y_add: list[int] = []
        w_add: list[float] = []

        X_rev: list[list[float]] = []
        y_rev: list[int] = []
        w_rev: list[float] = []

        for tb in task_bundles:
            rows = tb["rows"]
            g_set = tb["gold_set"]
            p0_set = tb["p0_set"]
            pr_w = float(tb.get("pr_weight", 1.0))

            u_rows = [r for r in rows if r["test_id"] not in p0_set]
            s_rows = [r for r in rows if r["test_id"] in p0_set]

            if u_rows:
                per_u = pr_w / len(u_rows)
                for r in u_rows:
                    X_add.append(featurize_public_row(r, self.pack))
                    y_add.append(1 if r["test_id"] in g_set else 0)
                    w_add.append(per_u)

            if s_rows:
                per_s = pr_w / len(s_rows)
                for r in s_rows:
                    X_rev.append(featurize_public_row(r, self.pack))
                    y_rev.append(1 if r["test_id"] not in g_set else 0)
                    w_rev.append(per_s)

        self.add_model.fit(X_add, y_add, w_add)
        self.review_model.fit(X_rev, y_rev, w_rev)
        return self

    def score_task_rows(self, rows: list[dict[str, Any]]) -> tuple[dict[str, float], dict[str, float]]:
        if not rows:
            return {}, {}
        X = [featurize_public_row(r, self.pack) for r in rows]
        p_add = self.add_model.predict_proba(X)
        p_rev = self.review_model.predict_proba(X)
        add_map = {r["test_id"]: float(s) for r, s in zip(rows, p_add)}
        rev_map = {r["test_id"]: float(s) for r, s in zip(rows, p_rev)}
        return add_map, rev_map
