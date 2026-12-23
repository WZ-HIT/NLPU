"""v5.3.2 Phase 3.5 Statistical Scorer for Stage-2 `{A, B, C, D}` Factorial.

Computes:
- `RQ1_model`: `C - A` (enhanced cross-file modeling without machine verifier)
- `RQ2_fv`: `D - C` (machine verifier gain with enhanced modeling)
- `RQ3_interaction`: `(D - C) - (B - A)` (does higher coverage amplify verifier gain?)
- `D_minus_B`: `D - B`
- `RQ4_rules`: `B - F1_plus_v21_ctrl` (if contemporaneous control present; otherwise vs historical `F1+`)
- Both Macro F1 (per-PR mean) and independently re-aggregated Micro F1 bootstrap + Holm-Bonferroni `p_holm` + LORO
- Negative clean-empty rate & FP method counts, `exact_match_p0` damage, `pos_empty_p0` hits,
  separate `add` / `remove` TP/FP counts, `V0` rate, and recorded-usage cost subtotal (`None` preserved!).
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import random
from typing import Any

from .multirepo_runner import now_utc, read_json, write_json
from .v53_factorial_scoring import (
    compute_method_set_metrics,
    holm_bonferroni_adjust,
    macro_contrast_significance,
)
from .v532_selective_contract import V532_OPTIONAL_CTRL_ARM, V532_STAGE2_ARMS

DS_RATES_PER_1M = (0.28, 0.028, 0.42)


def _micro_f1(tp: int, fp: int, fn: int) -> float:
    denom = 2 * tp + fp + fn
    return (2.0 * tp / denom) if denom > 0 else 0.0


def _micro_bootstrap_contrast(
    rows: list[dict[str, dict[str, int]]],
    *,
    weights: dict[str, float],
    n_iter: int = 5000,
    seed: int = 20261223,
) -> dict[str, Any]:
    n = len(rows)
    if n == 0:
        return {"delta": 0.0, "bootstrap_95ci": [0.0, 0.0]}

    def _eval(sample: list[dict[str, dict[str, int]]]) -> float:
        tot = 0.0
        for arm, w in weights.items():
            tp = sum(r[arm]["tp"] for r in sample)
            fp = sum(r[arm]["fp"] for r in sample)
            fn = sum(r[arm]["fn"] for r in sample)
            tot += w * _micro_f1(tp, fp, fn)
        return tot

    obs = _eval(rows)
    rng = random.Random(seed)
    boot = sorted(_eval([rows[rng.randrange(n)] for _ in range(n)]) for _ in range(n_iter))
    return {
        "delta": round(obs, 6),
        "bootstrap_95ci": [round(boot[int(0.025 * n_iter)], 6), round(boot[int(0.975 * n_iter)], 6)],
    }


def _cost_from_usage(usage: Any) -> float | None:
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    cached = usage.get("cached_input_tokens", 0)
    out = usage.get("output_tokens")
    if inp is None or out is None:
        return None
    try:
        uncached = max(0, int(inp) - int(cached or 0))
        cost = (
            uncached * DS_RATES_PER_1M[0]
            + int(cached or 0) * DS_RATES_PER_1M[1]
            + int(out) * DS_RATES_PER_1M[2]
        ) / 1_000_000.0
        return cost
    except (TypeError, ValueError):
        return None


def score_v532_stage2_runs(
    *,
    runs_jsonl: Path,
    host_labels_path: Path,
    historical_phase3_jsonl: Path | None = None,
    output_json: Path | None = None,
    n_iter: int = 10_000,
) -> dict[str, Any]:
    rows = [json.loads(ln) for ln in runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    labels_doc = read_json(host_labels_path)
    gold_by_tid = {
        str(k): set(v.get("gold_testcases") or [])
        for k, v in (labels_doc.get("tasks") or labels_doc).items()
        if isinstance(v, dict)
    }

    hist_f1p_by_tid: dict[str, dict[str, Any]] = {}
    if historical_phase3_jsonl and historical_phase3_jsonl.is_file():
        for ln in historical_phase3_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            obj = json.loads(ln)
            f1p = (obj.get("arms") or {}).get("F1_plus")
            if isinstance(f1p, dict):
                hist_f1p_by_tid[str(obj["task_id"])] = f1p

    present_arms = [a for a in (*V532_STAGE2_ARMS, V532_OPTIONAL_CTRL_ARM) if rows and a in (rows[0].get("arms") or {})]
    pos_rows = [r for r in rows if len(gold_by_tid.get(str(r["task_id"]), set())) > 0]
    neg_rows = [r for r in rows if len(gold_by_tid.get(str(r["task_id"]), set())) == 0]

    arm_summaries: dict[str, dict[str, Any]] = {}
    per_pos_metrics: dict[str, dict[str, dict[str, Any]]] = {a: {} for a in present_arms}

    for a in present_arms:
        tp_tot = fp_tot = fn_tot = 0
        f1s: list[float] = []
        precs: list[float] = []
        recs: list[float] = []
        add_tp = add_fp = rem_tp = rem_fp = 0
        exact_p0_total = exact_p0_damaged = exact_p0_added_fp = 0
        pos_empty_p0_total = pos_empty_p0_hits = 0
        v0_pos = 0
        missing_usage = 0
        recorded_cost = 0.0
        failures = 0

        for r in rows:
            tid = str(r["task_id"])
            ar = (r.get("arms") or {}).get(a) or {}
            if ar.get("has_failure"):
                failures += 1
            c_usd = _cost_from_usage(ar.get("usage"))
            if c_usd is None:
                missing_usage += 1
            else:
                recorded_cost += c_usd

        for r in pos_rows:
            tid = str(r["task_id"])
            gold = gold_by_tid[tid]
            p0 = set(r.get("canonical_p0") or [])
            ar = (r.get("arms") or {}).get(a) or {}
            pred = set(ar.get("final_pred") or [])
            m = compute_method_set_metrics(pred, gold)
            per_pos_metrics[a][tid] = m
            tp_tot += m["tp"]
            fp_tot += m["fp"]
            fn_tot += m["fn"]
            f1s.append(m["f1"])
            precs.append(m["precision"])
            recs.append(m["recall"])

            added = pred - p0
            removed = p0 - pred
            add_tp += len(added & gold)
            add_fp += len(added - gold)
            rem_tp += len(removed - gold)  # removing a false positive is a good removal
            rem_fp += len(removed & gold)  # removing a true positive is a bad removal

            if p0 == gold:
                exact_p0_total += 1
                if pred != gold:
                    exact_p0_damaged += 1
                    exact_p0_added_fp += len(pred - gold)
            if len(p0) == 0:
                pos_empty_p0_total += 1
                if len(pred & gold) > 0:
                    pos_empty_p0_hits += 1

            tel = ar.get("telemetry") or {}
            if (
                int(tel.get("proven_conflict_formal_count") or 0) == 0
                and int(tel.get("finite_sample_conflict_witness_count") or 0) == 0
                and int(tel.get("valid_weak_witness_count") or 0) == 0
            ):
                dedup = tel.get("deduplicated_pair_summary") or {}
                if int(dedup.get("in_scope_pair_count") or 0) == 0 and int(dedup.get("disjoint_scope_pair_count") or 0) == 0:
                    v0_pos += 1

        neg_clean = 0
        neg_fp_methods = 0
        for r in neg_rows:
            ar = (r.get("arms") or {}).get(a) or {}
            pred = set(ar.get("final_pred") or [])
            if not pred:
                neg_clean += 1
            else:
                neg_fp_methods += len(pred)

        n_pos = len(pos_rows)
        arm_summaries[a] = {
            "n_pos": n_pos,
            "n_neg": len(neg_rows),
            "macro_f1": round(sum(f1s) / n_pos, 6) if n_pos else 0.0,
            "macro_precision": round(sum(precs) / n_pos, 6) if n_pos else 0.0,
            "macro_recall": round(sum(recs) / n_pos, 6) if n_pos else 0.0,
            "micro_f1": round(_micro_f1(tp_tot, fp_tot, fn_tot), 6),
            "tp": tp_tot,
            "fp": fp_tot,
            "fn": fn_tot,
            "neg_clean_empty": neg_clean,
            "neg_specificity": round(neg_clean / len(neg_rows), 6) if neg_rows else 0.0,
            "neg_fp_methods": neg_fp_methods,
            "exact_match_p0_total": exact_p0_total,
            "exact_match_p0_damaged": exact_p0_damaged,
            "exact_match_p0_added_fp_methods": exact_p0_added_fp,
            "pos_empty_p0_total": pos_empty_p0_total,
            "pos_empty_p0_hits": pos_empty_p0_hits,
            "add_tp": add_tp,
            "add_fp": add_fp,
            "remove_good_fp": rem_tp,
            "remove_bad_tp": rem_fp,
            "v0_pos_count": v0_pos,
            "v0_pos_rate": round(v0_pos / n_pos, 4) if n_pos else 0.0,
            "failures": failures,
            "missing_usage_count": missing_usage,
            "recorded_cost_subtotal_usd": round(recorded_cost, 6),
        }

    # Paired contrasts (Macro + independently re-aggregated Micro)
    contrasts: dict[str, dict[str, Any]] = {}
    pos_tids = [str(r["task_id"]) for r in pos_rows]
    if all(a in per_pos_metrics for a in V532_STAGE2_ARMS):
        specs = [
            ("RQ1_model_C_minus_A", {"C": 1.0, "A": -1.0}),
            ("RQ2_fv_D_minus_C", {"D": 1.0, "C": -1.0}),
            ("RQ3_interaction_DC_minus_BA", {"D": 1.0, "C": -1.0, "B": -1.0, "A": 1.0}),
            ("D_minus_B", {"D": 1.0, "B": -1.0}),
        ]
        micro_rows = [
            {a: {"tp": per_pos_metrics[a][t]["tp"], "fp": per_pos_metrics[a][t]["fp"], "fn": per_pos_metrics[a][t]["fn"]} for a in V532_STAGE2_ARMS}
            for t in pos_tids
        ]
        p_map: dict[str, float] = {}
        for cname, wts in specs:
            diffs = [sum(w * per_pos_metrics[a][t]["f1"] for a, w in wts.items()) for t in pos_tids]
            mc = macro_contrast_significance(diffs, task_ids=pos_tids, n_iter=n_iter)
            mic = _micro_bootstrap_contrast(micro_rows, weights=wts, n_iter=min(n_iter, 5000))
            contrasts[cname] = {"macro_f1": mc, "micro_f1_reaggregated": mic}
            p_map[cname] = mc["paired_sign_flip_p_two_sided"]
        adj = holm_bonferroni_adjust(p_map)
        for cname, ap in adj.items():
            contrasts[cname]["macro_f1"]["p_holm"] = ap

    # RQ4_rules: B vs contemporaneous ctrl if present, else historical Phase 3 F1+
    rq4_info: dict[str, Any] = {}
    if "B" in per_pos_metrics:
        if V532_OPTIONAL_CTRL_ARM in per_pos_metrics:
            diffs_rq4 = [per_pos_metrics["B"][t]["f1"] - per_pos_metrics[V532_OPTIONAL_CTRL_ARM][t]["f1"] for t in pos_tids]
            rq4_info = {
                "reference": V532_OPTIONAL_CTRL_ARM,
                "macro_f1": macro_contrast_significance(diffs_rq4, task_ids=pos_tids, n_iter=n_iter),
            }
        elif hist_f1p_by_tid:
            common_tids = [t for t in pos_tids if t in hist_f1p_by_tid]
            diffs_rq4 = [
                per_pos_metrics["B"][t]["f1"]
                - compute_method_set_metrics(set(hist_f1p_by_tid[t].get("final_pred") or []), gold_by_tid[t])["f1"]
                for t in common_tids
            ]
            rq4_info = {
                "reference": "historical_phase3_F1_plus",
                "macro_f1": macro_contrast_significance(diffs_rq4, task_ids=common_tids, n_iter=n_iter),
            }

    total_recorded_cost = round(sum(s["recorded_cost_subtotal_usd"] for s in arm_summaries.values()), 6)
    total_missing_usage = sum(s["missing_usage_count"] for s in arm_summaries.values())
    report = {
        "schema": "v532-stage2-factorial-score-v1",
        "scored_at": now_utc(),
        "runs_jsonl": str(runs_jsonl),
        "n_tasks_total": len(rows),
        "n_pos": len(pos_rows),
        "n_neg": len(neg_rows),
        "total_missing_usage_count": total_missing_usage,
        "recorded_cost_subtotal_usd": total_recorded_cost,
        "arms": arm_summaries,
        "contrasts": contrasts,
        "RQ4_rules": rq4_info,
    }
    if output_json is not None:
        write_json(output_json, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-jsonl", type=Path, required=True)
    parser.add_argument("--host-labels", type=Path, required=True)
    parser.add_argument("--historical-phase3-jsonl", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args()
    rep = score_v532_stage2_runs(
        runs_jsonl=args.runs_jsonl,
        host_labels_path=args.host_labels,
        historical_phase3_jsonl=args.historical_phase3_jsonl,
        output_json=args.output_json,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
