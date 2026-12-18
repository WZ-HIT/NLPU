"""Interpretable 3-entry review gate (`G-empty`, `G-add`, `G-review`) for v5.1.5 Gate 2 (P9).

Design invariants:
- Strictly inspects ONLY displayed candidates in `V` (zero hidden-candidate triggers).
- Mere keyword overlap, same-file, or `cat_count >= 2` alone NEVER qualifies for triggering.
- Empirical percentile calibration is fitted strictly on training-fold tasks and frozen
  before evaluation on held-out repositories (never re-ranked on held-out scores).
- Shared across `R / L / S` (same trigger decision per task, never conditioned on arm output).
"""
from __future__ import annotations

import bisect
from typing import Any

from .v51_ranker import has_qualified_review_hook

TARGET_TRIGGER_BUDGETS: tuple[float, ...] = (0.10, 0.20, 0.30, 0.40, 0.50)


def is_eligible_g_empty(row: dict[str, Any]) -> bool:
    """`G-empty` eligibility for displayed candidate when `P0` is empty."""
    tcm = str(row.get("a_target_call_match") or "none")
    has_bound_call = tcm in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded")
    if not has_bound_call and not bool(row.get("b_pass_body_with_guard")):
        return False
    return bool(
        row.get("a_local_assertion")
        or row.get("a_shared_check_only")
        or row.get("has_flowing_boundary")
        or row.get("b_pass_body_with_guard")
        or str(row.get("b_guard_applies") or "none") != "none"
    )


def is_eligible_g_add(row: dict[str, Any]) -> bool:
    """`G-add` eligibility for unselected displayed candidate (`V - P0`) when `P0` is non-empty."""
    if row.get("in_p0"):
        return False
    tcm = str(row.get("a_target_call_match") or "none")
    has_bound_call = tcm in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded")
    if not has_bound_call and not bool(row.get("b_pass_body_with_guard")):
        return False
    cto = str(row.get("a_case_table_owner") or "unknown")
    return bool(
        row.get("a_p0_uncovered_axis")
        or cto in ("parametrize_table", "explicit_case_list", "input_loop")
        or row.get("has_flowing_boundary")
        or row.get("b_has_omitted_task_kwarg")
        or row.get("b_pass_body_with_guard")
    )


def is_eligible_g_review(row: dict[str, Any]) -> bool:
    """`G-review` eligibility for selected displayed candidate (`V & P0`) when `P0` is non-empty."""
    return bool(row.get("in_p0")) and has_qualified_review_hook(row)


def compute_task_gate_raw_scores(
    *,
    displayed_rows: list[dict[str, Any]],
    p0_is_empty: bool,
    add_scores: dict[str, float],
    review_scores: dict[str, float],
) -> dict[str, Any]:
    """Compute raw per-entry gate scores strictly from displayed `V` rows."""
    if not displayed_rows:
        return {
            "g_empty_score": None,
            "g_add_score": None,
            "g_review_score": None,
            "g_empty_cands": [],
            "g_add_cands": [],
            "g_review_cands": [],
        }

    if p0_is_empty:
        elig_e = [r for r in displayed_rows if is_eligible_g_empty(r)]
        best_e = max((add_scores.get(r["test_id"], 0.0) for r in elig_e), default=None)
        return {
            "g_empty_score": best_e,
            "g_add_score": None,
            "g_review_score": None,
            "g_empty_cands": [r["test_id"] for r in elig_e],
            "g_add_cands": [],
            "g_review_cands": [],
        }

    elig_a = [r for r in displayed_rows if is_eligible_g_add(r)]
    elig_r = [r for r in displayed_rows if is_eligible_g_review(r)]
    best_a = max((add_scores.get(r["test_id"], 0.0) for r in elig_a), default=None)
    best_r = max((review_scores.get(r["test_id"], 0.0) for r in elig_r), default=None)
    return {
        "g_empty_score": None,
        "g_add_score": best_a,
        "g_review_score": best_r,
        "g_empty_cands": [],
        "g_add_cands": [r["test_id"] for r in elig_a],
        "g_review_cands": [r["test_id"] for r in elig_r],
    }


def _empirical_percentile(sorted_ref: list[float], val: float | None) -> float:
    if val is None or not sorted_ref:
        return 0.0
    pos = bisect.bisect_right(sorted_ref, val)
    return pos / len(sorted_ref)


class FrozenReviewGate:
    """Empirical-percentile 3-entry review gate fitted strictly on training-fold tasks."""

    def __init__(self) -> None:
        self.ref_empty: list[float] = []
        self.ref_add: list[float] = []
        self.ref_review: list[float] = []
        self.budget_thresholds: dict[float, float] = {}

    def fit(self, train_gate_records: list[dict[str, Any]]) -> "FrozenReviewGate":
        """Calibrate empirical score distributions & frozen budget thresholds on training tasks."""
        self.ref_empty = sorted(
            float(r["g_empty_score"]) for r in train_gate_records if r["g_empty_score"] is not None
        )
        self.ref_add = sorted(
            float(r["g_add_score"]) for r in train_gate_records if r["g_add_score"] is not None
        )
        self.ref_review = sorted(
            float(r["g_review_score"]) for r in train_gate_records if r["g_review_score"] is not None
        )

        # Compute unified task percentile scores on training fold, then freeze threshold for each target trigger budget
        train_scores: list[float] = []
        for r in train_gate_records:
            sc, _entry = self.score_task(r)
            train_scores.append(sc)
        train_scores.sort()
        n = len(train_scores)
        self.budget_thresholds = {}
        for b in TARGET_TRIGGER_BUDGETS:
            if n == 0:
                self.budget_thresholds[b] = 1.0
                continue
            # Threshold at (1 - b) quantile so roughly fraction `b` of training tasks exceed or equal it
            idx = max(0, min(n - 1, int((1.0 - b) * n)))
            thr = train_scores[idx]
            # Never let a 0.0 score trigger an ineligible task
            self.budget_thresholds[b] = max(thr, 1e-9)
        return self

    def score_task(self, gate_rec: dict[str, Any]) -> tuple[float, str]:
        """Return `(calibrated_score_in_0_1, winning_entry)` for one task."""
        if gate_rec["g_empty_score"] is not None:
            return _empirical_percentile(self.ref_empty, gate_rec["g_empty_score"]), "G-empty"
        p_add = _empirical_percentile(self.ref_add, gate_rec["g_add_score"])
        p_rev = _empirical_percentile(self.ref_review, gate_rec["g_review_score"])
        if p_add <= 0.0 and p_rev <= 0.0:
            return 0.0, "none"
        if p_add >= p_rev:
            return p_add, "G-add"
        return p_rev, "G-review"

    def should_trigger(self, gate_rec: dict[str, Any], *, threshold: float) -> tuple[bool, str, float]:
        sc, entry = self.score_task(gate_rec)
        if entry == "none" or sc <= 0.0:
            return False, "none", 0.0
        return (sc >= threshold), entry, sc

    def diagnose_task(self, gate_rec: dict[str, Any], *, threshold: float) -> dict[str, Any]:
        """T7a: Detailed per-entry eligibility, raw score, ref size, percentile, threshold, and block reason.

        Returns exact mutually-exclusive `block_reason` in:
        - `"triggered"`
        - `"no_eligible_candidate"`
        - `"empty_reference_dist"`
        - `"zero_percentile_score"`
        - `"below_budget_threshold"`
        """
        entries: dict[str, dict[str, Any]] = {}
        entry_specs = (
            ("G-empty", "g_empty_score", "g_empty_cands", self.ref_empty),
            ("G-add", "g_add_score", "g_add_cands", self.ref_add),
            ("G-review", "g_review_score", "g_review_cands", self.ref_review),
        )
        for ename, skey, ckey, ref_dist in entry_specs:
            raw_s = gate_rec.get(skey)
            cands = list(gate_rec.get(ckey) or [])
            elig = (raw_s is not None) and (len(cands) > 0)
            pct = _empirical_percentile(ref_dist, raw_s) if elig else 0.0
            passed = bool(elig and pct > 0.0 and pct >= threshold)
            entries[ename] = {
                "eligible": elig,
                "evidence_ids": cands,
                "raw_score": None if raw_s is None else float(raw_s),
                "ref_size": len(ref_dist),
                "percentile": float(pct),
                "threshold": float(threshold),
                "passed": passed,
            }

        eligible_entries = [ename for ename, info in entries.items() if info["eligible"]]
        eligible_only_trigger = len(eligible_entries) > 0
        triggered, win_entry, task_pct = self.should_trigger(gate_rec, threshold=threshold)

        if triggered:
            block_reason = "triggered"
        elif not eligible_entries:
            block_reason = "no_eligible_candidate"
        elif all(entries[e]["ref_size"] == 0 for e in eligible_entries):
            block_reason = "empty_reference_dist"
        elif all(entries[e]["percentile"] <= 0.0 for e in eligible_entries):
            block_reason = "zero_percentile_score"
        else:
            block_reason = "below_budget_threshold"

        return {
            "eligible_only_trigger": eligible_only_trigger,
            "triggered": triggered,
            "winning_entry": win_entry,
            "task_percentile": float(task_pct),
            "threshold": float(threshold),
            "block_reason": block_reason,
            "entries": entries,
        }


def evaluate_legacy_gate_on_rows(
    *,
    displayed_rows: list[dict[str, Any]],
    p0_is_empty: bool,
    window_limit: int | None = 6,
) -> bool:
    """Replicate legacy T1/T2/T3 trigger logic on `displayed_rows[:window_limit]` for G2 comparison."""
    rows = displayed_rows if window_limit is None else displayed_rows[:window_limit]
    if not rows:
        return False

    def _is_coupled(r: dict[str, Any]) -> bool:
        if r.get("has_mock_interception"):
            return False
        if int(r.get("cat_count") or 0) >= 2:
            return True
        if bool(r.get("has_flowing_boundary")):
            return True
        return False

    if p0_is_empty:
        return any(
            (int(r.get("cat_count") or 0) > 0) and (_is_coupled(r) or float(r.get("raw_score") or 0.0) >= 8.0)
            for r in rows
        )
    # T2: unselected coupled candidate with raw_score >= 9.5
    if any((not r.get("in_p0")) and _is_coupled(r) and float(r.get("raw_score") or 0.0) >= 9.5 for r in rows):
        return True
    # T3: selected P0 candidate with mock interception
    if any(r.get("in_p0") and bool(r.get("has_mock_interception")) for r in displayed_rows):
        return True
    return False
