"""v5.3.2 Phase 3.5 Statistical & Mechanism Scorer for 5-Arm Stage-2 Factorial.

Evaluates `{A, B, C, D}` + optional contemporaneous `F1_plus_v21_ctrl` (`CTRL`) on:
1. Primary RQs (`Macro F1` paired bootstrap 95% CI, sign-flip `p`, Holm `p_holm`, LOO, LORO,
   wins/ties/losses, and independently re-aggregated `Micro F1` bootstrap):
   - `RQ1_model_C_minus_A`: `C - A`
   - `RQ2_fv_D_minus_C`: `D - C`
   - `RQ3_interaction_DC_minus_BA`: `(D - C) - (B - A)`
   - `RQ4_rules_B_minus_CTRL`: `B - F1_plus_v21_ctrl`
   - `RQ5_full_D_minus_CTRL`: `D - F1_plus_v21_ctrl`
2. Five Phase 3.5 key mechanism metrics:
   - `Protection`: `#(P0 == G & P1 == G) / #(P0 == G)`
   - `AddPrecision`: `Add_TP / (Add_TP + Add_FP)` (both positive-only and all-tasks incl. neg FP adds)
   - `EmptyRescue`: `#(P0 == empty & (P1 & G) != empty) / #(P0 == empty & G != empty)`
   - `Delta_Gate`: `F1(P_final) - F1(P_unfiltered)` + 4-way quarantine counts (`blocked_fp_adds`,
     `blocked_tp_adds`, `prevented_tp_removals`, `prevented_fp_removals`)
   - `EffectiveVerificationEvidence`: decidable Gold methods, conflict/weak pairs (Gold vs non-Gold),
     `V0..V4` tier counts, `D - B` / `D - CTRL` decidable Gold sets, and paired `D vs C` / `B vs A`
     decision-change & recommendation-adoption audit.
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
ZERO_TARGET_POSITIVE_TASK_IDS: frozenset[str] = frozenset({"scrapy__scrapy__pr8067"})


def _most_influential_single_pr(diffs: list[float], task_ids: list[str]) -> dict[str, Any] | None:
    """Return the single PR whose leave-one-out removal shifts the macro mean delta the most."""
    n = len(diffs)
    if n <= 1 or len(task_ids) != n:
        return None
    tot = sum(diffs)
    obs_mean = tot / n
    best: dict[str, Any] | None = None
    best_abs = -1.0
    for tid, d in zip(task_ids, diffs):
        without_mean = (tot - d) / (n - 1)
        shift = obs_mean - without_mean
        if abs(shift) > best_abs:
            best_abs = abs(shift)
            best = {
                "task_id": tid,
                "pr_delta_f1": round(d, 6),
                "macro_delta_with_all": round(obs_mean, 6),
                "macro_delta_without_pr": round(without_mean, 6),
                "influence_pp": round(100.0 * shift, 4),
            }
    return best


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
        return (
            uncached * DS_RATES_PER_1M[0]
            + int(cached or 0) * DS_RATES_PER_1M[1]
            + int(out) * DS_RATES_PER_1M[2]
        ) / 1_000_000.0
    except (TypeError, ValueError):
        return None


def _load_latest_non_truncated_vr(scratch_dir: Path) -> dict[str, Any] | None:
    if not scratch_dir.is_dir():
        return None
    latest: dict[str, Any] | None = None
    for jf in sorted(scratch_dir.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
        if not jf.is_file():
            continue
        try:
            doc = read_json(jf)
        except Exception:
            continue
        if not isinstance(doc, dict) or doc.get("truncated_stdout") is True:
            continue
        sch = str(doc.get("schema") or "")
        if sch.startswith(("v53-machine-verification-report-", "v532-machine-verification-report-")) or (
            "pair_results" in doc and isinstance(doc.get("pair_results"), list)
        ):
            latest = doc
    return latest


def _tier_from_vr_or_telemetry(vr: dict[str, Any] | None, tel: dict[str, Any]) -> str:
    if vr is not None:
        prs = vr.get("pair_results") or []
        if any(p.get("weak_assertion_status") == "WEAK_ASSERTION" for p in prs):
            return "V4"
        if any(p.get("conflict_status") == "PROVEN_CONFLICT" for p in prs):
            return "V3"
        if any(p.get("conflict_status") == "FINITE_SAMPLE_CONFLICT_WITNESS" for p in prs):
            return "V2"
        if any(p.get("scope_status") in {"IN_SCOPE", "DISJOINT_SCOPE"} for p in prs):
            return "V1"
        return "V0"
    if int(tel.get("valid_weak_witness_count") or 0) > 0:
        return "V4"
    if int(tel.get("proven_conflict_formal_count") or 0) > 0:
        return "V3"
    if int(tel.get("finite_sample_conflict_witness_count") or 0) > 0:
        return "V2"
    dedup = tel.get("deduplicated_pair_summary") or {}
    if int(dedup.get("in_scope_pair_count") or 0) > 0 or int(dedup.get("disjoint_scope_pair_count") or 0) > 0:
        return "V1"
    return "V0"


def _p0_stratum(p0_len: int) -> str:
    if p0_len == 0:
        return "pos_empty_p0"
    if p0_len == 1:
        return "pos_single_p0"
    return "pos_multi_p0"


def _safe_ratio(num: int, denom: int) -> float | None:
    return round(num / denom, 6) if denom > 0 else None


def score_v532_stage2_runs(
    *,
    runs_jsonl: Path,
    host_labels_path: Path,
    seals_jsonl: Path | None = None,
    historical_phase3_jsonl: Path | None = None,
    output_json: Path | None = None,
    n_iter: int = 10_000,
) -> dict[str, Any]:
    rows = [json.loads(ln) for ln in runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    labels_doc = read_json(host_labels_path)
    raw_labels_map = labels_doc.get("tasks") if isinstance(labels_doc.get("tasks"), dict) else labels_doc
    gold_by_tid = {
        str(k): set(v.get("gold_testcases") or [])
        for k, v in raw_labels_map.items()
        if isinstance(v, dict)
    }

    seals_dataset_by_tid: dict[str, str] = {}
    if seals_jsonl and seals_jsonl.is_file():
        for ln in seals_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            sobj = json.loads(ln)
            seals_dataset_by_tid[str(sobj["task_id"])] = str(sobj.get("dataset") or "")

    has_unlisted_tasks = any(str(r["task_id"]) not in raw_labels_map for r in rows)

    hist_f1p_by_tid: dict[str, dict[str, Any]] = {}
    if historical_phase3_jsonl and historical_phase3_jsonl.is_file():
        for ln in historical_phase3_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            obj = json.loads(ln)
            f1p = (obj.get("arms") or {}).get("F1_plus")
            if isinstance(f1p, dict):
                hist_f1p_by_tid[str(obj["task_id"])] = f1p

    present_arms = [
        a for a in (*V532_STAGE2_ARMS, V532_OPTIONAL_CTRL_ARM) if rows and a in (rows[0].get("arms") or {})
    ]
    pos_rows: list[dict[str, Any]] = []
    pos_zero_gold_rows: list[dict[str, Any]] = []
    neg_rows: list[dict[str, Any]] = []
    for r in rows:
        tid = str(r["task_id"])
        gold = gold_by_tid.get(tid, set())
        if len(gold) > 0:
            pos_rows.append(r)
            continue
        if tid in seals_dataset_by_tid:
            is_pos_part = seals_dataset_by_tid[tid].startswith(("train_pos", "dev_pos", "test_pos", "pos"))
        else:
            lrec = raw_labels_map.get(tid) if isinstance(raw_labels_map.get(tid), dict) else {}
            ds_tag = str(lrec.get("dataset") or lrec.get("partition") or "")
            is_pos_part = (
                (tid in ZERO_TARGET_POSITIVE_TASK_IDS)
                or ds_tag.startswith(("train_pos", "dev_pos", "test_pos", "positive"))
                or (has_unlisted_tasks and tid in raw_labels_map)
            )
        if is_pos_part:
            pos_zero_gold_rows.append(r)
        else:
            neg_rows.append(r)
    pos_tids = [str(r["task_id"]) for r in pos_rows]
    exec_runs_root = runs_jsonl.parent / "runs"

    pzg_native_clean = sum(1 for r in pos_zero_gold_rows if not (r.get("canonical_p0") or []))
    pzg_native_fp = sum(len(set(r.get("canonical_p0") or [])) for r in pos_zero_gold_rows)
    pzg_audit_by_arm: dict[str, dict[str, Any]] = {}

    # Native baseline (canonical_p0)
    native_pos_metrics: dict[str, dict[str, Any]] = {}
    native_by_stratum: dict[str, list[float]] = {"pos_empty_p0": [], "pos_single_p0": [], "pos_multi_p0": []}
    for r in pos_rows:
        tid = str(r["task_id"])
        p0 = set(r.get("canonical_p0") or [])
        m0 = compute_method_set_metrics(p0, gold_by_tid[tid])
        native_pos_metrics[tid] = m0
        native_by_stratum[_p0_stratum(len(p0))].append(m0["f1"])
    native_neg_clean = sum(1 for r in neg_rows if not (r.get("canonical_p0") or []))
    native_summary = {
        "n_pos": len(pos_rows),
        "n_neg": len(neg_rows),
        "macro_f1": round(sum(m["f1"] for m in native_pos_metrics.values()) / len(pos_rows), 6) if pos_rows else 0.0,
        "macro_precision": round(sum(m["precision"] for m in native_pos_metrics.values()) / len(pos_rows), 6) if pos_rows else 0.0,
        "macro_recall": round(sum(m["recall"] for m in native_pos_metrics.values()) / len(pos_rows), 6) if pos_rows else 0.0,
        "neg_clean_empty": native_neg_clean,
        "neg_specificity": round(native_neg_clean / len(neg_rows), 6) if neg_rows else 0.0,
        "by_p0_stratum_macro_f1": {
            k: round(sum(v) / len(v), 6) if v else None for k, v in native_by_stratum.items()
        },
    }

    arm_summaries: dict[str, dict[str, Any]] = {}
    gate_net_effect: dict[str, dict[str, Any]] = {}
    ver_evidence_audit: dict[str, dict[str, Any]] = {}
    decidable_gold_sets: dict[str, set[tuple[str, str]]] = {}
    v_tier_by_arm_tid: dict[str, dict[str, str]] = {}
    per_pos_metrics: dict[str, dict[str, dict[str, Any]]] = {a: {} for a in present_arms}
    per_pos_pred: dict[str, dict[str, set[str]]] = {a: {} for a in present_arms}

    for a in present_arms:
        tp_tot = fp_tot = fn_tot = 0
        f1s: list[float] = []
        precs: list[float] = []
        recs: list[float] = []
        unf_f1s: list[float] = []
        gate_diffs_pos: list[float] = []
        stratum_f1s: dict[str, list[float]] = {"pos_empty_p0": [], "pos_single_p0": [], "pos_multi_p0": []}

        add_tp = add_fp = rem_good_fp = rem_bad_tp = 0
        exact_p0_total = exact_p0_protected = exact_p0_damaged = 0
        exact_p0_added_fp = exact_p0_removed_tp = 0
        pos_empty_p0_total = pos_empty_p0_hits = pos_empty_p0_exact = 0
        neg_added_fp_methods = 0

        blocked_fp_adds_pos = blocked_fp_adds_neg = blocked_tp_adds = 0
        prevented_tp_removals = prevented_fp_removals = 0
        q_reasons_add: Counter[str] = Counter()
        q_reasons_rem: Counter[str] = Counter()

        failures = exec_failures = parse_failures = fallback_count = 0
        missing_usage = 0
        recorded_cost = 0.0

        dec_gold: set[tuple[str, str]] = set()
        proven_conf_gold = proven_conf_non_gold = 0
        fin_conf_gold = fin_conf_non_gold = 0
        weak_gold = weak_non_gold = 0
        tiers_pos: Counter[str] = Counter()
        tiers_neg: Counter[str] = Counter()
        tier_map: dict[str, str] = {}
        benefited_vs_native = harmed_vs_native = 0
        rec_adopt_pos = rec_total_pos = 0
        rec_exclude_adopted = rec_exclude_total = 0
        vr_files_found = 0

        for r in rows:
            tid = str(r["task_id"])
            ar = (r.get("arms") or {}).get(a) or {}
            if ar.get("has_failure"):
                failures += 1
            if ar.get("execution_failed"):
                exec_failures += 1
            if ar.get("parse_failed"):
                parse_failures += 1
            if ar.get("fallback_to_p0"):
                fallback_count += 1
            c_usd = _cost_from_usage(ar.get("usage"))
            if c_usd is None:
                missing_usage += 1
            else:
                recorded_cost += c_usd
            for q in (ar.get("quarantined_add") or []):
                q_reasons_add[str((q or {}).get("reason") or "unknown")] += 1
            for q in (ar.get("quarantined_remove") or []):
                q_reasons_rem[str((q or {}).get("reason") or "unknown")] += 1

            gold = gold_by_tid.get(tid, set())
            is_pos = len(gold) > 0
            tel = ar.get("telemetry") or {}
            vr = _load_latest_non_truncated_vr(exec_runs_root / tid / a / "scratch")
            if vr is not None:
                vr_files_found += 1
            tier = _tier_from_vr_or_telemetry(vr, tel)
            tier_map[tid] = tier
            if is_pos:
                tiers_pos[tier] += 1
            else:
                tiers_neg[tier] += 1

            final_pred_set = set(ar.get("final_pred") or [])
            if vr is not None:
                for p_res in (vr.get("pair_results") or []):
                    test_id_p = str(p_res.get("test_id") or "")
                    in_g = test_id_p in gold
                    imp = str(p_res.get("impact_state") or "")
                    if in_g and imp in {"CONFLICT", "IN_SCOPE_WEAK_ASSERTION", "EXISTING_INPUTS_PRESERVED"}:
                        dec_gold.add((tid, test_id_p))
                    cs = str(p_res.get("conflict_status") or "")
                    if cs == "PROVEN_CONFLICT":
                        if in_g:
                            proven_conf_gold += 1
                        else:
                            proven_conf_non_gold += 1
                    elif cs == "FINITE_SAMPLE_CONFLICT_WITNESS":
                        if in_g:
                            fin_conf_gold += 1
                        else:
                            fin_conf_non_gold += 1
                    if str(p_res.get("weak_assertion_status") or "") == "WEAK_ASSERTION":
                        if in_g:
                            weak_gold += 1
                        else:
                            weak_non_gold += 1
                for test_id_s, tsum in (vr.get("per_test_summary") or {}).items():
                    rec_name = str(tsum.get("overall_recommendation") or "")
                    if rec_name in {
                        "HIGH_PRIORITY_LOCALIZE_AND_PROTECT",
                        "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE",
                        "RETAIN_AND_CHECK_IN_PLACE_EXTENSION",
                    }:
                        rec_total_pos += 1
                        if test_id_s in final_pred_set:
                            rec_adopt_pos += 1
                    elif rec_name == "SUPPORT_EXCLUSION":
                        rec_exclude_total += 1
                        if test_id_s not in final_pred_set:
                            rec_exclude_adopted += 1

        for r in pos_rows:
            tid = str(r["task_id"])
            gold = gold_by_tid[tid]
            p0 = set(r.get("canonical_p0") or [])
            ar = (r.get("arms") or {}).get(a) or {}
            pred = set(ar.get("final_pred") or [])
            unf = set(ar.get("p1_unfiltered_ids") if ar.get("p1_unfiltered_ids") is not None else pred)
            m = compute_method_set_metrics(pred, gold)
            m_unf = compute_method_set_metrics(unf, gold)
            per_pos_metrics[a][tid] = m
            per_pos_pred[a][tid] = pred

            tp_tot += m["tp"]
            fp_tot += m["fp"]
            fn_tot += m["fn"]
            f1s.append(m["f1"])
            precs.append(m["precision"])
            recs.append(m["recall"])
            unf_f1s.append(m_unf["f1"])
            gate_diffs_pos.append(m["f1"] - m_unf["f1"])
            stratum_f1s[_p0_stratum(len(p0))].append(m["f1"])

            nat_f1 = native_pos_metrics[tid]["f1"]
            if m["f1"] > nat_f1 + 1e-9:
                benefited_vs_native += 1
            elif m["f1"] < nat_f1 - 1e-9:
                harmed_vs_native += 1

            added = pred - p0
            removed = p0 - pred
            add_tp += len(added & gold)
            add_fp += len(added - gold)
            rem_good_fp += len(removed - gold)
            rem_bad_tp += len(removed & gold)

            if p0 == gold:
                exact_p0_total += 1
                if pred == gold:
                    exact_p0_protected += 1
                else:
                    exact_p0_damaged += 1
                    exact_p0_added_fp += len(pred - gold)
                    exact_p0_removed_tp += len(gold - pred)
            if len(p0) == 0:
                pos_empty_p0_total += 1
                if len(pred & gold) > 0:
                    pos_empty_p0_hits += 1
                if pred == gold:
                    pos_empty_p0_exact += 1

            if not ar.get("has_failure"):
                q_adds = (unf - p0) - (pred - p0)
                q_rems = (p0 - unf) - (p0 - pred)
                blocked_fp_adds_pos += len(q_adds - gold)
                blocked_tp_adds += len(q_adds & gold)
                prevented_tp_removals += len(q_rems & gold)
                prevented_fp_removals += len(q_rems - gold)

        neg_clean = 0
        neg_fp_methods = 0
        neg_max_fp_single = 0
        neg_fp_breakdown: list[dict[str, Any]] = []
        unf_neg_clean = 0
        for r in neg_rows:
            tid_n = str(r["task_id"])
            p0 = set(r.get("canonical_p0") or [])
            ar = (r.get("arms") or {}).get(a) or {}
            pred = set(ar.get("final_pred") or [])
            unf = set(ar.get("p1_unfiltered_ids") if ar.get("p1_unfiltered_ids") is not None else pred)
            if not pred:
                neg_clean += 1
            else:
                neg_fp_methods += len(pred)
                added_n = len(pred - p0)
                neg_added_fp_methods += added_n
                neg_max_fp_single = max(neg_max_fp_single, len(pred))
                neg_fp_breakdown.append({
                    "task_id": tid_n,
                    "fp_methods": len(pred),
                    "added_fp_methods": added_n,
                })
            if not unf:
                unf_neg_clean += 1
            if not ar.get("has_failure"):
                q_adds_neg = (unf - p0) - (pred - p0)
                blocked_fp_adds_neg += len(q_adds_neg)
        neg_fp_breakdown.sort(key=lambda x: (-x["fp_methods"], x["task_id"]))

        pzg_clean = 0
        pzg_fp_methods = 0
        pzg_added_fp_methods = 0
        pzg_removed_p0_fp = 0
        pzg_tasks_detail: list[dict[str, Any]] = []
        for r in pos_zero_gold_rows:
            tid_z = str(r["task_id"])
            p0_z = set(r.get("canonical_p0") or [])
            ar_z = (r.get("arms") or {}).get(a) or {}
            pred_z = set(ar_z.get("final_pred") or [])
            unf_z = set(ar_z.get("p1_unfiltered_ids") if ar_z.get("p1_unfiltered_ids") is not None else pred_z)
            if not pred_z:
                pzg_clean += 1
            pzg_fp_methods += len(pred_z)
            pzg_added_fp_methods += len(pred_z - p0_z)
            pzg_removed_p0_fp += len(p0_z - pred_z)
            pzg_tasks_detail.append({
                "task_id": tid_z,
                "canonical_p0": sorted(p0_z),
                "final_pred": sorted(pred_z),
                "p1_unfiltered_ids": sorted(unf_z),
                "v_tier": tier_map.get(tid_z, "V0"),
            })
        pzg_audit_by_arm[a] = {
            "clean_empty": pzg_clean,
            "fp_methods": pzg_fp_methods,
            "added_fp_methods": pzg_added_fp_methods,
            "removed_p0_fp_methods": pzg_removed_p0_fp,
            "tasks": pzg_tasks_detail,
        }
        non_canon_el_count = sum(
            len(((r.get("arms") or {}).get(a) or {}).get("non_canonical_edit_locations") or [])
            for r in rows
        )

        n_pos = len(pos_rows)
        n_neg = len(neg_rows)
        macro_f1_val = round(sum(f1s) / n_pos, 6) if n_pos else 0.0
        unf_macro_f1_val = round(sum(unf_f1s) / n_pos, 6) if n_pos else 0.0
        neg_spec = round(neg_clean / n_neg, 6) if n_neg else 0.0
        unf_neg_spec = round(unf_neg_clean / n_neg, 6) if n_neg else 0.0

        arm_summaries[a] = {
            "n_pos": n_pos,
            "n_neg": n_neg,
            "macro_f1": macro_f1_val,
            "macro_precision": round(sum(precs) / n_pos, 6) if n_pos else 0.0,
            "macro_recall": round(sum(recs) / n_pos, 6) if n_pos else 0.0,
            "micro_f1": round(_micro_f1(tp_tot, fp_tot, fn_tot), 6),
            "tp": tp_tot,
            "fp": fp_tot,
            "fn": fn_tot,
            "by_p0_stratum_macro_f1": {
                k: round(sum(v) / len(v), 6) if v else None for k, v in stratum_f1s.items()
            },
            "neg_clean_empty": neg_clean,
            "neg_false_positive_tasks": n_neg - neg_clean,
            "neg_specificity": neg_spec,
            "neg_fp_methods": neg_fp_methods,
            "neg_added_fp_methods": neg_added_fp_methods,
            "neg_max_fp_methods_single_task": neg_max_fp_single,
            "neg_fp_tasks_breakdown": neg_fp_breakdown,
            "pos_zero_gold_clean_empty": pzg_clean,
            "pos_zero_gold_fp_methods": pzg_fp_methods,
            "pos_zero_gold_added_fp_methods": pzg_added_fp_methods,
            # Key Mechanism Metric 1: Protection
            "exact_match_p0_total": exact_p0_total,
            "exact_match_p0_protected": exact_p0_protected,
            "exact_p0_protection_rate": _safe_ratio(exact_p0_protected, exact_p0_total),
            "exact_match_p0_damaged": exact_p0_damaged,
            "exact_match_p0_added_fp_methods": exact_p0_added_fp,
            "exact_match_p0_removed_tp_methods": exact_p0_removed_tp,
            # Key Mechanism Metric 2: AddPrecision
            "add_tp": add_tp,
            "add_fp": add_fp,
            "pos_add_precision": _safe_ratio(add_tp, add_tp + add_fp),
            "all_tasks_add_precision": _safe_ratio(add_tp, add_tp + add_fp + neg_added_fp_methods),
            "all_rows_incl_pos_zero_gold_add_precision": _safe_ratio(
                add_tp, add_tp + add_fp + neg_added_fp_methods + pzg_added_fp_methods
            ),
            "remove_good_fp": rem_good_fp,
            "remove_bad_tp": rem_bad_tp,
            # Key Mechanism Metric 3: EmptyRescue
            "pos_empty_p0_total": pos_empty_p0_total,
            "pos_empty_p0_hits": pos_empty_p0_hits,
            "pos_empty_p0_exact_matches": pos_empty_p0_exact,
            "empty_p0_rescue_rate": _safe_ratio(pos_empty_p0_hits, pos_empty_p0_total),
            # Contract conformance & V0 / Reliability / Cost
            "non_canonical_edit_location_count": non_canon_el_count,
            "v0_pos_count": tiers_pos.get("V0", 0),
            "v0_pos_rate": _safe_ratio(tiers_pos.get("V0", 0), n_pos),
            "failures": failures,
            "execution_failures": exec_failures,
            "parse_failures": parse_failures,
            "fallback_to_p0_count": fallback_count,
            "missing_usage_count": missing_usage,
            "recorded_cost_subtotal_usd": round(recorded_cost, 6),
        }

        gate_net_effect[a] = {
            "unfiltered_macro_f1": unf_macro_f1_val,
            "final_macro_f1": macro_f1_val,
            "delta_gate_macro_f1": round(macro_f1_val - unf_macro_f1_val, 6),
            "delta_gate_significance": macro_contrast_significance(
                gate_diffs_pos, task_ids=pos_tids, n_iter=min(n_iter, 5000)
            ),
            "unfiltered_neg_specificity": unf_neg_spec,
            "final_neg_specificity": neg_spec,
            "delta_gate_neg_specificity": round(neg_spec - unf_neg_spec, 6),
            "blocked_fp_adds_pos": blocked_fp_adds_pos,
            "blocked_fp_adds_neg": blocked_fp_adds_neg,
            "blocked_fp_adds_total": blocked_fp_adds_pos + blocked_fp_adds_neg,
            "blocked_tp_adds": blocked_tp_adds,
            "prevented_tp_removals": prevented_tp_removals,
            "prevented_fp_removals": prevented_fp_removals,
            "quarantine_reasons_add": dict(sorted(q_reasons_add.items())),
            "quarantine_reasons_remove": dict(sorted(q_reasons_rem.items())),
        }

        ver_evidence_audit[a] = {
            "saved_non_truncated_vr_tasks": vr_files_found,
            "decidable_gold_method_count": len(dec_gold),
            "proven_conflict_pairs": {"gold": proven_conf_gold, "non_gold": proven_conf_non_gold},
            "finite_sample_conflict_pairs": {"gold": fin_conf_gold, "non_gold": fin_conf_non_gold},
            "weak_assertion_pairs": {"gold": weak_gold, "non_gold": weak_non_gold},
            "tasks_by_v_tier_pos": {t: tiers_pos.get(t, 0) for t in ("V0", "V1", "V2", "V3", "V4")},
            "tasks_by_v_tier_neg": {t: tiers_neg.get(t, 0) for t in ("V0", "V1", "V2", "V3", "V4")},
            "benefited_pos_prs_vs_native": benefited_vs_native,
            "harmed_pos_prs_vs_native": harmed_vs_native,
            "positive_recommendation_adoption": {
                "adopted": rec_adopt_pos,
                "total": rec_total_pos,
                "rate": _safe_ratio(rec_adopt_pos, rec_total_pos),
            },
            "exclusion_recommendation_adoption": {
                "adopted": rec_exclude_adopted,
                "total": rec_exclude_total,
                "rate": _safe_ratio(rec_exclude_adopted, rec_exclude_total),
            },
        }
        decidable_gold_sets[a] = dec_gold
        v_tier_by_arm_tid[a] = tier_map

    # Cross-arm decidable-gold set diffs & paired decision-change audit
    cross_arm_evidence: dict[str, Any] = {}
    if "D" in decidable_gold_sets and "B" in decidable_gold_sets:
        cross_arm_evidence["decidable_gold_D_minus_B"] = len(decidable_gold_sets["D"] - decidable_gold_sets["B"])
        cross_arm_evidence["decidable_gold_B_minus_D"] = len(decidable_gold_sets["B"] - decidable_gold_sets["D"])
    if "D" in decidable_gold_sets and V532_OPTIONAL_CTRL_ARM in decidable_gold_sets:
        cross_arm_evidence["decidable_gold_D_minus_CTRL"] = len(
            decidable_gold_sets["D"] - decidable_gold_sets[V532_OPTIONAL_CTRL_ARM]
        )
        cross_arm_evidence["decidable_gold_CTRL_minus_D"] = len(
            decidable_gold_sets[V532_OPTIONAL_CTRL_ARM] - decidable_gold_sets["D"]
        )

    def _paired_impact(v_arm: str, s_arm: str) -> dict[str, Any]:
        changed = 0
        wtl_v14 = {"wins": 0, "ties": 0, "losses": 0}
        wtl_v0 = {"wins": 0, "ties": 0, "losses": 0}
        for tid in pos_tids:
            if per_pos_pred[v_arm][tid] != per_pos_pred[s_arm][tid]:
                changed += 1
            d = per_pos_metrics[v_arm][tid]["f1"] - per_pos_metrics[s_arm][tid]["f1"]
            bucket = wtl_v14 if v_tier_by_arm_tid[v_arm].get(tid, "V0") != "V0" else wtl_v0
            if d > 1e-9:
                bucket["wins"] += 1
            elif d < -1e-9:
                bucket["losses"] += 1
            else:
                bucket["ties"] += 1
        return {
            "pos_prs_with_different_final_pred": changed,
            "v1_to_v4_wins_ties_losses": wtl_v14,
            "v0_wins_ties_losses": wtl_v0,
        }

    if "D" in per_pos_metrics and "C" in per_pos_metrics:
        cross_arm_evidence["D_vs_C_decision_impact"] = _paired_impact("D", "C")
    if "B" in per_pos_metrics and "A" in per_pos_metrics:
        cross_arm_evidence["B_vs_A_decision_impact"] = _paired_impact("B", "A")
    if "B" in decidable_gold_sets and V532_OPTIONAL_CTRL_ARM in decidable_gold_sets:
        cross_arm_evidence["decidable_gold_B_minus_CTRL"] = len(
            decidable_gold_sets["B"] - decidable_gold_sets[V532_OPTIONAL_CTRL_ARM]
        )
        cross_arm_evidence["decidable_gold_CTRL_minus_B"] = len(
            decidable_gold_sets[V532_OPTIONAL_CTRL_ARM] - decidable_gold_sets["B"]
        )
    if "B" in per_pos_metrics and V532_OPTIONAL_CTRL_ARM in per_pos_metrics:
        cross_arm_evidence["B_vs_CTRL_decision_impact"] = _paired_impact("B", V532_OPTIONAL_CTRL_ARM)

    # Primary RQs & Holm-adjusted p-values (5-arm 2x2+CTRL or 3-arm selective vs CTRL)
    contrasts: dict[str, dict[str, Any]] = {}
    aux_contrasts: dict[str, dict[str, Any]] = {}
    contrast_family: str | None = None
    micro_rows = [
        {
            a: {
                "tp": per_pos_metrics[a][t]["tp"],
                "fp": per_pos_metrics[a][t]["fp"],
                "fn": per_pos_metrics[a][t]["fn"],
            }
            for a in present_arms
        }
        for t in pos_tids
    ]
    primary_specs: list[tuple[str, dict[str, float], str | None]] = []
    if all(a in per_pos_metrics for a in V532_STAGE2_ARMS):
        contrast_family = "5arm_2x2_plus_ctrl"
        primary_specs = [
            ("RQ1_model_C_minus_A", {"C": 1.0, "A": -1.0}, None),
            ("RQ2_fv_D_minus_C", {"D": 1.0, "C": -1.0}, None),
            ("RQ3_interaction_DC_minus_BA", {"D": 1.0, "C": -1.0, "B": -1.0, "A": 1.0}, None),
        ]
        if V532_OPTIONAL_CTRL_ARM in per_pos_metrics:
            primary_specs.append(("RQ4_rules_B_minus_CTRL", {"B": 1.0, V532_OPTIONAL_CTRL_ARM: -1.0}, None))
            primary_specs.append(("RQ5_full_D_minus_CTRL", {"D": 1.0, V532_OPTIONAL_CTRL_ARM: -1.0}, None))
    elif all(a in per_pos_metrics for a in ("A", "B", V532_OPTIONAL_CTRL_ARM)):
        contrast_family = "3arm_selective_vs_ctrl"
        primary_specs = [
            ("RQ1_protocol_B_minus_CTRL", {"B": 1.0, V532_OPTIONAL_CTRL_ARM: -1.0}, None),
            ("RQ2_fv_B_minus_A", {"B": 1.0, "A": -1.0}, None),
            (
                "RQ3_overall_A_minus_CTRL",
                {"A": 1.0, V532_OPTIONAL_CTRL_ARM: -1.0},
                "overall_system_comparison_jointly_varying_selective_protocol_and_machine_verification",
            ),
        ]

    if primary_specs:
        p_map: dict[str, float] = {}
        for cname, wts, note in primary_specs:
            diffs = [sum(w * per_pos_metrics[a][t]["f1"] for a, w in wts.items()) for t in pos_tids]
            mc = macro_contrast_significance(diffs, task_ids=pos_tids, n_iter=n_iter)
            mc["most_influential_pr"] = _most_influential_single_pr(diffs, pos_tids)
            mic = _micro_bootstrap_contrast(micro_rows, weights=wts, n_iter=min(n_iter, 5000))
            entry: dict[str, Any] = {"macro_f1": mc, "micro_f1_reaggregated": mic}
            if note:
                entry["note"] = note
            contrasts[cname] = entry
            p_map[cname] = mc["paired_sign_flip_p_two_sided"]
        adj = holm_bonferroni_adjust(p_map)
        for cname, ap in adj.items():
            contrasts[cname]["macro_f1"]["p_holm"] = ap

    if contrast_family == "5arm_2x2_plus_ctrl":
        for cname, wts in (
            ("D_minus_B", {"D": 1.0, "B": -1.0}),
            ("B_minus_A", {"B": 1.0, "A": -1.0}),
        ):
            diffs = [sum(w * per_pos_metrics[a][t]["f1"] for a, w in wts.items()) for t in pos_tids]
            mc_aux = macro_contrast_significance(diffs, task_ids=pos_tids, n_iter=n_iter)
            mc_aux["most_influential_pr"] = _most_influential_single_pr(diffs, pos_tids)
            aux_contrasts[cname] = {
                "macro_f1": mc_aux,
                "micro_f1_reaggregated": _micro_bootstrap_contrast(micro_rows, weights=wts, n_iter=min(n_iter, 5000)),
            }

    # Historical Phase 3 F1_plus parity comparison
    hist_parity: dict[str, Any] = {}
    if hist_f1p_by_tid:
        common_pos = [t for t in pos_tids if t in hist_f1p_by_tid]
        hist_f1_map = {
            t: compute_method_set_metrics(set(hist_f1p_by_tid[t].get("final_pred") or []), gold_by_tid[t])["f1"]
            for t in common_pos
        }
        hist_parity["n_pos_common"] = len(common_pos)
        hist_parity["historical_F1_plus_macro_f1"] = (
            round(sum(hist_f1_map.values()) / len(common_pos), 6) if common_pos else None
        )
        for arm_cmp, key_nm in (
            (V532_OPTIONAL_CTRL_ARM, "CTRL_minus_hist_F1_plus"),
            ("B", "B_minus_hist_F1_plus"),
            ("D", "D_minus_hist_F1_plus"),
        ):
            if arm_cmp in per_pos_metrics and common_pos:
                diffs_h = [per_pos_metrics[arm_cmp][t]["f1"] - hist_f1_map[t] for t in common_pos]
                hist_parity[key_nm] = macro_contrast_significance(diffs_h, task_ids=common_pos, n_iter=n_iter)

    pzg_audit = {
        "n_pos_zero_gold": len(pos_zero_gold_rows),
        "task_ids": [str(r["task_id"]) for r in pos_zero_gold_rows],
        "native": {"clean_empty": pzg_native_clean, "fp_methods": pzg_native_fp},
        "by_arm": pzg_audit_by_arm,
    }
    total_recorded_cost = round(sum(s["recorded_cost_subtotal_usd"] for s in arm_summaries.values()), 6)
    total_missing_usage = sum(s["missing_usage_count"] for s in arm_summaries.values())
    report = {
        "schema": "v532-stage2-5arm-score-v2",
        "scored_at": now_utc(),
        "runs_jsonl": str(runs_jsonl),
        "n_tasks_total": len(rows),
        "n_pos": len(pos_rows),
        "n_pos_zero_gold": len(pos_zero_gold_rows),
        "n_neg": len(neg_rows),
        "arms_present": present_arms,
        "contrast_family": contrast_family,
        "total_missing_usage_count": total_missing_usage,
        "recorded_cost_subtotal_usd": total_recorded_cost,
        "native_baseline": native_summary,
        "arms": arm_summaries,
        "contrasts": contrasts,
        "aux_contrasts": aux_contrasts,
        "gate_net_effect": gate_net_effect,
        "verification_evidence_audit": ver_evidence_audit,
        "cross_arm_evidence_audit": cross_arm_evidence,
        "positive_partition_zero_gold_audit": pzg_audit,
        "historical_phase3_parity": hist_parity,
    }
    if output_json is not None:
        write_json(output_json, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runs-jsonl", type=Path, required=True)
    parser.add_argument("--host-labels", type=Path, required=True)
    parser.add_argument("--seals-jsonl", type=Path, default=None)
    parser.add_argument("--historical-phase3-jsonl", type=Path, default=None)
    parser.add_argument("--output-json", type=Path, default=None)
    args = parser.parse_args()
    rep = score_v532_stage2_runs(
        runs_jsonl=args.runs_jsonl,
        host_labels_path=args.host_labels,
        seals_jsonl=args.seals_jsonl,
        historical_phase3_jsonl=args.historical_phase3_jsonl,
        output_json=args.output_json,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
