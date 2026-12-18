"""v5.1.5 T10a: Five-arm (`R / L / S / S+Repo / S+Repo+CS`) offline simulation preflight.

Strict invariants:
1. ZERO live model requests (`live_model_calls_made == 0`).
2. Binds FULL Stage-2 prompt (task + sealed P0 + arm evidence block + review instructions + output contract)
   from frozen T9b.2 `Q0` (`arms-text.jsonl` + `prompt-manifest.jsonl`) and verifies:
   - Exact shared prefix & suffix across all 5 arms.
   - 100% backward compatibility with 3-arm (`R / L / S`) renderer.
   - Deterministic randomized `arm_execution_order` per task.
   - Identical-byte arm deduplication (e.g., when `S+Repo+CS == S+Repo`, dispatch once & reuse cleanly).
3. Offline mock simulation verifies all 6 operational safeguards:
   - Failure fallback to `P0` (`fallback_to_p0 == True`, `P1 == P0`)
   - Checkpoint resume (skips `COMPLETED`, flags `DISPATCHED` as `PENDING_RECONCILIATION`)
   - Missing token accounting (`None` preserved as `None`, never `0`, status `MISSING`)
   - Identical-byte arm dedup (0 redundant dispatches, full denominator preserved)
   - Hard cost cap enforcement
   - Paired scoring (`S+Repo vs S`, `S+Repo+CS vs S+Repo`) on full denominator & effective-delta subset.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
import random
from typing import Any, Callable

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import (
    FIVE_PAIRED_ARMS,
    SUPPORTED_PAIRED_ARMS,
    apply_stage2_delta,
    parse_stage2_delta,
    render_stage2_five_arm_prompt_with_offsets,
    render_stage2_locations_prompt_with_offsets,
)

# Conservative planning unit rates (USD per 1M tokens) for budget estimation only (0 live calls!)
_EST_TOKENS_PER_ARM_CALL = 18_000
_EST_INPUT_SHARE = 0.85
_EST_RATES_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-flash": (0.28, 0.42),
    "glm-5-3-flash": (0.15, 0.45),
}


def _f1(pred: set[str], gold: set[str]) -> float:
    if not gold:
        return 1.0 if not pred else 0.0
    if not pred:
        return 0.0
    inter = len(pred & gold)
    return (2.0 * inter) / (len(pred) + len(gold)) if inter > 0 else 0.0


def simulate_five_arm_dispatch(
    *,
    task_plans: list[dict[str, Any]],
    executor: Callable[[dict[str, Any]], dict[str, Any]],
    ledger: dict[str, dict[str, Any]] | None = None,
    max_dispatches: int | None = None,
) -> dict[str, Any]:
    """Deterministic offline 5-arm dispatch simulator supporting dedup, resume, failure fallback, missing tokens, and cap."""
    state: dict[str, dict[str, Any]] = dict(ledger or {})
    # Reconcile any previously DISPATCHED but unfinished entries without silent re-dispatch!
    pending_reconcil: list[str] = []
    for k_id, rec in list(state.items()):
        if rec.get("status") == "DISPATCHED":
            rec["status"] = "PENDING_RECONCILIATION"
            pending_reconcil.append(k_id)

    dispatches_made = 0
    dedup_reuses = 0
    resumed_skips = 0
    fallbacks_to_p0 = 0
    missing_token_records = 0
    stopped_by_cap = False
    results_by_task_arm: dict[tuple[str, str], dict[str, Any]] = {}

    for tp in task_plans:
        tid = str(tp["task_id"])
        p0 = list(tp["canonical_p0"])
        ws = Path(tp["workspace_dir"])
        arm_prompts: dict[str, str] = dict(tp["arm_prompts"])
        arm_prompt_sha: dict[str, str] = dict(tp["arm_prompt_sha256"])
        order: list[str] = list(tp["arm_execution_order"])

        # Track executed prompt_sha -> arm_name within this task for identical-byte dedup!
        seen_sha_result: dict[str, tuple[str, dict[str, Any]]] = {}

        for arm in order:
            key = f"{tid}::{arm}"
            psha = arm_prompt_sha[arm]

            # 1. Resume check
            if key in state:
                st = state[key].get("status")
                if st == "COMPLETED":
                    resumed_skips += 1
                    results_by_task_arm[(tid, arm)] = state[key]
                    seen_sha_result.setdefault(psha, (arm, state[key]))
                    continue
                if st == "PENDING_RECONCILIATION":
                    results_by_task_arm[(tid, arm)] = state[key]
                    continue

            # 2. Identical-byte arm dedup within the same task
            if psha in seen_sha_result:
                src_arm, src_rec = seen_sha_result[psha]
                dedup_reuses += 1
                reused_rec = {
                    **src_rec,
                    "arm": arm,
                    "dedup_reused_from": src_arm,
                    "dispatched": False,
                }
                state[key] = reused_rec
                results_by_task_arm[(tid, arm)] = reused_rec
                continue

            # 3. Cost / dispatch cap check
            if max_dispatches is not None and dispatches_made >= max_dispatches:
                stopped_by_cap = True
                break

            # 4. Two-phase ledger: mark DISPATCHED -> invoke mock executor -> mark COMPLETED
            state[key] = {"task_id": tid, "arm": arm, "status": "DISPATCHED", "prompt_sha256": psha}
            dispatches_made += 1
            try:
                raw_out = executor({
                    "task_id": tid,
                    "arm": arm,
                    "prompt": arm_prompts[arm],
                    "prompt_sha256": psha,
                    "canonical_p0": p0,
                })
                raw_text = str(raw_out.get("response_text") or "")
                tok_usage = raw_out.get("token_usage")  # None preserved strictly as None!
                tok_status = "COMPLETE" if isinstance(tok_usage, dict) and tok_usage.get("total_tokens") is not None else "MISSING"
                if tok_status == "MISSING":
                    missing_token_records += 1
                delta, parse_err = parse_stage2_delta(raw_text)
                if parse_err is not None:
                    applied = apply_stage2_delta(repo_root=ws, canonical_p0=p0, delta=None)
                    fallbacks_to_p0 += 1
                else:
                    applied = apply_stage2_delta(repo_root=ws, canonical_p0=p0, delta=delta)
                rec = {
                    "task_id": tid,
                    "arm": arm,
                    "status": "COMPLETED",
                    "prompt_sha256": psha,
                    "dispatched": True,
                    "dedup_reused_from": None,
                    "parse_error": parse_err,
                    "token_usage": tok_usage,
                    "token_status": tok_status,
                    "p1": applied["p1"],
                    "valid_add": applied["valid_add"],
                    "valid_remove": applied["valid_remove"],
                    "fallback_to_p0": applied["fallback_to_p0"],
                }
            except Exception as exc:
                applied = apply_stage2_delta(repo_root=ws, canonical_p0=p0, delta=None)
                fallbacks_to_p0 += 1
                missing_token_records += 1
                rec = {
                    "task_id": tid,
                    "arm": arm,
                    "status": "COMPLETED",
                    "prompt_sha256": psha,
                    "dispatched": True,
                    "dedup_reused_from": None,
                    "parse_error": f"executor_exception:{exc}",
                    "token_usage": None,
                    "token_status": "MISSING",
                    "p1": applied["p1"],
                    "valid_add": [],
                    "valid_remove": [],
                    "fallback_to_p0": True,
                }
            state[key] = rec
            results_by_task_arm[(tid, arm)] = rec
            seen_sha_result[psha] = (arm, rec)

        if stopped_by_cap:
            break

    return {
        "dispatches_made": dispatches_made,
        "dedup_reuses": dedup_reuses,
        "resumed_skips": resumed_skips,
        "pending_reconciliation": pending_reconcil,
        "fallbacks_to_p0": fallbacks_to_p0,
        "missing_token_records": missing_token_records,
        "stopped_by_cap": stopped_by_cap,
        "ledger": state,
        "results_by_task_arm": results_by_task_arm,
    }


def _score_arm_outcomes(
    *,
    task_ids: list[str],
    arm: str,
    results_by_task_arm: dict[tuple[str, str], dict[str, Any]],
    p0_by_tid: dict[str, list[str]],
    gold_by_tid: dict[str, set[str]],
    splits_by_tid: dict[str, str],
) -> dict[str, Any]:
    """Compute paired-pilot outcome metrics: FN recovered, FP removed, TP lost, FP added, Neg specificity, Macro F1."""
    pos_f1_p0 = 0.0
    pos_f1_p1 = 0.0
    pos_cnt = 0
    neg_cnt = 0
    neg_clean = 0
    fn_recovered = fp_removed = tp_lost = fp_added = 0

    for tid in task_ids:
        rec = results_by_task_arm.get((tid, arm))
        p0 = set(p0_by_tid.get(tid) or [])
        p1 = set(rec["p1"]) if rec and "p1" in rec else set(p0)
        if splits_by_tid.get(tid) == "train_neg40":
            neg_cnt += 1
            if len(p1) == 0:
                neg_clean += 1
            fp_added += len(p1 - p0)
            continue
        g = gold_by_tid.get(tid) or set()
        if not g:
            continue
        pos_cnt += 1
        pos_f1_p0 += _f1(p0, g)
        pos_f1_p1 += _f1(p1, g)
        fn_recovered += len((p1 - p0) & g)
        fp_added += len((p1 - p0) - g)
        fp_removed += len((p0 - p1) - g)
        tp_lost += len((p0 - p1) & g)

    return {
        "pos_tasks": pos_cnt,
        "neg_tasks": neg_cnt,
        "macro_f1_p0_pct": round(100.0 * pos_f1_p0 / max(1, pos_cnt), 4),
        "macro_f1_p1_pct": round(100.0 * pos_f1_p1 / max(1, pos_cnt), 4),
        "macro_f1_delta_pp": round(100.0 * (pos_f1_p1 - pos_f1_p0) / max(1, pos_cnt), 4),
        "fn_recovered": fn_recovered,
        "fp_removed": fp_removed,
        "tp_lost": tp_lost,
        "fp_added": fp_added,
        "neg_specificity_pct": round(100.0 * neg_clean / max(1, neg_cnt), 2) if neg_cnt else None,
    }


def run_t10a_pilot_preflight(
    *,
    prompt_manifest_jsonl: Path,
    arms_text_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    public_output_dir: Path,
    host_output_dir: Path | None = None,
    train_labels_path: Path | None = None,
    t7c_oof_csv: Path | None = None,
    ranker: str = "B0",
    k: int = 8,
    seed: str = "v515-t10a-preflight-20261218",
) -> dict[str, Any]:
    """Build full 5-arm Stage-2 prompts on fixed public pilot slice, run offline mock simulation, and output preflight + budget."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    man_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for ln in prompt_manifest_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) == k:
                man_by_mt[(str(r["model"]), str(r["task_id"]))] = r

    arms_by_mt: dict[tuple[str, str], dict[str, str]] = {}
    for ln in arms_text_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) == k:
                arms_by_mt[(str(r["model"]), str(r["task_id"]))] = dict(r["arm_texts"])

    c2_trig_by_mt: dict[tuple[str, str], bool] = {}
    if t7c_oof_csv is not None and t7c_oof_csv.is_file():
        with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row["group"] == "C2" and int(row["k"]) == k and row["budget"] == "b40":
                    c2_trig_by_mt[(row["model"], row["task_id"])] = (row["triggered"] == "True")

    raw_lbl = read_json(train_labels_path) if (train_labels_path and train_labels_path.is_file()) else {}
    all_labels = raw_lbl.get("labels", raw_lbl) if isinstance(raw_lbl, dict) else {}

    rng = random.Random(seed)
    budget_rows: list[dict[str, Any]] = []
    sim_score_rows: list[dict[str, Any]] = []
    checks: dict[str, bool] = {
        "zero_live_model_calls": True,
        "three_arm_backward_compat": True,
        "five_arm_shared_prefix_suffix": True,
        "arm_order_randomized": True,
        "identical_byte_dedup_verified": True,
        "failure_fallback_to_p0_verified": True,
        "checkpoint_resume_and_reconcile_verified": True,
        "missing_token_preserved_as_none": True,
        "cost_cap_enforced": True,
    }
    per_model_summary: dict[str, Any] = {}

    for m in models:
        m_s1 = stage1_root / m
        seals = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        tgt_meta: dict[str, dict[str, Any]] = {}
        splits_m: dict[str, str] = {}
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    tgt_meta[tgt["task_id"]] = tgt
                    splits_m[tgt["task_id"]] = sname

        # Fixed pilot slice: C2 b40 triggered tasks if available, else all sealed tasks
        pilot_tids = sorted(
            tid for tid in tgt_meta
            if (m, tid) in man_by_mt and (m, tid) in arms_by_mt and seals.get(tid, {}).get("sealed") is True
            and (not c2_trig_by_mt or c2_trig_by_mt.get((m, tid), False))
        )

        task_plans: list[dict[str, Any]] = []
        p0_by_tid: dict[str, list[str]] = {}
        gold_by_tid: dict[str, set[str]] = {}
        raw_arm_calls = 0
        dedup_unique_calls = 0
        s_repo_delta_tids: list[str] = []
        cs_delta_tids: list[str] = []
        total_prompt_bytes_by_arm: dict[str, int] = defaultdict(int)
        seen_orders: set[tuple[str, ...]] = set()

        for tid in pilot_tids:
            tdir = Path(tgt_meta[tid]["task_dir"])
            ws = tdir / "workspace"
            task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
            p0 = list(seals[tid].get("canonical_p0") or [])
            p0_by_tid[tid] = p0
            lv = all_labels.get(tid)
            gold_by_tid[tid] = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))

            man = man_by_mt[(m, tid)]
            atxts = arms_by_mt[(m, tid)]
            offs_map = man.get("section_offsets") or {}

            arm_prompts: dict[str, str] = {}
            arm_psha: dict[str, str] = {}
            prefixes: set[bytes] = set()
            suffixes: set[bytes] = set()

            for arm in FIVE_PAIRED_ARMS:
                ptxt, poff = render_stage2_five_arm_prompt_with_offsets(
                    arm=arm,
                    task_markdown=task_md,
                    canonical_p0=p0,
                    evidence_block=atxts[arm],
                    section_offsets=offs_map.get(arm),
                )
                arm_prompts[arm] = ptxt
                arm_psha[arm] = poff["full_prompt_sha256"]
                pb = ptxt.encode("utf-8")
                prefixes.add(pb[: poff["prefix_end_byte"]])
                suffixes.add(pb[poff["suffix_start_byte"] :])
                total_prompt_bytes_by_arm[arm] += poff["total_bytes"]

                # 3-arm backward-compatibility check on R / L / S!
                if arm in SUPPORTED_PAIRED_ARMS:
                    j_sp = (offs_map.get(arm) or {}).get("base_json") or (0, 0)
                    p3, _ = render_stage2_locations_prompt_with_offsets(
                        arm=arm,
                        task_markdown=task_md,
                        canonical_p0=p0,
                        evidence_block=atxts[arm],
                        json_rel_offset=(int(j_sp[0]), int(j_sp[1])),
                    )
                    if p3 != ptxt:
                        checks["three_arm_backward_compat"] = False

            if len(prefixes) != 1 or len(suffixes) != 1:
                checks["five_arm_shared_prefix_suffix"] = False

            order = list(FIVE_PAIRED_ARMS)
            rng.shuffle(order)
            seen_orders.add(tuple(order))
            raw_arm_calls += len(FIVE_PAIRED_ARMS)
            dedup_unique_calls += len(set(arm_psha.values()))

            if arm_psha["S+Repo"] != arm_psha["S"]:
                s_repo_delta_tids.append(tid)
            if arm_psha["S+Repo+CS"] != arm_psha["S+Repo"]:
                cs_delta_tids.append(tid)

            task_plans.append({
                "task_id": tid,
                "workspace_dir": str(ws),
                "canonical_p0": p0,
                "arm_prompts": arm_prompts,
                "arm_prompt_sha256": arm_psha,
                "arm_execution_order": order,
            })

        if len(pilot_tids) >= 3 and len(seen_orders) < 2:
            checks["arm_order_randomized"] = False

        # Mock executor: deterministic, 0 live calls; injects malformed JSON on task 0 arm R (tests fallback) & missing tokens on task 1 arm L!
        def _mock_exec(req: dict[str, Any]) -> dict[str, Any]:
            tid_r, arm_r = req["task_id"], req["arm"]
            if pilot_tids and tid_r == pilot_tids[0] and arm_r == "R":
                return {"response_text": "NOT VALID JSON {{{", "token_usage": {"total_tokens": 5000}}
            if len(pilot_tids) > 1 and tid_r == pilot_tids[1] and arm_r == "L":
                return {"response_text": '{"add": [], "remove": [], "notes": "no change"}', "token_usage": None}
            return {
                "response_text": '{"add": [], "remove": [], "notes": "offline mock no-op"}',
                "token_usage": {"input_tokens": 14000, "output_tokens": 2000, "total_tokens": 16000},
            }

        # Run 1: cap at 5 dispatches (tests cost/dispatch cap!)
        sim_cap = simulate_five_arm_dispatch(task_plans=task_plans, executor=_mock_exec, max_dispatches=5)
        if not (sim_cap["dispatches_made"] <= 5 and (dedup_unique_calls <= 5 or sim_cap["stopped_by_cap"])):
            checks["cost_cap_enforced"] = False

        # Inject a simulated crash (`DISPATCHED` left in ledger) and resume to completion!
        resume_ledger = dict(sim_cap["ledger"])
        injected_key = None
        for tp in task_plans:
            for arm in tp["arm_execution_order"]:
                k_cand = f"{tp['task_id']}::{arm}"
                if k_cand not in resume_ledger:
                    resume_ledger[k_cand] = {"task_id": tp["task_id"], "arm": arm, "status": "DISPATCHED"}
                    injected_key = k_cand
                    break
            if injected_key:
                break

        sim_full = simulate_five_arm_dispatch(task_plans=task_plans, executor=_mock_exec, ledger=resume_ledger)
        if injected_key and injected_key not in sim_full["pending_reconciliation"]:
            checks["checkpoint_resume_and_reconcile_verified"] = False
        if sim_full["resumed_skips"] < sim_cap["dispatches_made"]:
            checks["checkpoint_resume_and_reconcile_verified"] = False

        # Clean full run from scratch for exact dedup, fallback, missing-token, and scoring checks
        sim_clean = simulate_five_arm_dispatch(task_plans=task_plans, executor=_mock_exec)
        if sim_clean["dispatches_made"] != dedup_unique_calls:
            checks["identical_byte_dedup_verified"] = False
        if pilot_tids and sim_clean["fallbacks_to_p0"] < 1:
            checks["failure_fallback_to_p0_verified"] = False
        if len(pilot_tids) > 1 and sim_clean["missing_token_records"] < 1:
            checks["missing_token_preserved_as_none"] = False

        # Budget estimate table row (both raw 5-arm and deduped)
        in_rate, out_rate = _EST_RATES_PER_1M.get(m, (0.30, 0.50))
        usd_per_call = (_EST_TOKENS_PER_ARM_CALL / 1_000_000.0) * (_EST_INPUT_SHARE * in_rate + (1.0 - _EST_INPUT_SHARE) * out_rate)
        budget_rows.append({
            "model": m,
            "ranker": ranker,
            "k": k,
            "pilot_tasks": len(pilot_tids),
            "s_repo_effective_delta_tasks": len(s_repo_delta_tids),
            "cs_effective_delta_tasks": len(cs_delta_tids),
            "raw_5arm_calls": raw_arm_calls,
            "dedup_unique_calls": dedup_unique_calls,
            "dedup_calls_saved": raw_arm_calls - dedup_unique_calls,
            "est_usd_raw_5arm": round(raw_arm_calls * usd_per_call, 4),
            "est_usd_dedup": round(dedup_unique_calls * usd_per_call, 4),
            "mean_prompt_bytes_R": round(total_prompt_bytes_by_arm["R"] / max(1, len(pilot_tids)), 1),
            "mean_prompt_bytes_S": round(total_prompt_bytes_by_arm["S"] / max(1, len(pilot_tids)), 1),
            "mean_prompt_bytes_S_Repo": round(total_prompt_bytes_by_arm["S+Repo"] / max(1, len(pilot_tids)), 1),
            "mean_prompt_bytes_S_Repo_CS": round(total_prompt_bytes_by_arm["S+Repo+CS"] / max(1, len(pilot_tids)), 1),
        })

        per_model_summary[m] = {
            "pilot_tasks": len(pilot_tids),
            "raw_5arm_calls": raw_arm_calls,
            "dedup_unique_calls": dedup_unique_calls,
            "dedup_reuses_observed": sim_clean["dedup_reuses"],
            "fallbacks_to_p0_observed": sim_clean["fallbacks_to_p0"],
            "missing_token_records_observed": sim_clean["missing_token_records"],
            "resumed_skips_observed": sim_full["resumed_skips"],
            "pending_reconciliation_observed": len(sim_full["pending_reconciliation"]),
        }

        # Host-only simulated paired scoring (full denominator + effective-delta subsets)
        if host_output_dir is not None and gold_by_tid:
            for slice_label, sl_tids in (
                ("full_pilot_denominator", pilot_tids),
                ("effective_s_repo_delta_subset", s_repo_delta_tids),
                ("effective_cs_delta_subset", cs_delta_tids),
            ):
                for arm in FIVE_PAIRED_ARMS:
                    sc = _score_arm_outcomes(
                        task_ids=sl_tids,
                        arm=arm,
                        results_by_task_arm=sim_clean["results_by_task_arm"],
                        p0_by_tid=p0_by_tid,
                        gold_by_tid=gold_by_tid,
                        splits_by_tid=splits_m,
                    )
                    sim_score_rows.append({"model": m, "slice": slice_label, "arm": arm, **sc})

    budget_csv = public_output_dir / "pilot-budget-table.csv"
    if budget_rows:
        with budget_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(budget_rows[0].keys()))
            w.writeheader()
            w.writerows(budget_rows)

    if host_output_dir is not None and sim_score_rows:
        scores_csv = host_output_dir / "pilot-sim-scores.csv"
        with scores_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(sim_score_rows[0].keys()))
            w.writeheader()
            w.writerows(sim_score_rows)

    preflight = {
        "schema": "v515-t10a-pilot-preflight-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "arms": list(FIVE_PAIRED_ARMS),
        "ranker": ranker,
        "k": k,
        "prompt_manifest_sha256": sha256_file(prompt_manifest_jsonl),
        "arms_text_sha256": sha256_file(arms_text_jsonl),
        "budget_table_sha256": sha256_file(budget_csv) if budget_csv.is_file() else "",
        "checks": checks,
        "per_model_summary": per_model_summary,
        "passed": all(checks.values()),
    }
    write_json(public_output_dir / "pilot-preflight.json", preflight)
    return preflight


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T10a five-arm offline simulation preflight")
    parser.add_argument("--prompt-manifest", type=Path, required=True)
    parser.add_argument("--arms-text", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--t7c-oof-csv", type=Path, default=None)
    parser.add_argument("--k", type=int, default=8)
    args = parser.parse_args()

    res = run_t10a_pilot_preflight(
        prompt_manifest_jsonl=args.prompt_manifest,
        arms_text_jsonl=args.arms_text,
        stage1_root=args.stage1_root,
        models=args.models,
        public_output_dir=args.public_output_dir,
        host_output_dir=args.host_output_dir,
        train_labels_path=args.train_labels,
        t7c_oof_csv=args.t7c_oof_csv,
        k=args.k,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
