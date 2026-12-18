"""v5.1.5 T10a.1: Live-execution-path offline acceptance runner (`pilot-preflight-live-path.json`).

Executes the REAL `prepare_five_arm_stage2_materials` + `execute_paired_stage2` path with an
injected local mock `executor_fn` (ZERO external network requests, ZERO live model calls).

Delivers:
1. `sanitized-c2-decisions.csv` (strictly `{model, task_id, triggered}`)
2. Per-model `pilot-plan.json` & `canonical-prompt-hashes.csv` (C2 policy mode + fixed_common mode)
3. `pilot-preflight-live-path.json` (reproducing exact 700 logical / 654 physical simulated runs on C2)
4. `recovery-test-records.json` (all 10 live-path recovery, dedup, concurrency, tamper, and isolation tests)
5. `hand-calc-scoring-regression.csv` (7 hand-calculated positive/negative scoring regression cases)
6. `cost-scenarios.csv` (low/mid/high token & cache scenarios separating unique physical runs vs provider turns)
7. `t9c-policy-denom-check.csv` (per-task recomputed dual-denominator `156` policy vs sealed check)
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_five_arm_scoring import (
    evaluate_five_arm_runs,
    run_hand_calculated_scoring_regression,
)
from .v51_pair_runner import (
    _build_physical_exec_key,
    execute_paired_stage2,
    preflight_paired_run,
)
from .v51_paired_stage2 import (
    FIVE_PAIRED_ARMS,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
    arm_fs_name,
    prepare_five_arm_stage2_materials,
    sanitize_c2_gate_decisions_csv,
)

# Planning unit rates (USD per 1M tokens): (uncached_input, cached_input, output)
# Explicitly assumption-based; hard operational controls are `max_runs`, `rollout_limit_tokens`, `timeout_seconds`.
_SCENARIO_RATES: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.28, 0.028, 0.42),
    "glm-5-3-flash": (0.15, 0.030, 0.45),
}


def build_cost_scenarios_table(
    *,
    output_csv: Path,
    c2_unique_runs_by_model: dict[str, int],
    phase1_common_tasks: int = 28,
) -> Path:
    """Write explicit low/mid/high token & cache cost scenarios separating physical runs vs provider API turns."""
    scenarios = [
        # (scenario_name, avg_turns_per_run, total_tokens_per_run, input_share, cache_hit_share)
        ("low_12k_cached", 3, 12_000, 0.85, 0.60),
        ("mid_18k_mixed", 5, 18_000, 0.85, 0.30),
        ("high_45k_uncached", 10, 45_000, 0.85, 0.00),
        ("worst_cap_120k_uncached", 20, ROLLOUT_LIMIT_TOKENS_S2, 0.85, 0.00),
    ]
    rows: list[dict[str, Any]] = []
    for scope_name, runs_by_m in (
        ("T10b_phase1_smoke_2tasks", {"deepseek-flash": 10, "glm-5-3-flash": 10}),
        (f"T10b_phase1_common_{phase1_common_tasks}tasks", {"deepseek-flash": phase1_common_tasks * 5, "glm-5-3-flash": phase1_common_tasks * 5}),
        ("T10b_phase2_c2_b40_dedup", c2_unique_runs_by_model),
    ):
        for sc_name, avg_turns, tot_tok, in_sh, cache_sh in scenarios:
            for m, uniq_runs in sorted(runs_by_m.items()):
                r_in, r_cache, r_out = _SCENARIO_RATES.get(m, (0.30, 0.05, 0.50))
                in_tok = tot_tok * in_sh
                out_tok = tot_tok * (1.0 - in_sh)
                eff_in_cost = (in_tok * (1.0 - cache_sh) * r_in + in_tok * cache_sh * r_cache) / 1_000_000.0
                eff_out_cost = (out_tok * r_out) / 1_000_000.0
                est_usd = uniq_runs * (eff_in_cost + eff_out_cost)
                rows.append({
                    "scope": scope_name,
                    "model": m,
                    "scenario": sc_name,
                    "unique_physical_runs_cap": uniq_runs,
                    "est_provider_api_turns": uniq_runs * avg_turns,
                    "tokens_per_run_assumption": tot_tok,
                    "total_tokens_cap_upper": uniq_runs * ROLLOUT_LIMIT_TOKENS_S2,
                    "est_total_tokens": uniq_runs * tot_tok,
                    "cache_hit_share": cache_sh,
                    "est_usd_assumption_only": round(est_usd, 4),
                    "hard_controls": f"max_runs={uniq_runs};rollout_limit={ROLLOUT_LIMIT_TOKENS_S2};timeout={TIMEOUT_SECONDS_S2}s",
                    "usd_hard_enforceable_in_runner": False,
                    "missing_usage_policy": "preserve_None_status_MISSING",
                })
    output_csv.parent.mkdir(parents=True, exist_ok=True)
    with output_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return output_csv


def run_live_path_recovery_suite(
    *,
    ds_plan_dir: Path,
    glm_plan_dir: Path,
    output_json: Path,
) -> dict[str, Any]:
    """Run all 10 required live-path recovery, dedup, concurrency, tamper, and isolation tests on REAL `execute_paired_stage2`."""
    ds_plan = read_json(ds_plan_dir / "pilot-plan.json")
    glm_plan = read_json(glm_plan_dir / "pilot-plan.json")

    # Find one task with 5 distinct prompts and one task with identical S+Repo == S+Repo+CS (4 distinct prompts)
    tid_5diff = next(it["task_id"] for it in ds_plan["items"] if it["unique_prompt_sha_count"] == 5)
    tid_4dedup = next(it["task_id"] for it in ds_plan["items"] if it["unique_prompt_sha_count"] == 4)
    common_tids = sorted({it["task_id"] for it in ds_plan["items"]} & {it["task_id"] for it in glm_plan["items"]})
    tid_common = common_tids[0]

    records: dict[str, dict[str, Any]] = {}

    def _ok_exec(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "returncode": 0,
            "raw_response": '{"add": [], "remove": [], "notes": "mock ok"}',
            "failure_reason": None,
            "cleanup_error": None,
            "started_at": now_utc(),
            "finished_at": now_utc(),
            "elapsed_seconds": 0.01,
            "usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100, "turn_count": 2},
        }

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # Test 1: 5 distinct arms -> 5 physical dispatches, 5 logical results
        p1_ids = root / "t1_ids.json"
        write_json(p1_ids, [tid_5diff])
        r1 = execute_paired_stage2(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p1_ids,
            model_profile="deepseek-flash", output_dir=root / "t1_out", max_runs=10,
            authorize_live=True, executor_fn=_ok_exec,
        )
        records["1_five_distinct_arms"] = {
            "passed": r1["dispatched_unique_physical_runs"] == 5 and r1["logical_arm_results"] == 5 and r1["dedup_alias_reused_arm_runs"] == 0,
            "dispatched_physical": r1["dispatched_unique_physical_runs"],
            "logical_results": r1["logical_arm_results"],
        }

        # Test 2: Last two arms identical (S+Repo == S+Repo+CS) -> 4 physical dispatches, 5 logical results, 1 alias reuse
        p2_ids = root / "t2_ids.json"
        write_json(p2_ids, [tid_4dedup])
        r2 = execute_paired_stage2(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p2_ids,
            model_profile="deepseek-flash", output_dir=root / "t2_out", max_runs=10,
            authorize_live=True, executor_fn=_ok_exec,
        )
        records["2_last_two_arms_identical_dedup"] = {
            "passed": r2["dispatched_unique_physical_runs"] == 4 and r2["logical_arm_results"] == 5 and r2["dedup_alias_reused_arm_runs"] == 1,
            "dispatched_physical": r2["dispatched_unique_physical_runs"],
            "dedup_alias_reused": r2["dedup_alias_reused_arm_runs"],
        }

        # Test 3 & 4: Source arm crashes after DISPATCHED + reversed-order resume -> BOTH source & alias wait in PENDING_RECONCILIATION!
        out3 = root / "t3_out"
        (out3 / "ledger").mkdir(parents=True, exist_ok=True)
        pre3 = preflight_paired_run(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p2_ids,
            model_profile="deepseek-flash", max_runs=10,
        )
        it_dedup = pre3["items"][0]
        pk_sr, pfp_sr = _build_physical_exec_key(pre=pre3, item=it_dedup, arm="S+Repo")
        # Simulate crash right after writing DISPATCHED for source_arm="S+Repo"
        write_json(out3 / "ledger" / f"phys_{pk_sr}.json", {
            "status": "DISPATCHED", "physical_key": pk_sr, "physical_fingerprint": pfp_sr,
            "source_arm": "S+Repo", "task_id": tid_4dedup, "model_profile": "deepseek-flash", "dispatched_at": now_utc(),
        })
        # Reverse arm_execution_order in a copied plan so S+Repo+CS is visited BEFORE S+Repo!
        rev_plan_dir = root / "rev_plan_dir"
        rev_plan_dir.mkdir()
        for sub_arm in FIVE_PAIRED_ARMS:
            src_p = ds_plan_dir / f"arm_{arm_fs_name(sub_arm)}"
            (rev_plan_dir / f"arm_{arm_fs_name(sub_arm)}").symlink_to(src_p)
        rev_plan = json.loads((ds_plan_dir / "pilot-plan.json").read_text(encoding="utf-8"))
        for it in rev_plan["items"]:
            if it["task_id"] == tid_4dedup:
                it["arm_execution_order"] = ["S+Repo+CS", "S+Repo", "S", "L", "R"]
        write_json(rev_plan_dir / "pilot-plan.json", rev_plan)
        r3 = execute_paired_stage2(
            plan_path=rev_plan_dir / "pilot-plan.json", pilot_ids_path=p2_ids,
            model_profile="deepseek-flash", output_dir=out3, max_runs=10,
            authorize_live=True, executor_fn=_ok_exec,
        )
        pend_arms = {x["arm"] for x in r3["pending_reconciliation_arms"]}
        records["3_and_4_source_crash_and_reversed_order_alias_wait"] = {
            "passed": pend_arms == {"S+Repo", "S+Repo+CS"} and r3["dispatched_unique_physical_runs"] == 3,
            "pending_arms": sorted(pend_arms),
            "dispatched_physical": r3["dispatched_unique_physical_runs"],
        }

        # Test 5: Tampered plan/prompt SHA-256 rejected fail-closed!
        tamper_err = None
        try:
            preflight_paired_run(
                plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p1_ids,
                model_profile="deepseek-flash", max_runs=10,
                expected_plan_sha256="0" * 64,
            )
        except RuntimeError as exc:
            tamper_err = str(exc)
        records["5_tampered_plan_rejected"] = {"passed": tamper_err is not None, "error": tamper_err}

        # Test 6: Cross-model same-task NEVER reuses physical execution!
        p6_ids = root / "t6_ids.json"
        write_json(p6_ids, [tid_common])
        shared_out = root / "t6_shared_out"
        r6_ds = execute_paired_stage2(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p6_ids,
            model_profile="deepseek-flash", output_dir=shared_out, max_runs=20,
            authorize_live=True, executor_fn=_ok_exec,
        )
        r6_glm = execute_paired_stage2(
            plan_path=glm_plan_dir / "pilot-plan.json", pilot_ids_path=p6_ids,
            model_profile="glm-5-3-flash", output_dir=shared_out, max_runs=20,
            authorize_live=True, executor_fn=_ok_exec,
        )
        records["6_cross_model_same_task_no_reuse"] = {
            "passed": r6_ds["dispatched_unique_physical_runs"] >= 4 and r6_glm["dispatched_unique_physical_runs"] >= 4 and r6_glm["reused_ledger_arm_runs"] == 0,
            "ds_dispatched": r6_ds["dispatched_unique_physical_runs"],
            "glm_dispatched": r6_glm["dispatched_unique_physical_runs"],
            "glm_reused": r6_glm["reused_ledger_arm_runs"],
        }

        # Test 7: Cross-process resume (subprocess resumes already-completed ledger with 0 new dispatches!)
        cp_res = subprocess.run(
            [
                sys.executable, "-c",
                (
                    "import json; from pathlib import Path; "
                    "from experiment.openspec_routed.v51_pair_runner import execute_paired_stage2; "
                    "res = execute_paired_stage2("
                    f"plan_path=Path({str(ds_plan_dir / 'pilot-plan.json')!r}), "
                    f"pilot_ids_path=Path({str(p1_ids)!r}), "
                    "model_profile='deepseek-flash', "
                    f"output_dir=Path({str(root / 't1_out')!r}), max_runs=10, authorize_live=True, "
                    "executor_fn=lambda j: (_ for _ in ()).throw(AssertionError('should_not_dispatch'))); "
                    "print(json.dumps(res))"
                ),
            ],
            capture_output=True, text=True, check=False, timeout=30,
        )
        sub_ok = False
        sub_disp = -1
        sub_reused = -1
        if cp_res.returncode == 0 and cp_res.stdout.strip():
            sub_doc = json.loads(cp_res.stdout.strip().splitlines()[-1])
            sub_disp = int(sub_doc["dispatched_unique_physical_runs"])
            sub_reused = int(sub_doc["reused_ledger_arm_runs"])
            sub_ok = (sub_disp == 0 and sub_reused == 5)
        records["7_cross_process_resume_zero_dispatch"] = {
            "passed": sub_ok, "dispatched": sub_disp, "reused": sub_reused, "returncode": cp_res.returncode,
        }

        # Test 8: Partial & missing token usage preserved (`None` never coerced to `0`)
        def _partial_tok_exec(job: dict[str, Any]) -> dict[str, Any]:
            if job["arm"] == "R":
                usage = {"input_tokens": 500, "output_tokens": None}  # PARTIAL
            elif job["arm"] == "L":
                usage = None  # MISSING
            else:
                usage = {"input_tokens": 500, "cached_input_tokens": 100, "output_tokens": 50, "turn_count": 3}
            return {
                "returncode": 0, "raw_response": '{"add": [], "remove": []}',
                "failure_reason": None, "cleanup_error": None,
                "started_at": now_utc(), "finished_at": now_utc(), "elapsed_seconds": 0.01, "usage": usage,
            }

        r8 = execute_paired_stage2(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p1_ids,
            model_profile="deepseek-flash", output_dir=root / "t8_out", max_runs=10,
            authorize_live=True, executor_fn=_partial_tok_exec,
        )
        run8 = json.loads((root / "t8_out" / "paired-runs.jsonl").read_text(encoding="utf-8").splitlines()[0])
        u_r = run8["arms"]["R"]["usage"]
        u_l = run8["arms"]["L"]["usage"]
        records["8_partial_and_missing_tokens_preserved"] = {
            "passed": u_r["usage_status"] == "PARTIAL" and u_r["output_tokens"] is None and u_l["usage_status"] == "MISSING" and u_l["input_tokens"] is None,
            "R_usage": u_r, "L_usage": u_l,
        }

        # Test 9: Concurrent last budget slot (`max_parallel=4`, `max_runs=1`, `allow_partial_budget=True`) -> EXACTLY 1 physical dispatch!
        p9_ids = root / "t9_ids.json"
        write_json(p9_ids, [it["task_id"] for it in ds_plan["items"][:4]])

        def _slow_exec(job: dict[str, Any]) -> dict[str, Any]:
            time.sleep(0.03)
            return _ok_exec(job)

        r9 = execute_paired_stage2(
            plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p9_ids,
            model_profile="deepseek-flash", output_dir=root / "t9_out", max_runs=1, max_parallel=4,
            authorize_live=True, executor_fn=_slow_exec, allow_partial_budget=True,
        )
        records["9_concurrent_last_slot_never_overshoots"] = {
            "passed": r9["dispatched_unique_physical_runs"] == 1 and r9["cumulative_physical_runs_used"] == 1 and r9["skipped_budget_cap_arm_runs"] >= 15,
            "dispatched_physical": r9["dispatched_unique_physical_runs"],
            "cumulative_used": r9["cumulative_physical_runs_used"],
            "skipped_budget": r9["skipped_budget_cap_arm_runs"],
        }

        # Test 10: Over-budget refusal in preflight (default `allow_partial_budget=False`)!
        over_err = None
        try:
            execute_paired_stage2(
                plan_path=ds_plan_dir / "pilot-plan.json", pilot_ids_path=p1_ids,
                model_profile="deepseek-flash", output_dir=root / "t10_out", max_runs=3,
                authorize_live=True, executor_fn=_ok_exec,
            )
        except RuntimeError as exc:
            over_err = str(exc)
        records["10_over_budget_refused_fail_closed"] = {"passed": over_err is not None and "Budget cap exceeded" in over_err, "error": over_err}

    all_passed = all(v["passed"] for v in records.values())
    out = {"schema": "v515-t10a1-recovery-test-records-v1", "generated_at": now_utc(), "all_passed": all_passed, "tests": records}
    write_json(output_json, out)
    return out


def run_t10a1_live_path_acceptance(
    *,
    stage1_root: Path,
    prompt_manifest_jsonl: Path,
    arms_text_jsonl: Path,
    t9d_audit_json: Path,
    fact_refs_jsonl: Path,
    raw_t7c_oof_csv: Path,
    train_labels_path: Path,
    public_output_dir: Path,
    host_output_dir: Path,
    models: list[str],
    k: int = 8,
) -> dict[str, Any]:
    """Run full T10a.1 live-path offline acceptance (ZERO live model requests)."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    host_output_dir.mkdir(parents=True, exist_ok=True)

    # 1. Sanitize C2 gate decisions (strip all host/label/gain/diagnostic columns!)
    san_c2_csv = sanitize_c2_gate_decisions_csv(
        raw_gate_oof_csv=raw_t7c_oof_csv,
        output_csv=public_output_dir / "sanitized-c2-decisions.csv",
        group="C2", k=k, budget="b40",
    )

    def _mock_noop_exec(job: dict[str, Any]) -> dict[str, Any]:
        return {
            "returncode": 0,
            "raw_response": '{"add": [], "remove": [], "notes": "t10a1 mock"}',
            "failure_reason": None,
            "cleanup_error": None,
            "started_at": now_utc(),
            "finished_at": now_utc(),
            "elapsed_seconds": 0.005,
            "usage": {"input_tokens": 12000, "cached_input_tokens": 4000, "output_tokens": 1500, "turn_count": 3},
        }

    # 2. Prepare & execute C2 policy mode via REAL live path for both models!
    c2_plan_dirs: dict[str, Path] = {}
    c2_exec_summaries: dict[str, Any] = {}
    c2_unique_runs: dict[str, int] = {}
    total_c2_logical = 0
    total_c2_physical = 0

    for m in models:
        pdir = public_output_dir / "c2_policy" / m / "materials"
        odir = public_output_dir / "c2_policy" / m / "sim_run"
        plan = prepare_five_arm_stage2_materials(
            stage1_model_root=stage1_root / m,
            prompt_manifest_jsonl=prompt_manifest_jsonl,
            arms_text_jsonl=arms_text_jsonl,
            t9d_audit_json=t9d_audit_json,
            output_dir=pdir,
            model_profile=m,
            selection_mode="c2_policy",
            sanitized_c2_csv=san_c2_csv,
            fact_refs_jsonl=fact_refs_jsonl,
            k=k,
        )
        c2_plan_dirs[m] = pdir
        res = execute_paired_stage2(
            plan_path=pdir / "pilot-plan.json",
            pilot_ids_path=pdir / "pilot-ids.json",
            model_profile=m,
            output_dir=odir,
            max_runs=plan["planned_unique_physical_runs"],
            max_parallel=4,
            authorize_live=True,
            executor_fn=_mock_noop_exec,
        )
        c2_exec_summaries[m] = res
        c2_unique_runs[m] = int(res["dispatched_unique_physical_runs"])
        total_c2_logical += int(res["logical_arm_results"])
        total_c2_physical += int(res["dispatched_unique_physical_runs"])

    # 3. Also verify `fixed_common` mode (no C2 dependency!) on 4 common tasks across both models
    ds_items = read_json(c2_plan_dirs[models[0]] / "pilot-plan.json")["items"]
    glm_items = read_json(c2_plan_dirs[models[1]] / "pilot-plan.json")["items"]
    common_tids = sorted({it["task_id"] for it in ds_items} & {it["task_id"] for it in glm_items})[:4]
    fixed_common_summaries: dict[str, Any] = {}
    for m in models:
        pdir = public_output_dir / "fixed_common_smoke" / m / "materials"
        odir = public_output_dir / "fixed_common_smoke" / m / "sim_run"
        plan = prepare_five_arm_stage2_materials(
            stage1_model_root=stage1_root / m,
            prompt_manifest_jsonl=prompt_manifest_jsonl,
            arms_text_jsonl=arms_text_jsonl,
            t9d_audit_json=t9d_audit_json,
            output_dir=pdir,
            model_profile=m,
            selection_mode="fixed_common",
            task_ids=common_tids,
            fact_refs_jsonl=fact_refs_jsonl,
            k=k,
        )
        res = execute_paired_stage2(
            plan_path=pdir / "pilot-plan.json",
            pilot_ids_path=pdir / "pilot-ids.json",
            model_profile=m,
            output_dir=odir,
            max_runs=plan["planned_unique_physical_runs"],
            authorize_live=True,
            executor_fn=_mock_noop_exec,
        )
        fixed_common_summaries[m] = {
            "task_count": res["task_count"],
            "logical_arm_results": res["logical_arm_results"],
            "dispatched_unique_physical_runs": res["dispatched_unique_physical_runs"],
        }

    # 4. Run all 10 recovery / edge-case tests on REAL `execute_paired_stage2`!
    rec_report = run_live_path_recovery_suite(
        ds_plan_dir=c2_plan_dirs[models[0]],
        glm_plan_dir=c2_plan_dirs[models[1]],
        output_json=public_output_dir / "recovery-test-records.json",
    )

    # 5. Run hand-calculated scoring regression (positive + negative)
    with tempfile.TemporaryDirectory() as tmp_reg:
        hand_reg = run_hand_calculated_scoring_regression(
            workspace_dir=Path(tmp_reg),
            output_csv=host_output_dir / "hand-calc-scoring-regression.csv",
        )

    # 6. Build cost scenarios table
    cost_csv = build_cost_scenarios_table(
        output_csv=public_output_dir / "cost-scenarios.csv",
        c2_unique_runs_by_model=c2_unique_runs,
    )

    # 7. Host-only: evaluate C2 mock runs with dual-denominator scoring + recompute T9c Q0 policy-denom (156) from per-task data!
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)
    labels_by_tid = {
        tid: set(v["gold_testcases"] if isinstance(v, dict) else (v or []))
        for tid, v in all_labels.items()
    }
    eval_checks: dict[str, Any] = {}
    for m in models:
        runs_p = Path(c2_exec_summaries[m]["paired_runs_jsonl"])
        run_rows = [json.loads(ln) for ln in runs_p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        ev = evaluate_five_arm_runs(run_rows=run_rows, labels_by_tid=labels_by_tid, policy_pos_denom=156, policy_neg_denom=40)
        eval_checks[m] = {
            "zero_target_pos_tasks": ev["zero_target_pos_tasks"],
            "positive_S_Repo_CS": ev["arm_tables"]["positive"]["S+Repo+CS"],
            "negative_S_Repo_CS": ev["arm_tables"]["negative"]["S+Repo+CS"],
            "pairwise_count": len(ev["pairwise_comparisons"]),
        }

    # Recompute Q0 C2 theoretical Macro F1 from per-task data under BOTH sealed_pos_denom and fixed policy_pos_denom=156
    t9c_denom_rows: list[dict[str, Any]] = []
    man_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for ln in prompt_manifest_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == "B0" and int(r["k"]) == k:
                man_by_mt[(str(r["model"]), str(r["task_id"]))] = r

    for m in models:
        c2_tids = set(read_json(c2_plan_dirs[m] / "pilot-ids.json"))
        seals = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (stage1_root / m / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        pos_plan = read_json(stage1_root / m / "train157__A_stage1/plan.json").get("targets") or []
        sealed_pos_cnt = 0
        zero_tgt_cnt = 0
        unsealed_pos_cnt = 0
        f1_gain_sum = 0.0
        for tgt in pos_plan:
            tid = str(tgt["task_id"])
            g = labels_by_tid.get(tid) or set()
            if not g:
                zero_tgt_cnt += 1
                continue
            seal = seals.get(tid)
            if not seal or seal.get("sealed") is not True:
                unsealed_pos_cnt += 1
                continue
            sealed_pos_cnt += 1
            if tid not in c2_tids or (m, tid) not in man_by_mt:
                continue
            man = man_by_mt[(m, tid)]
            disp = list(man["displayed_candidate_ids"])
            idx_to_id = {i: cid for i, cid in enumerate(disp, start=1)}
            q_cands = {idx_to_id[c] for q in man["rendered_cs_questions"] for c in q["candidate_indices"] if c in idx_to_id}
            p0 = set(seal.get("canonical_p0") or [])
            fn_h = (g - p0) & q_cands
            fp_h = (p0 - g) & q_cands
            if fn_h or fp_h:
                def _f1_l(pr: set[str], gd: set[str]) -> float:
                    inter = len(pr & gd)
                    return (2.0 * inter) / (len(pr) + len(gd)) if inter else 0.0
                f1_gain_sum += _f1_l((p0 | fn_h) - fp_h, g) - _f1_l(p0, g)

        policy_denom = sealed_pos_cnt + unsealed_pos_cnt
        t9c_denom_rows.append({
            "model": m,
            "sealed_pos_denom": sealed_pos_cnt,
            "unsealed_pos_tasks": unsealed_pos_cnt,
            "zero_target_pos_tasks": zero_tgt_cnt,
            "policy_pos_denom": policy_denom,
            "q0_c2_f1_gain_sealed_pp": round(100.0 * f1_gain_sum / max(1, sealed_pos_cnt), 4),
            "q0_c2_f1_gain_policy_pp": round(100.0 * f1_gain_sum / max(1, policy_denom), 4),
        })

    denom_csv = host_output_dir / "t9c-policy-denom-check.csv"
    with denom_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(t9c_denom_rows[0].keys()))
        w.writeheader()
        w.writerows(t9c_denom_rows)

    passed = (
        total_c2_logical == 700
        and total_c2_physical == 654
        and rec_report["all_passed"]
        and hand_reg["passed"]
    )
    report = {
        "schema": "v515-t10a1-pilot-preflight-live-path-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "t9d_audit_sha256": sha256_file(t9d_audit_json),
        "sanitized_c2_csv_sha256": sha256_file(san_c2_csv),
        "cost_scenarios_csv_sha256": sha256_file(cost_csv),
        "c2_total_logical_arm_results": total_c2_logical,
        "c2_total_unique_physical_dispatches": total_c2_physical,
        "c2_unique_physical_by_model": c2_unique_runs,
        "fixed_common_smoke_summaries": fixed_common_summaries,
        "recovery_suite_all_passed": rec_report["all_passed"],
        "hand_calc_scoring_regression_passed": hand_reg["passed"],
        "t9c_policy_denom_recheck": t9c_denom_rows,
        "host_eval_sanity": eval_checks,
        "passed": passed,
    }
    write_json(public_output_dir / "pilot-preflight-live-path.json", report)
    return report


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T10a.1 live-path offline acceptance")
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--prompt-manifest", type=Path, required=True)
    parser.add_argument("--arms-text", type=Path, required=True)
    parser.add_argument("--t9d-audit", type=Path, required=True)
    parser.add_argument("--fact-refs", type=Path, required=True)
    parser.add_argument("--raw-t7c-oof-csv", type=Path, required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--host-output-dir", type=Path, required=True)
    parser.add_argument("--models", nargs="+", default=["deepseek-flash", "glm-5-3-flash"])
    parser.add_argument("--k", type=int, default=8)
    args = parser.parse_args()

    rep = run_t10a1_live_path_acceptance(
        stage1_root=args.stage1_root,
        prompt_manifest_jsonl=args.prompt_manifest,
        arms_text_jsonl=args.arms_text,
        t9d_audit_json=args.t9d_audit,
        fact_refs_jsonl=args.fact_refs,
        raw_t7c_oof_csv=args.raw_t7c_oof_csv,
        train_labels_path=args.train_labels,
        public_output_dir=args.public_output_dir,
        host_output_dir=args.host_output_dir,
        models=args.models,
        k=args.k,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if rep.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
