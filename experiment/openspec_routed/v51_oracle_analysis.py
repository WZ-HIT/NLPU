"""Host-only P6 offline coverage, 6-layer funnel, and 5-Oracle analysis for v5.1.

Strictly host-side: reads audited P5 `locations-relations-v1` materials, Stage-1 sealed
records, whitelisted training labels, and historical Stage-1 visibility reviews.
Never writes back to prompts, plans, rankings, or triggers.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json

LAYERS: tuple[str, ...] = ("C", "D", "K", "V", "E", "T", "E_and_T")
ORACLE_OPS: tuple[str, ...] = ("Add", "Remove", "Joint", "First-hit", "Swap")
LARGE_SCRAPY_PRS: tuple[str, ...] = (
    "scrapy__scrapy__pr7808",
    "scrapy__scrapy__pr7968",
    "scrapy__scrapy__pr7566",
)
FACT_CATEGORIES: tuple[str, ...] = (
    "01_CALL_ARGS",
    "02_RESULT_ASSERTION",
    "03_BOUNDARY_INPUT",
    "04_BYPASS_ENV_GUARD",
    "MOCK_INTERCEPTION",
    "CONTRASTIVE_PAIR",
)


def compute_five_oracles(
    p: set[str],
    g: set[str],
    ordered_b: list[str],
) -> dict[str, set[str]]:
    """Exact 5-Oracle definitions per Blueprint Section 5.3.

    `ordered_b` must be deduplicated in the layer's deterministic candidate order.
    """
    if len(ordered_b) != len(set(ordered_b)):
        raise ValueError("ordered_b contains duplicate candidate IDs")
    u = [x for x in ordered_b if x in (g - p)]
    w = [x for x in ordered_b if x in (p - g)]
    return {
        "Add": p | set(u),
        "Remove": p - set(w),
        "Joint": (p - set(w)) | set(u),
        "First-hit": set(u[:1]) if (not p and u) else set(p),
        "Swap": ((p - {w[0]}) | {u[0]}) if (u and w) else set(p),
    }


def compute_five_oracles_count_formula(
    p: set[str],
    g: set[str],
    ordered_b: list[str],
) -> dict[str, tuple[int, int, int, float]]:
    """Independent closed-form count-based computation of `(tp, fp, fn, f1)` for dual-path cross-check."""
    tp0 = len(p & g)
    fp0 = len(p - g)
    fn0 = len(g - p)
    u_cnt = sum(1 for x in ordered_b if x in (g - p))
    w_cnt = sum(1 for x in ordered_b if x in (p - g))

    def _f1(tp: int, fp: int, fn: int) -> float:
        denom = 2 * tp + fp + fn
        return (2.0 * tp / denom) if denom > 0 else 0.0

    # Add
    tp_add, fp_add, fn_add = tp0 + u_cnt, fp0, fn0 - u_cnt
    # Remove
    tp_rem, fp_rem, fn_rem = tp0, fp0 - w_cnt, fn0
    # Joint
    tp_j, fp_j, fn_j = tp0 + u_cnt, fp0 - w_cnt, fn0 - u_cnt
    # First-hit
    if len(p) == 0 and u_cnt > 0:
        tp_fh, fp_fh, fn_fh = tp0 + 1, fp0, fn0 - 1
    else:
        tp_fh, fp_fh, fn_fh = tp0, fp0, fn0
    # Swap (1-for-1 when u_cnt > 0 and w_cnt > 0)
    if u_cnt > 0 and w_cnt > 0:
        tp_sw, fp_sw, fn_sw = tp0 + 1, fp0 - 1, fn0 - 1
    else:
        tp_sw, fp_sw, fn_sw = tp0, fp0, fn0

    return {
        "Add": (tp_add, fp_add, fn_add, _f1(tp_add, fp_add, fn_add)),
        "Remove": (tp_rem, fp_rem, fn_rem, _f1(tp_rem, fp_rem, fn_rem)),
        "Joint": (tp_j, fp_j, fn_j, _f1(tp_j, fp_j, fn_j)),
        "First-hit": (tp_fh, fp_fh, fn_fh, _f1(tp_fh, fp_fh, fn_fh)),
        "Swap": (tp_sw, fp_sw, fn_sw, _f1(tp_sw, fp_sw, fn_sw)),
    }


def _set_metrics(pred: set[str], gold: set[str]) -> tuple[int, int, int, float]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    denom = 2 * tp + fp + fn
    f1 = (2.0 * tp / denom) if denom > 0 else 0.0
    return tp, fp, fn, f1


def _run_blueprint_hand_checks() -> dict[str, Any]:
    """Run exact Blueprint Section 5.3 Fraction hand-check through actual `compute_five_oracles`."""
    def _frac_f1(p: set[str], g: set[str]) -> Fraction:
        return Fraction(2 * len(p & g), len(p) + len(g))

    p, g = set("ab"), set("acd")
    res = compute_five_oracles(p, g, ["b", "c"])
    assert _frac_f1(p, g) == Fraction(2, 5)
    assert [_frac_f1(res[op], g) for op in ORACLE_OPS] == [
        Fraction(2, 3),
        Fraction(1, 2),
        Fraction(4, 5),
        Fraction(2, 5),
        Fraction(4, 5),
    ]
    assert all(v == p for v in compute_five_oracles(p, g, []).values())
    assert compute_five_oracles(set(), g, ["d", "c"])["First-hit"] == {"d"}
    assert compute_five_oracles({"b"}, set(), ["b"])["Remove"] == set()
    assert all(v == g for v in compute_five_oracles(g, g, ["a", "b", "c"]).values())
    return {"passed": True, "cases_checked": 5}


def _extract_prompt_locations_ids(materials_dir: Path, item: dict[str, Any], arm: str) -> list[str]:
    """Independently re-read `prompt.txt` for `arm` (`L` or `S`) and return its ordered location IDs."""
    tid = item["task_id"]
    off = (item.get("evidence_offsets_by_arm") or {}).get(arm) or {}
    js, je = off.get("json_start_byte"), off.get("json_end_byte")
    if js is None or je is None:
        return []
    pf = materials_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
    raw = pf.read_bytes()
    payload = json.loads(raw[int(js):int(je)].decode("utf-8"))
    return [f"{x['path']}::{x['qualified_name']}" for x in payload.get("locations", [])]


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    if len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    return task_id


def _classify_p0_slice(p: set[str], g: set[str], dataset: str) -> str:
    if dataset == "train_neg40":
        return "negative_40"
    if len(g) == 0:
        return "zero_target_train157"
    if len(p) == 0:
        return "empty_p0"
    tp = len(p & g)
    fp = len(p - g)
    fn = len(g - p)
    if tp == 0:
        return "nonempty_all_wrong"
    if fn == 0 and fp == 0:
        return "exact_match"
    if fn == 0 and fp > 0:
        return "full_recall_with_fp"
    return "partial_hit"


def _load_visibility_map(review_dir: Path | None, model: str) -> dict[tuple[str, str], str]:
    if review_dir is None:
        return {}
    csv_f = review_dir / f"native-method-review-{model}.csv"
    if not csv_f.is_file():
        return {}
    out: dict[tuple[str, str], str] = {}
    with csv_f.open("r", encoding="utf-8-sig", newline="") as fh:
        for row in csv.DictReader(fh):
            tid = (row.get("task_id") or "").strip()
            mid = (row.get("test_id") or "").strip()
            vis = (row.get("agent_output_visibility") or "").strip()
            if tid and mid:
                out[(tid, mid)] = vis or "UNKNOWN"
    return out


def _aggregate_oracle_subset(
    task_records: list[dict[str, Any]],
    *,
    layer: str,
    op: str,
) -> dict[str, Any]:
    """Aggregate TP/FP/FN, Macro F1, Micro F1/P/R, and PR recovery counts over a list of positive task records."""
    n = len(task_records)
    if n == 0:
        return {"task_count": 0}
    tp_base = sum(r["base_tp"] for r in task_records)
    fp_base = sum(r["base_fp"] for r in task_records)
    fn_base = sum(r["base_fn"] for r in task_records)
    base_macro_f1 = sum(r["base_f1"] for r in task_records) / n

    tp_new = 0
    fp_new = 0
    fn_new = 0
    f1_sum = 0.0
    benefited_prs = 0
    empty_recovered = 0
    for r in task_records:
        o = r["oracles"][layer][op]
        tp_new += o["tp"]
        fp_new += o["fp"]
        fn_new += o["fn"]
        f1_sum += o["f1"]
        if o["f1"] > r["base_f1"] + 1e-12:
            benefited_prs += 1
        if r["base_p_len"] == 0 and o["tp"] > 0:
            empty_recovered += 1

    new_macro_f1 = f1_sum / n
    micro_p = tp_new / (tp_new + fp_new) if (tp_new + fp_new) > 0 else 0.0
    micro_r = tp_new / (tp_new + fn_new) if (tp_new + fn_new) > 0 else 0.0
    micro_f1 = (2 * tp_new) / (2 * tp_new + fp_new + fn_new) if (2 * tp_new + fp_new + fn_new) > 0 else 0.0
    base_micro_f1 = (2 * tp_base) / (2 * tp_base + fp_base + fn_base) if (2 * tp_base + fp_base + fn_base) > 0 else 0.0

    return {
        "task_count": n,
        "gold_total": tp_base + fn_base,
        "base_tp": tp_base,
        "base_fp": fp_base,
        "base_fn": fn_base,
        "tp": tp_new,
        "fp": fp_new,
        "fn": fn_new,
        "net_added_tp": tp_new - tp_base,
        "net_removed_fp": fp_base - fp_new,
        "benefited_prs": benefited_prs,
        "empty_p0_recovered_prs": empty_recovered,
        "base_macro_f1": base_macro_f1,
        "macro_f1": new_macro_f1,
        "macro_f1_gain_pp": (new_macro_f1 - base_macro_f1) * 100.0,
        "base_micro_f1": base_micro_f1,
        "micro_f1": micro_f1,
        "micro_f1_gain_pp": (micro_f1 - base_micro_f1) * 100.0,
        "micro_precision": micro_p,
        "micro_recall": micro_r,
    }


def run_oracle_analysis(
    *,
    batch_root: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    review_dir: Path | None,
    output_dir: Path,
) -> dict[str, Any]:
    """Execute full P6 dual-model offline analysis and write all 6 required output files."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    checks: dict[str, Any] = {
        "schema": "v51-p6-checks-v1",
        "checked_at": now_utc(),
        "hand_checks": _run_blueprint_hand_checks(),
        "input_fingerprints": {},
        "ls_prompt_v_parity": {},
        "inclusion_anomalies": [],
        "dual_path_max_abs_diff": 0.0,
        "invariant_failures": [],
        "reconciliation": {},
    }

    methods_rows: list[dict[str, Any]] = []
    coverage_rows: list[dict[str, Any]] = []
    oracle_task_rows: list[dict[str, Any]] = []

    model_summaries: dict[str, Any] = {}
    per_model_pos_records: dict[str, list[dict[str, Any]]] = {}
    per_model_seals: dict[str, dict[str, dict[str, Any]]] = {}

    for model in models:
        m_batch = batch_root / model
        m_s1 = stage1_root / model
        plan_path = m_batch / "materials/paired-plan.json"
        seals_path = m_s1 / "native-train-seals.jsonl"
        trace_dir = m_batch / "host/trace"

        plan = read_json(plan_path)
        checks["input_fingerprints"][model] = {
            "paired_plan_sha256": sha256_file(plan_path),
            "seals_sha256": sha256_file(seals_path),
            "plan_schema": plan.get("schema"),
            "evidence_mode": plan.get("evidence_mode"),
            "plan_task_count": plan.get("task_count"),
        }

        # Load whitelist of all 197 tasks from Stage-1 plan files
        seals_by_tid: dict[str, dict[str, Any]] = {}
        for ln in seals_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                seals_by_tid[r["task_id"]] = r
        per_model_seals[model] = seals_by_tid

        whitelist_split: dict[str, str] = {}
        for sub, split_name in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            for tgt in read_json(pf).get("targets") or []:
                tid = tgt["task_id"]
                if tid in whitelist_split:
                    raise ValueError(f"Duplicate task_id {tid} across Stage-1 plans for {model}")
                whitelist_split[tid] = split_name

        # Strict whitelist label extraction: Train-157 MUST have explicit key in train_labels
        golds_by_tid: dict[str, set[str]] = {}
        for tid, split_name in whitelist_split.items():
            if split_name == "train_pos157":
                if tid not in all_labels:
                    raise KeyError(f"Missing required Train-157 label key: {tid}")
                lv = all_labels[tid]
                golds_by_tid[tid] = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            else:
                golds_by_tid[tid] = set()

        plan_items_by_tid = {it["task_id"]: it for it in (plan.get("items") or [])}

        # Load trace files (candidates.jsonl, facts.jsonl)
        cands_by_tid: dict[str, list[dict[str, Any]]] = defaultdict(list)
        cand_trace_f = trace_dir / "candidates.jsonl"
        if cand_trace_f.is_file():
            for ln in cand_trace_f.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rec = json.loads(ln)
                    cands_by_tid[rec["task_id"]].append(rec)

        facts_by_tid_test: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        fact_trace_f = trace_dir / "facts.jsonl"
        if fact_trace_f.is_file():
            for ln in fact_trace_f.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rec = json.loads(ln)
                    facts_by_tid_test[(rec["task_id"], rec["test_id"])].append(rec)

        vis_map = _load_visibility_map(review_dir, model)

        # Verify L vs S reconstructed V parity on every sealed task in plan
        ls_v_mismatches = 0
        for tid, it in plan_items_by_tid.items():
            lv = _extract_prompt_locations_ids(m_batch / "materials", it, "L")
            sv = _extract_prompt_locations_ids(m_batch / "materials", it, "S")
            if lv != sv or lv != list(it.get("displayed_candidate_ids") or []):
                ls_v_mismatches += 1
                checks["invariant_failures"].append(f"{model}:{tid}: L/S prompt V mismatch")
        checks["ls_prompt_v_parity"][model] = {
            "tasks_checked": len(plan_items_by_tid),
            "mismatches": ls_v_mismatches,
        }

        pos_records: list[dict[str, Any]] = []
        zero_target_records: list[dict[str, Any]] = []
        neg_records: list[dict[str, Any]] = []

        # Per-layer coverage accumulators (positive 156, negative 40)
        layer_cov_pos: dict[str, Counter[str]] = {ly: Counter() for ly in LAYERS}
        layer_cov_neg: dict[str, Counter[str]] = {ly: Counter() for ly in LAYERS}
        layer_cov_pos_extra_resolved = Counter()
        cat_cov: dict[str, Counter[str]] = {c: Counter() for c in FACT_CATEGORIES}
        fn_vis_by_layer: dict[str, Counter[str]] = {ly: Counter() for ly in ("ALL_FN", *LAYERS)}

        for tid in sorted(whitelist_split.keys()):
            split_name = whitelist_split[tid]
            seal = seals_by_tid[tid]
            is_sealed = bool(seal.get("sealed"))
            p_set = set(seal.get("canonical_p0") or []) if is_sealed else set()
            g_set = golds_by_tid[tid]
            p_slice = _classify_p0_slice(p_set, g_set, split_name)
            repo_name = _task_repo(tid)

            # Build ordered layer sets B_C, B_D, B_K, B_V, B_E, B_T, B_E_and_T
            if not is_sealed or tid not in plan_items_by_tid:
                ordered_by_layer = {ly: [] for ly in LAYERS}
                is_triggered = False
                pre_triggered = False
                no_relation = True
                cand_rows_map: dict[str, dict[str, Any]] = {}
            else:
                it = plan_items_by_tid[tid]
                c_rows = cands_by_tid.get(tid) or []
                cand_rows_map = {r["test_id"]: r for r in c_rows}

                b_c = [
                    r["test_id"]
                    for r in sorted((x for x in c_rows if x.get("pool_rank") is not None), key=lambda x: x["pool_rank"])
                ]
                b_d = [
                    r["test_id"]
                    for r in sorted((x for x in c_rows if x.get("deep_rank") is not None), key=lambda x: x["deep_rank"])
                ]
                b_k = b_d[:6]
                b_v = list(it.get("displayed_candidate_ids") or [])
                b_e = [cid for cid in b_v if (cand_rows_map.get(cid) or {}).get("has_rendered_relations")]
                is_triggered = bool((it.get("trigger_decision") or {}).get("should_trigger"))
                pre_triggered = bool((it.get("pre_display_trigger") or {}).get("should_trigger"))
                no_relation = bool(it.get("no_relation"))
                b_t = list(b_v) if is_triggered else []
                b_et = list(b_e) if is_triggered else []

                ordered_by_layer = {
                    "C": list(dict.fromkeys(b_c)),
                    "D": list(dict.fromkeys(b_d)),
                    "K": list(dict.fromkeys(b_k)),
                    "V": list(dict.fromkeys(b_v)),
                    "E": list(dict.fromkeys(b_e)),
                    "T": list(dict.fromkeys(b_t)),
                    "E_and_T": list(dict.fromkeys(b_et)),
                }

                # Check inclusion V ⊆ K ⊆ D ⊆ C
                s_c, s_d, s_k, s_v = (set(ordered_by_layer[k]) for k in ("C", "D", "K", "V"))
                for sub_name, sup_name, sub_s, sup_s in (
                    ("D", "C", s_d, s_c),
                    ("K", "D", s_k, s_d),
                    ("V", "K", s_v, s_k),
                ):
                    diff = sorted(sub_s - sup_s)
                    if diff:
                        checks["inclusion_anomalies"].append({
                            "model": model,
                            "task_id": tid,
                            "relation": f"{sub_name} not subset of {sup_name}",
                            "diff": diff,
                        })

            base_tp, base_fp, base_fn, base_f1 = _set_metrics(p_set, g_set)

            # Compute 5 Oracles on all 7 layers + dual-path cross-check
            oracles_out: dict[str, dict[str, Any]] = {}
            for ly in LAYERS:
                ord_b = ordered_by_layer[ly]
                set_res = compute_five_oracles(p_set, g_set, ord_b)
                cnt_res = compute_five_oracles_count_formula(p_set, g_set, ord_b)
                oracles_out[ly] = {}
                for op in ORACLE_OPS:
                    p1 = set_res[op]
                    tp1, fp1, fn1, f1_1 = _set_metrics(p1, g_set)
                    tp2, fp2, fn2, f1_2 = cnt_res[op]
                    diff_f1 = abs(f1_1 - f1_2)
                    checks["dual_path_max_abs_diff"] = max(checks["dual_path_max_abs_diff"], diff_f1)
                    if (tp1, fp1, fn1) != (tp2, fp2, fn2) or diff_f1 > 1e-10:
                        checks["invariant_failures"].append(
                            f"{model}:{tid}:{ly}:{op} dual-path mismatch: set={(tp1,fp1,fn1,f1_1)} vs cnt={(tp2,fp2,fn2,f1_2)}"
                        )
                    # Check invariants
                    if tp1 + fn1 != len(g_set) or tp1 + fp1 != len(p1):
                        checks["invariant_failures"].append(f"{model}:{tid}:{ly}:{op} conservation failure")
                    if op == "Joint" and (tp1 < base_tp or fp1 > base_fp):
                        checks["invariant_failures"].append(f"{model}:{tid}:{ly}:Joint worsened TP or FP")
                    if ly in ("T", "E_and_T") and not is_triggered and p1 != p_set:
                        checks["invariant_failures"].append(f"{model}:{tid}:{ly}:{op} modified un-triggered task")

                    oracles_out[ly][op] = {
                        "tp": tp1,
                        "fp": fp1,
                        "fn": fn1,
                        "f1": f1_1,
                        "added": sorted(p1 - p_set),
                        "removed": sorted(p_set - p1),
                    }
                    oracle_task_rows.append({
                        "model": model,
                        "task_id": tid,
                        "dataset": split_name,
                        "repo": repo_name,
                        "sealed": is_sealed,
                        "p0_slice": p_slice,
                        "layer": ly,
                        "operation": op,
                        "base_tp": base_tp,
                        "base_fp": base_fp,
                        "base_fn": base_fn,
                        "base_f1": round(base_f1, 6),
                        "tp": tp1,
                        "fp": fp1,
                        "fn": fn1,
                        "f1": round(f1_1, 6),
                        "added_count": len(p1 - p_set),
                        "removed_count": len(p_set - p1),
                    })

                if len(g_set) > 0:
                    j_f1 = oracles_out[ly]["Joint"]["f1"]
                    if j_f1 + 1e-12 < oracles_out[ly]["Add"]["f1"] or j_f1 + 1e-12 < oracles_out[ly]["Remove"]["f1"]:
                        checks["invariant_failures"].append(f"{model}:{tid}:{ly} Joint F1 < Add/Remove")

            if len(g_set) > 0:
                if oracles_out["T"]["Joint"]["f1"] > oracles_out["V"]["Joint"]["f1"] + 1e-12:
                    checks["invariant_failures"].append(f"{model}:{tid} T Joint F1 > V Joint F1")

            # Sensitivity: all P0 removable on triggered tasks T (distinct from standard Joint)
            if is_triggered and is_sealed:
                u_t = set(ordered_by_layer["T"]) & (g_set - p_set)
                p1_all_rem = (p_set & g_set) | u_t
                tp_ar, fp_ar, fn_ar, f1_ar = _set_metrics(p1_all_rem, g_set)
            else:
                tp_ar, fp_ar, fn_ar, f1_ar = base_tp, base_fp, base_fn, base_f1

            # Coverage & cross-validation metrics
            tp_set = p_set & g_set
            fp_set = p_set - g_set
            fn_set = g_set - p_set

            if len(g_set) > 0:
                for fn_id in fn_set:
                    vis_lbl = vis_map.get((tid, fn_id), "UNSEALED" if not is_sealed else "UNKNOWN")
                    fn_vis_by_layer["ALL_FN"][vis_lbl] += 1
                for ly in LAYERS:
                    b_set = set(ordered_by_layer[ly])
                    cov_fn = fn_set & b_set
                    cov_fp = fp_set & b_set
                    cov_tp = tp_set & b_set
                    distractors = b_set - (p_set | g_set)
                    layer_cov_pos[ly]["fn_methods"] += len(cov_fn)
                    layer_cov_pos[ly]["fp_methods"] += len(cov_fp)
                    layer_cov_pos[ly]["tp_methods"] += len(cov_tp)
                    layer_cov_pos[ly]["distractor_methods"] += len(distractors)
                    layer_cov_pos[ly]["fn_prs"] += int(len(cov_fn) > 0)
                    layer_cov_pos[ly]["fp_prs"] += int(len(cov_fp) > 0)
                    layer_cov_pos[ly]["tp_prs"] += int(len(cov_tp) > 0)
                    layer_cov_pos[ly]["both_fp_fn_prs"] += int(len(cov_fn) > 0 and len(cov_fp) > 0)
                    for fn_id in cov_fn:
                        vis_lbl = vis_map.get((tid, fn_id), "UNKNOWN")
                        fn_vis_by_layer[ly][vis_lbl] += 1

                # E_resolved subset
                for cid in ordered_by_layer["E"]:
                    f_list = [f for f in facts_by_tid_test.get((tid, cid), []) if f.get("rendered")]
                    has_res = any(f.get("resolution") == "resolved" for f in f_list)
                    if has_res:
                        if cid in fn_set:
                            layer_cov_pos_extra_resolved["fn_methods"] += 1
                        elif cid in fp_set:
                            layer_cov_pos_extra_resolved["fp_methods"] += 1
                        elif cid in tp_set:
                            layer_cov_pos_extra_resolved["tp_methods"] += 1

                # Per-category coverage on V/E
                for cid in ordered_by_layer["V"]:
                    rendered_cats = {
                        f["category"] for f in facts_by_tid_test.get((tid, cid), []) if f.get("rendered")
                    }
                    for cat in rendered_cats:
                        if cat not in cat_cov:
                            continue
                        if cid in fn_set:
                            cat_cov[cat]["fn_methods"] += 1
                        elif cid in fp_set:
                            cat_cov[cat]["fp_methods"] += 1
                        elif cid in tp_set:
                            cat_cov[cat]["tp_methods"] += 1
            elif split_name == "train_neg40":
                for ly in LAYERS:
                    b_set = set(ordered_by_layer[ly])
                    layer_cov_neg[ly]["fp_methods"] += len(fp_set & b_set)
                    layer_cov_neg[ly]["distractor_methods"] += len(b_set - p_set)
                    layer_cov_neg[ly]["exposed_prs"] += int(len(b_set) > 0)
                    if len(p_set) == 0:
                        layer_cov_neg[ly]["empty_correct_distractor_methods"] += len(b_set)
                for cid in ordered_by_layer["V"]:
                    rendered_cats = {
                        f["category"] for f in facts_by_tid_test.get((tid, cid), []) if f.get("rendered")
                    }
                    for cat in rendered_cats:
                        if cat in cat_cov:
                            cat_cov[cat]["neg40_exposed_methods"] += 1

            # Build method-level rows (union of G, P, and C)
            layer_sets = {ly: set(ordered_by_layer[ly]) for ly in LAYERS}
            union_mids = sorted(g_set | p_set | layer_sets["C"])
            for mid in union_mids:
                if mid in tp_set:
                    role = "TP"
                elif mid in fp_set:
                    role = "FP"
                elif mid in fn_set:
                    role = "FN"
                else:
                    role = "EXTRA_CANDIDATE"
                cr = cand_rows_map.get(mid) or {}
                f_list = facts_by_tid_test.get((tid, mid), [])
                rend_f = [f for f in f_list if f.get("rendered")]
                first_drop = cr.get("drop_reason")
                if mid not in layer_sets["C"]:
                    first_drop = "not_in_C" if is_sealed else "unsealed_stage1"
                elif mid not in layer_sets["D"]:
                    first_drop = "dropped_before_D"
                elif mid not in layer_sets["K"]:
                    first_drop = "ranked_below_K6"
                elif mid not in layer_sets["V"]:
                    first_drop = cr.get("drop_reason") or "ranked_below_V4"
                elif not rend_f:
                    first_drop = "no_rendered_relation_in_S"
                elif not is_triggered:
                    first_drop = "not_triggered_T"
                else:
                    first_drop = "delivered_in_E_and_T"

                methods_rows.append({
                    "model": model,
                    "task_id": tid,
                    "dataset": split_name,
                    "repo": repo_name,
                    "sealed": is_sealed,
                    "test_id": mid,
                    "role": role,
                    "stage1_visibility": vis_map.get((tid, mid), "UNSEALED" if not is_sealed else "UNKNOWN"),
                    "pool_rank": cr.get("pool_rank"),
                    "deep_rank": cr.get("deep_rank"),
                    "display_rank": cr.get("display_rank"),
                    "in_C": mid in layer_sets["C"],
                    "in_D": mid in layer_sets["D"],
                    "in_K": mid in layer_sets["K"],
                    "in_V": mid in layer_sets["V"],
                    "in_E": mid in layer_sets["E"],
                    "in_T": mid in layer_sets["T"],
                    "in_E_and_T": mid in layer_sets["E_and_T"],
                    "rendered_categories": ",".join(sorted({f["category"] for f in rend_f})),
                    "has_resolved_relation": any(f.get("resolution") == "resolved" for f in rend_f),
                    "task_triggered": is_triggered,
                    "first_loss_reason": first_drop,
                })

            # Same-file vs cross-file Swap diagnosis on V and T
            v_fp = [x for x in ordered_by_layer["V"] if x in fp_set]
            v_fn = [x for x in ordered_by_layer["V"] if x in fn_set]
            v_swap_same_file = bool(
                v_fp and v_fn and ({x.split("::", 1)[0] for x in v_fp} & {x.split("::", 1)[0] for x in v_fn})
            )

            t_rec = {
                "task_id": tid,
                "dataset": split_name,
                "repo": repo_name,
                "sealed": is_sealed,
                "p0_slice": p_slice,
                "base_p_len": len(p_set),
                "gold_len": len(g_set),
                "base_tp": base_tp,
                "base_fp": base_fp,
                "base_fn": base_fn,
                "base_f1": base_f1,
                "pre_triggered": pre_triggered,
                "triggered": is_triggered,
                "no_relation": no_relation,
                "v_count": len(ordered_by_layer["V"]),
                "v_swap_eligible": bool(v_fp and v_fn),
                "v_swap_same_file": v_swap_same_file,
                "oracles": oracles_out,
                "all_p0_removable_T": {"tp": tp_ar, "fp": fp_ar, "fn": fn_ar, "f1": f1_ar},
            }
            if split_name == "train_neg40":
                neg_records.append(t_rec)
            elif len(g_set) == 0:
                zero_target_records.append(t_rec)
            else:
                pos_records.append(t_rec)

        per_model_pos_records[model] = pos_records

        # Build coverage.csv rows for this model
        pos_total_fn = sum(r["base_fn"] for r in pos_records)
        pos_total_fp = sum(r["base_fp"] for r in pos_records)
        pos_total_tp = sum(r["base_tp"] for r in pos_records)
        pos_fn_prs_denom = sum(1 for r in pos_records if r["base_fn"] > 0)
        pos_fp_prs_denom = sum(1 for r in pos_records if r["base_fp"] > 0)
        pos_tp_prs_denom = sum(1 for r in pos_records if r["base_tp"] > 0)

        for ly in LAYERS:
            c_pos = layer_cov_pos[ly]
            for metric_lbl, m_denom, m_cov, pr_denom, pr_cov in (
                ("FN", pos_total_fn, c_pos["fn_methods"], pos_fn_prs_denom, c_pos["fn_prs"]),
                ("FP", pos_total_fp, c_pos["fp_methods"], pos_fp_prs_denom, c_pos["fp_prs"]),
                ("TP", pos_total_tp, c_pos["tp_methods"], pos_tp_prs_denom, c_pos["tp_prs"]),
            ):
                coverage_rows.append({
                    "model": model,
                    "split": "positive_156",
                    "layer": ly,
                    "target_role": metric_lbl,
                    "method_denom": m_denom,
                    "method_covered": m_cov,
                    "method_rate_pct": round(100.0 * m_cov / m_denom, 2) if m_denom else 0.0,
                    "pr_denom": pr_denom,
                    "pr_covered": pr_cov,
                    "pr_rate_pct": round(100.0 * pr_cov / pr_denom, 2) if pr_denom else 0.0,
                    "extra_distractors": c_pos["distractor_methods"],
                })

        # Compute full 156, sealed-only, excl-3-Scrapy-PRs, and Leave-One-Repo-Out sensitivity
        sealed_pos = [r for r in pos_records if r["sealed"]]
        excl_scrapy3 = [r for r in pos_records if r["task_id"] not in LARGE_SCRAPY_PRS]
        only_scrapy3 = [r for r in pos_records if r["task_id"] in LARGE_SCRAPY_PRS]

        repos = sorted({r["repo"] for r in pos_records})
        loro_v_joint_pp: dict[str, float] = {}
        loro_t_joint_pp: dict[str, float] = {}
        by_repo_summary: dict[str, Any] = {}
        for rp in repos:
            rp_sub = [r for r in pos_records if r["repo"] == rp]
            without_rp = [r for r in pos_records if r["repo"] != rp]
            if without_rp:
                loro_v_joint_pp[rp] = round(_aggregate_oracle_subset(without_rp, layer="V", op="Joint")["macro_f1_gain_pp"], 4)
                loro_t_joint_pp[rp] = round(_aggregate_oracle_subset(without_rp, layer="T", op="Joint")["macro_f1_gain_pp"], 4)
            by_repo_summary[rp] = {
                "pos_tasks": len(rp_sub),
                "base_macro_f1": round(sum(r["base_f1"] for r in rp_sub) / max(1, len(rp_sub)), 4),
                "V_Joint_gain_pp": round(_aggregate_oracle_subset(rp_sub, layer="V", op="Joint")["macro_f1_gain_pp"], 2),
                "T_Joint_gain_pp": round(_aggregate_oracle_subset(rp_sub, layer="T", op="Joint")["macro_f1_gain_pp"], 2),
            }

        # All-P0-removable sensitivity on T (positive 156)
        base_macro_156 = sum(r["base_f1"] for r in pos_records) / len(pos_records)
        all_rem_macro_156 = sum(r["all_p0_removable_T"]["f1"] for r in pos_records) / len(pos_records)

        # Negative-40 and exact-match exposure
        neg_empty_correct = sum(1 for r in neg_records if r["base_p_len"] == 0)
        neg_fp_methods = sum(r["base_fp"] for r in neg_records)
        neg_empty_triggered = sum(1 for r in neg_records if r["base_p_len"] == 0 and r["triggered"])
        exact_match_pos = [r for r in pos_records if r["p0_slice"] == "exact_match"]
        exact_match_triggered = sum(1 for r in exact_match_pos if r["triggered"])
        empty_sealed_pos = [r for r in sealed_pos if r["base_p_len"] == 0]

        # Reconciliation entry
        checks["reconciliation"][model] = {
            "total_tasks": len(pos_records) + len(zero_target_records) + len(neg_records),
            "positive_tasks": len(pos_records),
            "sealed_positive_tasks": len(sealed_pos),
            "unsealed_positive_tasks": [r["task_id"] for r in pos_records if not r["sealed"]],
            "unsealed_fn_count": sum(r["base_fn"] for r in pos_records if not r["sealed"]),
            "zero_target_train157_tasks": [r["task_id"] for r in zero_target_records],
            "negative_40_tasks": len(neg_records),
            "positive_156_tp": pos_total_tp,
            "positive_156_fp": pos_total_fp,
            "positive_156_fn": pos_total_fn,
            "positive_156_gold_total": pos_total_tp + pos_total_fn,
            "positive_156_macro_f1_pct": round(base_macro_156 * 100.0, 2),
            "negative_40_empty_correct": neg_empty_correct,
            "negative_40_fp_methods": neg_fp_methods,
        }

        model_summaries[model] = {
            "denominators": checks["reconciliation"][model],
            "oracle_positive_156": {
                ly: {op: _aggregate_oracle_subset(pos_records, layer=ly, op=op) for op in ORACLE_OPS}
                for ly in LAYERS
            },
            "oracle_sealed_positive": {
                ly: {op: _aggregate_oracle_subset(sealed_pos, layer=ly, op=op) for op in ORACLE_OPS}
                for ly in ("V", "E", "T", "E_and_T")
            },
            "sensitivity_all_p0_removable_on_T": {
                "base_macro_f1_pct": round(base_macro_156 * 100.0, 4),
                "all_p0_removable_macro_f1_pct": round(all_rem_macro_156 * 100.0, 4),
                "gain_pp": round((all_rem_macro_156 - base_macro_156) * 100.0, 4),
                "removed_fp_total": pos_total_fp - sum(r["all_p0_removable_T"]["fp"] for r in pos_records),
                "added_tp_total": sum(r["all_p0_removable_T"]["tp"] for r in pos_records) - pos_total_tp,
            },
            "sensitivity_scrapy3": {
                "only_scrapy3_V_Joint": _aggregate_oracle_subset(only_scrapy3, layer="V", op="Joint"),
                "only_scrapy3_T_Joint": _aggregate_oracle_subset(only_scrapy3, layer="T", op="Joint"),
                "excl_scrapy3_V_Joint": _aggregate_oracle_subset(excl_scrapy3, layer="V", op="Joint"),
                "excl_scrapy3_T_Joint": _aggregate_oracle_subset(excl_scrapy3, layer="T", op="Joint"),
            },
            "sensitivity_leave_one_repo_out": {
                "V_Joint_gain_pp_min": min(loro_v_joint_pp.values(), default=0.0),
                "V_Joint_gain_pp_max": max(loro_v_joint_pp.values(), default=0.0),
                "T_Joint_gain_pp_min": min(loro_t_joint_pp.values(), default=0.0),
                "T_Joint_gain_pp_max": max(loro_t_joint_pp.values(), default=0.0),
                "by_repo": by_repo_summary,
            },
            "layer_coverage_positive_156": {ly: dict(layer_cov_pos[ly]) for ly in LAYERS},
            "e_resolved_coverage_positive_156": dict(layer_cov_pos_extra_resolved),
            "category_coverage_on_V": {cat: dict(cat_cov[cat]) for cat in FACT_CATEGORIES},
            "fn_visibility_by_layer": {k: dict(v) for k, v in fn_vis_by_layer.items()},
            "risk_and_exposure": {
                "empty_sealed_pos_count": len(empty_sealed_pos),
                "exact_match_pos_count": len(exact_match_pos),
                "exact_match_pos_triggered": exact_match_triggered,
                "negative_40_empty_correct": neg_empty_correct,
                "negative_40_empty_correct_triggered": neg_empty_triggered,
                "negative_40_fp_methods": neg_fp_methods,
                "negative_40_V_distractor_methods": layer_cov_neg["V"]["distractor_methods"],
                "negative_40_T_distractor_methods": layer_cov_neg["T"]["distractor_methods"],
                "negative_40_empty_correct_V_distractor_methods": layer_cov_neg["V"]["empty_correct_distractor_methods"],
                "negative_40_empty_correct_T_distractor_methods": layer_cov_neg["T"]["empty_correct_distractor_methods"],
                "no_relation_sealed_pos_tasks": sum(1 for r in sealed_pos if r["no_relation"]),
                "v_swap_eligible_prs": sum(1 for r in pos_records if r["v_swap_eligible"]),
                "v_swap_same_file_prs": sum(1 for r in pos_records if r["v_swap_same_file"]),
                "zero_target_train157": [
                    {
                        "task_id": r["task_id"],
                        "base_fp": r["base_fp"],
                        "triggered": r["triggered"],
                        "v_count": r["v_count"],
                    }
                    for r in zero_target_records
                ],
            },
        }

    # Cross-model common-155 sealed positive reconciliation (if >= 2 models)
    common_155_summary: dict[str, Any] = {}
    if len(models) >= 2:
        m0, m1 = models[0], models[1]
        by0 = {r["task_id"]: r for r in per_model_pos_records[m0]}
        by1 = {r["task_id"]: r for r in per_model_pos_records[m1]}
        common_sealed = sorted(
            t for t in (set(by0) & set(by1)) if by0[t]["sealed"] and by1[t]["sealed"]
        )
        shared_tp = 0
        shared_fp = 0
        shared_fn = 0
        for tid in common_sealed:
            p0_a = set(per_model_seals[m0][tid]["canonical_p0"])
            p0_b = set(per_model_seals[m1][tid]["canonical_p0"])
            lv = all_labels[tid]
            g = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            shared_tp += len((p0_a & g) & (p0_b & g))
            shared_fp += len((p0_a - g) & (p0_b - g))
            shared_fn += len((g - p0_a) & (g - p0_b))
        common_155_summary = {
            "models": [m0, m1],
            "common_sealed_positive_tasks": len(common_sealed),
            "shared_tp": shared_tp,
            "shared_fp": shared_fp,
            "shared_fn": shared_fn,
            m0: {
                ly: _aggregate_oracle_subset([by0[t] for t in common_sealed], layer=ly, op="Joint")
                for ly in ("V", "T", "E_and_T")
            },
            m1: {
                ly: _aggregate_oracle_subset([by1[t] for t in common_sealed], layer=ly, op="Joint")
                for ly in ("V", "T", "E_and_T")
            },
        }
        checks["reconciliation"]["common_sealed_positive"] = {
            "task_count": len(common_sealed),
            "shared_tp": shared_tp,
            "shared_fp": shared_fp,
            "shared_fn": shared_fn,
        }

    # Write CSV files
    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    _write_csv(output_dir / "methods.csv", methods_rows)
    _write_csv(output_dir / "coverage.csv", coverage_rows)
    _write_csv(output_dir / "oracle-by-task.csv", oracle_task_rows)

    checks["all_checks_passed"] = (
        checks["hand_checks"]["passed"]
        and len(checks["invariant_failures"]) == 0
        and checks["dual_path_max_abs_diff"] <= 1e-10
    )
    write_json(output_dir / "checks.json", checks)

    summary_doc = {
        "schema": "v51-p6-oracle-summary-v1",
        "generated_at": now_utc(),
        "batch_root": str(batch_root),
        "models": model_summaries,
        "common_sealed_positive": common_155_summary,
        "all_checks_passed": checks["all_checks_passed"],
    }
    write_json(output_dir / "oracle-summary.json", summary_doc)

    # Render decision.md answering Sections 5.6 & 6.1
    md_lines = _render_decision_markdown(summary_doc, checks)
    (output_dir / "decision.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    return summary_doc


def _render_decision_markdown(summary: dict[str, Any], checks: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "# v5.1 `locations-relations-v1` 离线覆盖、五种 Oracle 与决策报告（P6）",
        "",
        f"- 生成时间：`{summary['generated_at']}`",
        f"- 批次目录：`{summary['batch_root']}`",
        f"- 自动验收状态：`{'PASS' if checks['all_checks_passed'] else 'FAIL'}`（双路径最大绝对误差 `{checks['dual_path_max_abs_diff']:.2e}`，不变量失败 `{len(checks['invariant_failures'])}`）",
        "- 额外 live 模型请求：`0`（本报告仅量化离线送达与受限编辑集合下的理论上限，不声称 S 优于 L，也不以此论证安全性）",
        "",
        "## 1. 对账与分母锁定（Section 5.1）",
        "",
        "| 模型 | 总题数 | 有目标正例 | 可复查正例 | 未封存正例（FN） | 零目标 Train-157 | 正式负例 | 正例 TP/FP/FN | 正例 Macro F1 | Neg-40 正确空答 / 误报方法 |",
        "|---|---:|---:|---:|---|---:|---:|---|---:|---|",
    ]
    for m, ms in summary["models"].items():
        d = ms["denominators"]
        unsealed_str = f"{len(d['unsealed_positive_tasks'])} ({d['unsealed_fn_count']} FN)" if d["unsealed_positive_tasks"] else "0"
        lines.append(
            f"| `{m}` | {d['total_tasks']} | {d['positive_tasks']} | {d['sealed_positive_tasks']} | "
            f"{unsealed_str} | {len(d['zero_target_train157_tasks'])} | {d['negative_40_tasks']} | "
            f"{d['positive_156_tp']} / {d['positive_156_fp']} / {d['positive_156_fn']} | "
            f"{d['positive_156_macro_f1_pct']:.2f}% | {d['negative_40_empty_correct']}/40 ({d['negative_40_fp_methods']} FP) |"
        )

    c155 = summary.get("common_sealed_positive") or {}
    if c155:
        lines.extend([
            "",
            f"- **共同封存正例（{c155['common_sealed_positive_tasks']} 题）对账**：共同 TP = `{c155['shared_tp']}`，共同 FP = `{c155['shared_fp']}`，共同 FN = `{c155['shared_fn']}`。",
        ])

    lines.extend(["", "## 2. 六层漏斗覆盖与损失定位（156 正例）", ""])
    for m, ms in summary["models"].items():
        d = ms["denominators"]
        lines.append(f"### `{m}`")
        lines.append("")
        lines.append("| 层 | 覆盖 FN（方法 / PR） | 覆盖 FP（方法 / PR） | 覆盖 TP（方法 / PR） | 额外干扰候选 | Joint Macro F1 增益 (pp) | Add 增益 (pp) | Remove 增益 (pp) | First-hit 增益 (pp) | Swap 增益 (pp) |")
        lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---:|")
        for ly in LAYERS:
            cov = ms["layer_coverage_positive_156"][ly]
            o = ms["oracle_positive_156"][ly]
            lines.append(
                f"| `{ly}` | {cov['fn_methods']}/{d['positive_156_fn']} ({cov['fn_prs']} PR) | "
                f"{cov['fp_methods']}/{d['positive_156_fp']} ({cov['fp_prs']} PR) | "
                f"{cov['tp_methods']}/{d['positive_156_tp']} ({cov['tp_prs']} PR) | "
                f"{cov['distractor_methods']} | "
                f"+{o['Joint']['macro_f1_gain_pp']:.2f} | +{o['Add']['macro_f1_gain_pp']:.2f} | "
                f"+{o['Remove']['macro_f1_gain_pp']:.2f} | +{o['First-hit']['macro_f1_gain_pp']:.2f} | "
                f"+{o['Swap']['macro_f1_gain_pp']:.2f} |"
            )
        lines.append("")
        er = ms["e_resolved_coverage_positive_156"]
        lines.append(
            f"- `E` 中至少含一条 `resolved` 关系覆盖：FN = `{er.get('fn_methods', 0)}`，FP = `{er.get('fp_methods', 0)}`，TP = `{er.get('tp_methods', 0)}`。"
        )
        s_ar = ms["sensitivity_all_p0_removable_on_T"]
        lines.append(
            f"- 敏感性对照（已触发题 `T` 允许删任意 `P0` + 仅加 `T` 中候选）：Macro F1 增益 `+{s_ar['gain_pp']:.2f} pp`（移除 FP `{s_ar['removed_fp_total']}`，新增 TP `{s_ar['added_tp_total']}`）。"
        )
        s3 = ms["sensitivity_scrapy3"]
        loro = ms["sensitivity_leave_one_repo_out"]
        lines.append(
            f"- 3 道 Scrapy 大题敏感性：全 156 题 `V/T Joint` = `+{ms['oracle_positive_156']['V']['Joint']['macro_f1_gain_pp']:.2f}` / `+{ms['oracle_positive_156']['T']['Joint']['macro_f1_gain_pp']:.2f} pp`；"
            f"剔除 3 题后（153 题）`V/T Joint` = `+{s3['excl_scrapy3_V_Joint']['macro_f1_gain_pp']:.2f}` / `+{s3['excl_scrapy3_T_Joint']['macro_f1_gain_pp']:.2f} pp`。"
        )
        lines.append(
            f"- 单仓库留一法（LORO）增益范围：`V Joint` `+{loro['V_Joint_gain_pp_min']:.2f} ~ +{loro['V_Joint_gain_pp_max']:.2f} pp`，"
            f"`T Joint` `+{loro['T_Joint_gain_pp_min']:.2f} ~ +{loro['T_Joint_gain_pp_max']:.2f} pp`。"
        )
        lines.append("")

    lines.extend(["## 3. 三项交叉验证（Section 5.6）", ""])
    for m, ms in summary["models"].items():
        rk = ms["risk_and_exposure"]
        cov_v = ms["layer_coverage_positive_156"]["V"]
        cov_t = ms["layer_coverage_positive_156"]["T"]
        cov_et = ms["layer_coverage_positive_156"]["E_and_T"]
        o_v = ms["oracle_positive_156"]["V"]
        o_t = ms["oracle_positive_156"]["T"]
        lines.extend([
            f"### `{m}`",
            f"1. **提高 TP / 减少 FN**：已封存空预测正例 `{rk['empty_sealed_pos_count']}` 题；"
            f"至少 1 个 FN 在 `V`/`T`/`E∩T` 的 PR 数为 `{cov_v['fn_prs']}` / `{cov_t['fn_prs']}` / `{cov_et['fn_prs']}`；"
            f"`First-hit` 在 `V`/`T` 的理论增益为 `+{o_v['First-hit']['macro_f1_gain_pp']:.2f}` / `+{o_t['First-hit']['macro_f1_gain_pp']:.2f} pp`"
            f"（恢复空答 PR `{o_v['First-hit']['empty_p0_recovered_prs']}` / `{o_t['First-hit']['empty_p0_recovered_prs']}` 题）。",
            f"2. **减少 FP / 保护 TP 与负例暴露**：初稿满分正例 `{rk['exact_match_pos_count']}` 题中被触发 `{rk['exact_match_pos_triggered']}` 题；"
            f"Negative-40 原本正确空答 `{rk['negative_40_empty_correct']}` 题中被触发 `{rk['negative_40_empty_correct_triggered']}` 题，"
            f"`V`/`T` 额外展示候选 `{rk['negative_40_V_distractor_methods']}` / `{rk['negative_40_T_distractor_methods']}` 个；"
            f"已封存正例中无新增关系（`L=S`）题数为 `{rk['no_relation_sealed_pos_tasks']}`。",
            f"3. **错选修正（Swap）**：`V` 中同时含可见 FP 与可见 FN 的 PR 共 `{rk['v_swap_eligible_prs']}` 题（其中同文件 `{rk['v_swap_same_file_prs']}` 题），"
            f"`Swap` 在 `V`/`T` 的理论增益为 `+{o_v['Swap']['macro_f1_gain_pp']:.2f}` / `+{o_t['Swap']['macro_f1_gain_pp']:.2f} pp`。",
            "",
        ])

    lines.extend([
        "## 4. 交接四问与下一步建议（Section 6.1）",
        "",
        "1. **两模型分别有多少初稿能复查？** 见第 1 节：`deepseek-flash` `197/197` 已封存（156 正例 + 1 零目标 + 40 负例），`glm-5-3-flash` `196/197` 已封存（155 可复查正例 + 1 未封存 `pandas #70593` + 1 零目标 + 40 负例）。",
        "2. **多少错误有候选位置、多少还获得可核验关系？** 见第 2 节各模型 `V`（位置表）与 `E`（带可核验关系）及 `E∩T` 行。",
        "3. **多少机会因排序、展示或触发丢失？** 对比 `C -> D -> K -> V -> T` 逐层 FN 覆盖与 `Joint` 增益，可明确区分检索缺失（不在 `C`）、深检/排序流失（`C -> K -> V`）与触发门控流失（`V -> T`）。",
        "4. **下一步建议（停在模型派发之前）**：本轮已完成 P4.1 执行路径修复、P5 双模型 1,179 份无源码提示审计与 P6 双模型 Oracle 量化。待用户审阅上述漏斗流失与负例暴露数据后，再决定先优化检索/排序/触发，还是按 Section 6.1 预留约定（`nlpu-v51-pilot-20261217-v1`，最多 48 题 / 144 臂）启动 `R/L/S` 配对试点。",
    ])
    return lines


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 P6 host-only coverage & 5-Oracle analysis")
    parser.add_argument("--batch-root", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--review-dir", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    res = run_oracle_analysis(
        batch_root=args.batch_root,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        review_dir=args.review_dir,
        output_dir=args.output_dir,
    )
    print(json.dumps({
        "schema": res["schema"],
        "all_checks_passed": res["all_checks_passed"],
        "models": list(res["models"].keys()),
        "output_dir": str(args.output_dir),
    }, indent=2, ensure_ascii=False))
    return 0 if res["all_checks_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
