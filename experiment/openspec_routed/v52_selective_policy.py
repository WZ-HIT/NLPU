"""v5.2 Phase 1 (T12a, T12b, T12d): Tri-dimensional state gate & dual-layer conditional evidence router.

Strictly operates ONLY on verified inference-time features (`v52-inference-features.csv`
plus strictly out-of-fold public C2 indicator when comparing C2-hybrid baselines).
Zero gold labels, zero historical `proposal.md` tags, zero partition indicators at inference time.

Components:
1. Evidence Routers (`T12b` & `T12d`): map an awakened task's inference-time feature dict
   `z = (c_req, tau_maint, s_P0, manifest_profile)` to an exact sealed evidence arm in
   `{"P0", "S", "S+Repo", "S+Repo+CS"}`:
   - `E_S`, `E_S_Repo`, `E_S_Repo_CS`: fixed single-arm baselines
   - `E_DropAssertOpsToS`: T12d ablation falling back to `S` when `manifest_assert_ops_only == 1`
   - `E_CondCS_ParamOnly`: T12d conditional CS mounting `CS` only when `manifest_has_param_fact == 1`
   - `R1_Layer1_1CProtect` / `R1_Layer1_1CCondS`: Layer-1 completeness routing (`1A`, `1B`, `1C`)
   - `R2_Layer2_InferOnly`: Inference-time Layer-2 maintenance evolution routing (`P1/P2/T1/T2`)
   - `R3_DualLayer_v52`: Joint Layer-1 x Layer-2 x Conditional CS routing (`1C` branch selectable)
2. Selective Review-Target Gates (`T12a`): decide `pi_gate(z) in {0, 1}`:
   - `G_Always`: wake 100% of tasks
   - `G_EmptyOnly`: wake `p0_is_empty == 1` only
   - `G_FrozenC2`: v5.1.5 frozen heuristic C2 gate
   - `G_C2_Plus_T12a`: C2 augmented with T12a Empty-Draft Authenticity Rescue (waking untriggered
     empty drafts that exhibit strong existing-symbol test-call & assertion collision while blocking
     new-feature lexical/missing-symbol negatives) and Single-Draft Evidence-Strength Guard
     (protecting closed `|P0| == 1` drafts that lack strong uncovered production-call collision)
   - `G_TriState_Utility`: L2-regularized state-stratified expected-net-utility gate fitted
     strictly inside the 6 training repositories of each 7-Repo LORO fold.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any


def _f(row: dict[str, Any], key: str) -> float:
    return float(row[key])


def _i(row: dict[str, Any], key: str) -> int:
    return int(float(row[key]))


# ---------------------------------------------------------------------------
# T12b & T12d: Deterministic Inference-Time Evidence Routers
# ---------------------------------------------------------------------------

SUPPORTED_ROUTERS: tuple[str, ...] = (
    "E_R",
    "E_L",
    "E_S",
    "E_S_Repo",
    "E_S_Repo_CS",
    "E_DropAssertOpsToS",
    "E_CondCS_ParamOnly",
    "R1_Layer1_1CProtect",
    "R1_Layer1_1CStateCond",
    "R2_Layer2_InferOnly",
    "R3_DualLayer_1CProtect",
    "R3_DualLayer_v52",
)


def select_evidence_arm(router_name: str, feat: dict[str, Any]) -> str:
    """Map inference-time feature row `feat` to an exact sealed arm in `{'P0','R','L','S','S+Repo','S+Repo+CS'}`."""
    r1 = str(feat["route1_completeness"])
    r2 = str(feat["route2_infer_primary"])
    assert_only = _i(feat, "manifest_assert_ops_only") == 1
    has_param = _i(feat, "manifest_has_param_fact") == 1
    has_cs = _i(feat, "manifest_cs_question_count") > 0
    has_repo_facts = _i(feat, "manifest_repo_fact_count") > 0
    p0_empty = _i(feat, "p0_is_empty") == 1
    p0_multi = _i(feat, "p0_is_multi") == 1
    closed_hits = _i(feat, "top8_closed_call_assert_count")
    exact_hits = _i(feat, "top8_exact_prod_call_count")

    if router_name == "E_R":
        return "R"
    if router_name == "E_L":
        return "L"
    if router_name == "E_S":
        return "S"
    if router_name == "E_S_Repo":
        return "S+Repo"
    if router_name == "E_S_Repo_CS":
        return "S+Repo+CS"

    if router_name == "E_DropAssertOpsToS":
        return "S" if assert_only else "S+Repo+CS"

    if router_name == "E_CondCS_ParamOnly":
        return "S+Repo+CS" if (has_param and has_cs) else "S+Repo"

    if router_name in ("R1_Layer1_1CProtect", "R1_Layer1_1CStateCond"):
        if r1 == "1B":
            return "S"
        if r1 == "1A":
            return "S+Repo+CS" if (has_param and has_cs) else "S+Repo"
        # 1C branch: compare strict P0 protection vs draft-state-conditioned completion
        if router_name == "R1_Layer1_1CProtect":
            return "P0"
        if p0_multi and has_repo_facts:
            return "S+Repo+CS" if has_cs else "S+Repo"
        if p0_empty and closed_hits >= 3 and exact_hits >= 1:
            return "S"
        return "P0"

    if router_name == "R2_Layer2_InferOnly":
        if r2 == "P2":
            return "S+Repo"
        if r2 == "T2":
            return "S+Repo+CS" if has_cs else "S+Repo"
        if r2 == "T1":
            return "S+Repo+CS" if (has_param and has_cs) else "S+Repo"
        return "S+Repo+CS" if (has_param and has_cs) else "S+Repo"

    if router_name in ("R3_DualLayer_1CProtect", "R3_DualLayer_v52"):
        if r1 == "1B":
            # Short anchored tasks: pure static call/assertion relations prevent dilution
            return "S"
        if r1 == "1C":
            if router_name == "R3_DualLayer_1CProtect":
                return "P0"
            # State-conditioned 1C: protect fragile |P0|==1 drafts & ungrounded empties;
            # allow multi-draft structural completion when P0 already grounded >=2 tests and Repo facts exist.
            if p0_multi and has_repo_facts:
                return "S+Repo+CS" if has_cs else "S+Repo"
            if p0_empty and closed_hits >= 3 and exact_hits >= 1:
                return "S"
            return "P0"
        # 1A tasks routed by inference-time maintenance evolution type
        if r2 == "P2":
            # Interface / signature / mock / default migration: Repo structural facts without CS hesitation
            return "S+Repo"
        if r2 == "T2":
            return "S+Repo+CS" if has_cs else "S+Repo"
        # 1A x (P1 | T1): mount CS specifically when parameter-table coverage ambiguity exists
        return "S+Repo+CS" if (has_param and has_cs) else "S+Repo"

    raise ValueError(f"Unknown router_name: {router_name!r}")


# ---------------------------------------------------------------------------
# T12a: Empty-Draft Authenticity Score & Single-Draft Evidence-Strength Guard
# ---------------------------------------------------------------------------

def empty_draft_authenticity_score(feat: dict[str, Any]) -> float:
    """Pure inference-time authenticity score separating missed existing-behavior positives
    from net-new-feature true negatives when `P0 == []`.

    Anchors primarily on *multi-candidate closed call-and-assertion density* (`top8_closed_call_assert_count`
    and `top8_exact_prod_call_count`), avoiding false wake-ups when a new-feature PR merely mentions a
    single generic existing class name (`closed_top8 <= 1`).
    """
    called_ratio = _f(feat, "pr_anchor_called_by_tests_ratio")
    called_cnt = _i(feat, "pr_anchor_called_by_tests_count")
    prod_def_ratio = _f(feat, "pr_anchor_existing_prod_def_ratio")
    closed_top8 = _i(feat, "top8_closed_call_assert_count")
    exact_top8 = _i(feat, "top8_exact_prod_call_count")
    direct_top8 = _i(feat, "top8_direct_or_helper_call_count")
    lex_only_top8 = _i(feat, "top8_lexical_only_count")
    top8_cnt = max(1, _i(feat, "top8_count"))
    nontrivial_repo = _i(feat, "manifest_nontrivial_repo_fact_count")
    s1_read_ratio = _f(feat, "s1_read_top8_file_ratio")

    new_feat_lex = _i(feat, "clue_new_feature_lex_flag")
    bugfix_lex = _i(feat, "clue_bugfix_lex_flag")
    missing_path = _i(feat, "clue_has_missing_explicit_path")
    missing_sym = _i(feat, "clue_missing_backtick_prod_sym_count")
    is_1c = _i(feat, "r1_is_1C")

    # Discount raw symbol-call ratio when <=1 candidate in Top-8 actually closes a call+assertion loop
    closed_gate_mult = 1.0 if closed_top8 >= 3 else (0.55 if closed_top8 == 2 else 0.15)
    pos_signal = (
        2.2 * (closed_top8 / top8_cnt)
        + 0.75 * float(closed_top8 >= 3)
        + 1.1 * (exact_top8 / top8_cnt)
        + 0.9 * called_ratio * closed_gate_mult
        + 0.30 * math.log1p(called_cnt) * closed_gate_mult
        + 0.45 * prod_def_ratio * closed_gate_mult
        + 0.45 * float(bugfix_lex)
        + 0.30 * float(nontrivial_repo > 0)
        + 0.35 * (1.0 - s1_read_ratio) * float(direct_top8 > 0)
    )
    neg_penalty = (
        1.25 * float(new_feat_lex)
        + 1.15 * float(missing_path)
        + 0.50 * math.log1p(missing_sym)
        + 1.00 * (lex_only_top8 / top8_cnt)
        + 0.85 * float(is_1c and closed_top8 < 3)
    )
    return pos_signal - neg_penalty


def single_draft_uncovered_evidence_score(feat: dict[str, Any]) -> float:
    """Pure inference-time uncovered-evidence strength for `|P0| == 1` tasks.

    Protects confident, closed single-method predictions unless unselected Top-8 candidates
    exhibit strong independent production-call & uncovered-callee/axis collision, or `P0`
    itself lacks static call/symbol support.
    """
    p0_sup = _f(feat, "p0_supported_ratio")
    unsel_exact = _i(feat, "unselected_top8_exact_prod_call_count")
    unsel_closed = _i(feat, "unselected_top8_closed_call_assert_count")
    unsel_uncov_cal = _i(feat, "unselected_top8_uncovered_callee_count")
    unsel_uncov_ax = _i(feat, "unselected_top8_uncovered_axis_count")
    has_param = _i(feat, "manifest_has_param_fact")
    s1_read = _f(feat, "s1_read_top8_file_ratio")

    return (
        1.2 * (1.0 - p0_sup)
        + 0.45 * float(unsel_exact)
        + 0.35 * float(unsel_closed)
        + 0.55 * float(unsel_uncov_cal)
        + 0.35 * float(unsel_uncov_ax)
        + 0.30 * float(has_param)
        + 0.35 * (1.0 - s1_read)
    )


@dataclass
class CalibratedC2PlusT12aGate:
    """Low-degree-of-freedom tri-dimensional state gate calibrated strictly on 6 training repos per LORO fold."""
    empty_auth_threshold: float
    single_guard_threshold: float
    enable_p2_nonempty_rescue: bool = True
    enable_1b_bugfix_rescue: bool = True

    def should_wake(self, feat: dict[str, Any], c2_triggered: bool) -> bool:
        p0_empty = _i(feat, "p0_is_empty") == 1
        p0_single = _i(feat, "p0_is_single") == 1
        r1 = str(feat["route1_completeness"])
        r2 = str(feat["route2_infer_primary"])
        unsel_exact = _i(feat, "unselected_top8_exact_prod_call_count")
        is_bugfix = _i(feat, "clue_bugfix_lex_flag") == 1

        # 1B short-anchored bugfix rescue: pure `S` relations rescue short bugfix PRs missed by C2
        if self.enable_1b_bugfix_rescue and r1 == "1B" and is_bugfix:
            return True

        if p0_empty:
            auth = empty_draft_authenticity_score(feat)
            eff = auth + (0.35 if c2_triggered else 0.0)
            return eff >= self.empty_auth_threshold

        # Non-empty rescue for Layer-2 P2 interface/signature/default-param migrations missed by C2
        p2_rescue = (
            self.enable_p2_nonempty_rescue
            and r1 == "1A"
            and r2 == "P2"
            and unsel_exact >= 1
        )

        if p0_single:
            if not (c2_triggered or p2_rescue):
                return False
            return single_draft_uncovered_evidence_score(feat) >= self.single_guard_threshold

        # Multi-method initial draft (|P0| >= 2)
        return bool(c2_triggered or p2_rescue)


def fit_c2_plus_t12a_gate_on_train_fold(
    *,
    train_records: list[dict[str, Any]],
    router_name: str,
    neg_damage_penalty: float = 0.25,
    exact_damage_penalty: float = 0.35,
) -> CalibratedC2PlusT12aGate:
    """Calibrate `(empty_auth_threshold, single_guard_threshold, p2_rescue, 1b_bugfix_rescue)` strictly on 6 training repos."""
    empty_grid = (0.75, 0.95, 1.15, 1.35, 1.55)
    single_grid = (0.0, 0.55, 0.85, 1.15, 1.45, 1.75)

    # First decide `enable_1b_bugfix_rescue` strictly on 1B training tasks
    r1b_recs = [r for r in train_records if str(r["feat"]["route1_completeness"]) == "1B" and not r["is_zero_target"]]
    obj_1b_off = 0.0
    obj_1b_on = 0.0
    for r in r1b_recs:
        arm = select_evidence_arm(router_name, r["feat"])
        if arm == "P0":
            continue
        is_bf = _i(r["feat"], "clue_bugfix_lex_flag") == 1
        for flag_on in (False, True):
            wake = (flag_on and is_bf) or (not flag_on and r["c2_triggered"])
            if not wake:
                continue
            val = 0.0
            if r["is_neg"]:
                if r["neg_clean_p0"] == 1 and r["neg_clean_by_arm"][arm] == 0:
                    val -= neg_damage_penalty
            else:
                df1 = r["f1_by_arm"][arm] - r["f1_p0"]
                dmg = 1.0 if (r["f1_p0"] >= 1.0 - 1e-9 and r["f1_by_arm"][arm] < 1.0 - 1e-9) else 0.0
                val += df1 - exact_damage_penalty * dmg
            if flag_on:
                obj_1b_on += val
            else:
                obj_1b_off += val
    best_1b_rescue = obj_1b_on > obj_1b_off + 1e-12

    best_e_thr = 1.15
    best_e_obj = -1e18
    empty_recs = [
        r for r in train_records
        if _i(r["feat"], "p0_is_empty") == 1
        and not r["is_zero_target"]
        and not (best_1b_rescue and str(r["feat"]["route1_completeness"]) == "1B" and _i(r["feat"], "clue_bugfix_lex_flag") == 1)
    ]
    for e_thr in empty_grid:
        obj = 0.0
        for r in empty_recs:
            arm = select_evidence_arm(router_name, r["feat"])
            if arm == "P0":
                continue
            eff = empty_draft_authenticity_score(r["feat"]) + (0.35 if r["c2_triggered"] else 0.0)
            if eff < e_thr:
                continue
            if r["is_neg"]:
                if r["neg_clean_p0"] == 1 and r["neg_clean_by_arm"][arm] == 0:
                    obj -= neg_damage_penalty
            else:
                obj += (r["f1_by_arm"][arm] - r["f1_p0"])
        if obj > best_e_obj + 1e-12:
            best_e_obj = obj
            best_e_thr = e_thr

    best_s_thr = 0.55
    best_p2_rescue = True
    best_ne_obj = -1e18
    nonempty_recs = [
        r for r in train_records
        if _i(r["feat"], "p0_is_empty") == 0
        and not r["is_zero_target"]
        and not (best_1b_rescue and str(r["feat"]["route1_completeness"]) == "1B" and _i(r["feat"], "clue_bugfix_lex_flag") == 1)
    ]
    for p2_flag in (False, True):
        for s_thr in single_grid:
            obj = 0.0
            for r in nonempty_recs:
                feat = r["feat"]
                arm = select_evidence_arm(router_name, feat)
                if arm == "P0":
                    continue
                p2_res = (
                    p2_flag
                    and str(feat["route1_completeness"]) == "1A"
                    and str(feat["route2_infer_primary"]) == "P2"
                    and _i(feat, "unselected_top8_exact_prod_call_count") >= 1
                )
                if _i(feat, "p0_is_single") == 1:
                    wake = (r["c2_triggered"] or p2_res) and (
                        single_draft_uncovered_evidence_score(feat) >= s_thr
                    )
                else:
                    wake = bool(r["c2_triggered"] or p2_res)
                if not wake:
                    continue
                if r["is_neg"]:
                    if r["neg_clean_p0"] == 1 and r["neg_clean_by_arm"][arm] == 0:
                        obj -= neg_damage_penalty
                else:
                    df1 = r["f1_by_arm"][arm] - r["f1_p0"]
                    dmg = 1.0 if (r["f1_p0"] >= 1.0 - 1e-9 and r["f1_by_arm"][arm] < 1.0 - 1e-9) else 0.0
                    obj += df1 - exact_damage_penalty * dmg
            if obj > best_ne_obj + 1e-12:
                best_ne_obj = obj
                best_s_thr = s_thr
                best_p2_rescue = p2_flag

    return CalibratedC2PlusT12aGate(
        empty_auth_threshold=best_e_thr,
        single_guard_threshold=best_s_thr,
        enable_p2_nonempty_rescue=best_p2_rescue,
        enable_1b_bugfix_rescue=best_1b_rescue,
    )


# ---------------------------------------------------------------------------
# Pure L2-Regularized Ridge Tri-State Expected-Utility Gate (No C2 Dependency!)
# ---------------------------------------------------------------------------

def _solve_ridge(X: list[list[float]], y: list[float], l2_alpha: float) -> list[float]:
    """Deterministic closed-form L2 Ridge solver `(X^T X + alpha I) w = X^T y` with unpenalized intercept (col 0)."""
    n = len(X)
    if n == 0:
        return []
    d = len(X[0])
    A = [[0.0] * d for _ in range(d)]
    b = [0.0] * d
    for row, target in zip(X, y):
        for j in range(d):
            b[j] += row[j] * target
            rj = row[j]
            for k in range(j, d):
                A[j][k] += rj * row[k]
    for j in range(d):
        for k in range(j):
            A[j][k] = A[k][j]
        A[j][j] += (1e-6 if j == 0 else l2_alpha)

    # Gaussian elimination with partial pivoting
    M = [A[i][:] + [b[i]] for i in range(d)]
    for col in range(d):
        piv = max(range(col, d), key=lambda r: abs(M[r][col]))
        M[col], M[piv] = M[piv], M[col]
        denom = M[col][col]
        if abs(denom) < 1e-12:
            continue
        for k in range(col, d + 1):
            M[col][k] /= denom
        for r in range(d):
            if r != col and abs(M[r][col]) > 0.0:
                factor = M[r][col]
                for k in range(col, d + 1):
                    M[r][k] -= factor * M[col][k]
    return [M[i][d] for i in range(d)]


def _utility_feature_vec(feat: dict[str, Any], c2_triggered: bool = False) -> list[float]:
    p0_empty = float(_i(feat, "p0_is_empty"))
    p0_single = float(_i(feat, "p0_is_single"))
    e_auth = empty_draft_authenticity_score(feat)
    s_uncov = single_draft_uncovered_evidence_score(feat)
    is_1b_bug = float(_i(feat, "r1_is_1B") == 1 and _i(feat, "clue_bugfix_lex_flag") == 1)
    return [
        1.0,  # intercept
        1.0 if c2_triggered else 0.0,
        is_1b_bug,
        p0_empty,
        p0_single,
        _f(feat, "p0_log1p"),
        _f(feat, "r1_is_1A"),
        _f(feat, "r1_is_1B"),
        _f(feat, "r1_is_1C"),
        p0_empty * e_auth,
        (1.0 - p0_empty) * s_uncov,
        _f(feat, "p0_supported_ratio") * (1.0 - p0_empty),
        _f(feat, "unselected_top8_exact_prod_call_count") / 8.0,
        _f(feat, "unselected_top8_uncovered_callee_count") / 8.0,
        _f(feat, "top8_closed_call_assert_count") / 8.0,
        _f(feat, "s1_read_top8_file_ratio"),
        _f(feat, "manifest_has_param_fact"),
        _f(feat, "clue_new_feature_lex_flag"),
    ]


@dataclass
class CalibratedTriStateRidgeGate:
    """Public-feature + OOF-C2 Ridge expected-utility gate fitted per LORO fold."""
    weights: list[float]
    means: list[float]
    stds: list[float]
    wake_threshold: float

    def score(self, feat: dict[str, Any], c2_triggered: bool = False) -> float:
        raw = _utility_feature_vec(feat, c2_triggered=c2_triggered)
        x = [1.0] + [
            (raw[j] - self.means[j]) / self.stds[j]
            for j in range(1, len(raw))
        ]
        return sum(w * v for w, v in zip(self.weights, x))

    def should_wake(self, feat: dict[str, Any], c2_triggered: bool = False) -> bool:
        return self.score(feat, c2_triggered=c2_triggered) >= self.wake_threshold


def fit_tristate_ridge_gate_on_train_fold(
    *,
    train_records: list[dict[str, Any]],
    router_name: str,
    target_budget_rate: float = 0.38,
    l2_alpha: float = 60.0,
    neg_damage_penalty: float = 0.50,
    exact_damage_penalty: float = 0.30,
) -> CalibratedTriStateRidgeGate:
    """Fit L2-regularized expected-net-utility scorer strictly on 6 training repos and calibrate threshold."""
    valid_recs = [r for r in train_records if not r["is_zero_target"]]
    raw_X = [_utility_feature_vec(r["feat"], c2_triggered=r["c2_triggered"]) for r in valid_recs]
    d = len(raw_X[0])
    n = len(raw_X)
    means = [0.0] + [sum(row[j] for row in raw_X) / n for j in range(1, d)]
    stds = [1.0]
    for j in range(1, d):
        var = sum((row[j] - means[j]) ** 2 for row in raw_X) / n
        stds.append(math.sqrt(var) if var > 1e-10 else 1.0)

    X = [[1.0] + [(row[j] - means[j]) / stds[j] for j in range(1, d)] for row in raw_X]
    y: list[float] = []
    for r in valid_recs:
        arm = select_evidence_arm(router_name, r["feat"])
        if arm == "P0":
            y.append(-0.05)
            continue
        if r["is_neg"]:
            dmg = 1.0 if (r["neg_clean_p0"] == 1 and r["neg_clean_by_arm"][arm] == 0) else 0.0
            y.append(-neg_damage_penalty * dmg - 0.02)
        else:
            df1 = r["f1_by_arm"][arm] - r["f1_p0"]
            edmg = 1.0 if (r["f1_p0"] >= 1.0 - 1e-9 and r["f1_by_arm"][arm] < 1.0 - 1e-9) else 0.0
            y.append(df1 - exact_damage_penalty * edmg)

    weights = _solve_ridge(X, y, l2_alpha=l2_alpha)
    pred_scores = sorted((sum(w * v for w, v in zip(weights, row)) for row in X), reverse=True)
    k_idx = max(0, min(len(pred_scores) - 1, int(round(target_budget_rate * len(pred_scores))) - 1))
    # Require positive expected utility floor >= 0.005 so we never wake clearly negative-utility tasks just to fill quota
    thr = max(0.005, pred_scores[k_idx])
    return CalibratedTriStateRidgeGate(
        weights=weights,
        means=means,
        stds=stds,
        wake_threshold=thr,
    )
