"""v5.3 Phase 2.1 Offline Replay & Soundness Auditor (`experiment/openspec_routed/v53_phase21_replay.py`).

Replays upgraded `public_v53` (`v2.1` test modeler) + `public_v53_verify` (`v2.1` 4-step verifier &
9-stage funnel) + `extract_v53_scratch_telemetry` (`Fix C` multi-round content-hash reconciliation)
read-only against saved Phase 2 `/scratch` artifacts (`0` live model calls, `0` writes to saved Phase 2 dir).
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_v53 import SPEC_ENGINE_VERSION, model_tests_for_contract  # type: ignore
from public_v53_verify import VERIFY_ENGINE_VERSION, run_machine_verification  # type: ignore

from .multirepo_runner import now_utc, read_json, write_json
from .v53_factorial_runner import FV_RUNTIME_DIR, extract_v53_scratch_telemetry


def replay_saved_factorial_experiment(
    *,
    saved_exp_root: Path,
    stage1_model_root: Path,
    out_report_json: Path | None = None,
) -> dict[str, Any]:
    """Run read-only multi-round telemetry audit & v2.1 modeler/verifier replay over a saved v5.3 run directory."""
    plan = read_json(saved_exp_root / "materials/factorial-plan.json")
    runs_jsonl = saved_exp_root / "execution/factorial-runs.jsonl"
    rows = {
        str(r["task_id"]): r
        for r in (json.loads(ln) for ln in runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    workspaces_by_tid: dict[str, Path] = {}
    for it in plan.get("items") or []:
        tid = str(it["task_id"])
        s1_dir = Path(it["stage1_task_dir"])
        ws = s1_dir / "workspace"
        if not ws.is_dir():
            ws = stage1_model_root / "tasks" / tid / "workspace"
        workspaces_by_tid[tid] = ws

    runtime_dir = str(FV_RUNTIME_DIR) if FV_RUNTIME_DIR.is_dir() else None

    # 1. Re-account saved Phase-2 artifacts with upgraded multi-round Fix C telemetry (read-only!)
    saved_reaccounted = {
        "total_saved_vr_files": 0,
        "total_unique_vr_hashes": 0,
        "total_duplicate_vr_files": 0,
        "total_cli_verify_events": 0,
        "zero_callsite_disjoint_violations": 0,
        "zero_callsite_support_exclusions": 0,
        "by_arm_origin_rate": {},
    }
    arm_orig_num: Counter[str] = Counter()
    arm_orig_den: Counter[str] = Counter()

    # 2. Replay v2.1 modeler + v2.1 verifier on exact saved contracts & candidate test lists
    replay_totals = {
        "runs_replayed": 0,
        "plus_runs_replayed": 0,
        "zero_callsite_disjoint_violations": 0,
        "zero_callsite_support_exclusions": 0,
        "proven_conflict_formal_count": 0,
        "finite_sample_conflict_witness_count": 0,
        "hypothetical_conflict_no_old_model_count": 0,
        "valid_weak_witness_count": 0,
        "preserved_counterevidence_count": 0,
        "unknown_count": 0,
        "funnel_conservation_failures": 0,
    }
    replay_funnel_sum: Counter[str] = Counter()
    replay_drops_sum: Counter[str] = Counter()
    replay_orig_num: Counter[str] = Counter()
    replay_orig_sem_num: Counter[str] = Counter()
    replay_orig_den: Counter[str] = Counter()
    notable_transitions: list[dict[str, Any]] = []

    for tid in sorted(rows.keys()):
        ws = workspaces_by_tid[tid]
        for arm in ("F0", "F0_plus", "F1", "F1_plus"):
            ar = rows[tid]["arms"][arm]
            sc = saved_exp_root / "execution/runs" / tid / arm / "scratch"
            t_re = extract_v53_scratch_telemetry(sc, ar.get("final_pred") or [])

            saved_reaccounted["total_saved_vr_files"] += t_re["saved_verification_report_file_count"]
            saved_reaccounted["total_unique_vr_hashes"] += t_re["unique_verification_report_hash_count"]
            saved_reaccounted["total_duplicate_vr_files"] += t_re["duplicate_saved_report_files_deduplicated"]
            saved_reaccounted["total_cli_verify_events"] += t_re["verifier_invocation_count"]
            saved_reaccounted["zero_callsite_disjoint_violations"] += t_re["zero_callsite_disjoint_violation_count"]
            saved_reaccounted["zero_callsite_support_exclusions"] += t_re["zero_callsite_support_exclusion_count"]
            arm_orig_num[arm] += t_re["origin_bound_method_count"]
            arm_orig_den[arm] += t_re["searched_candidate_method_count"]

            # Collect latest validated contract + union of all modeled candidate test IDs from saved `/scratch`
            c_files = sorted(
                (p for p in sc.glob("*.json") if p.is_file()),
                key=lambda p: (p.stat().st_mtime, p.name),
            )
            latest_contract: dict[str, Any] | None = None
            cand_test_ids: set[str] = set()
            old_per_test_rec: dict[str, str] = {}
            for jf in c_files:
                try:
                    d = read_json(jf)
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                sch = str(d.get("schema") or "")
                if sch.startswith("v53-local-contract-"):
                    latest_contract = d
                elif sch.startswith("v53-test-semantic-model-") or isinstance(d.get("test_models"), list):
                    for m in d.get("test_models") or []:
                        if isinstance(m, dict) and m.get("test_id"):
                            cand_test_ids.add(str(m["test_id"]))
                elif sch.startswith("v53-machine-verification-report-"):
                    for tk, tv in (d.get("per_test_summary") or {}).items():
                        if isinstance(tv, dict):
                            old_per_test_rec[str(tk)] = str(tv.get("overall_recommendation") or "")

            tlog = sc / ".v53_telemetry.jsonl"
            if tlog.is_file():
                for ln in tlog.read_text(encoding="utf-8", errors="replace").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        ev = json.loads(ln)
                        if ev.get("event") == "model_tests":
                            cand_test_ids.update(str(x) for x in (ev.get("modeled_test_ids") or []))
                    except Exception:
                        pass

            if latest_contract is None or not ws.is_dir():
                continue

            replay_totals["runs_replayed"] += 1
            new_models = model_tests_for_contract(
                repo_root=ws,
                raw_test_ids=sorted(cand_test_ids),
                contract_doc=latest_contract,
            )
            mm = new_models["modeling_metrics"]
            replay_orig_num[arm] += mm["origin_bound_method_count"]
            replay_orig_sem_num[arm] += mm["origin_semantics_modeled_method_count"]
            replay_orig_den[arm] += mm["modeled_method_count"]

            if arm in {"F0_plus", "F1_plus"}:
                replay_totals["plus_runs_replayed"] += 1
                new_vr = run_machine_verification(
                    contract_doc=latest_contract,
                    test_models_doc=new_models,
                    runtime_dir=runtime_dir,
                )
                vm = new_vr["verification_metrics"]
                vf = new_vr["verification_funnel"]
                if not vf.get("conservation_ok"):
                    replay_totals["funnel_conservation_failures"] += 1

                replay_totals["zero_callsite_disjoint_violations"] += vm["zero_callsite_disjoint_violation_count"]
                replay_totals["proven_conflict_formal_count"] += vm["proven_conflict_formal_count"]
                replay_totals["finite_sample_conflict_witness_count"] += vm["finite_sample_conflict_witness_count"]
                replay_totals["hypothetical_conflict_no_old_model_count"] += vm["hypothetical_conflict_no_old_model_count"]
                replay_totals["valid_weak_witness_count"] += vm["valid_weak_witness_count"]
                replay_totals["preserved_counterevidence_count"] += vm["preserved_counterevidence_count"]
                replay_totals["unknown_count"] += vm["unknown_count"]

                for fk, fv in vf.items():
                    if isinstance(fv, int) and not isinstance(fv, bool):
                        replay_funnel_sum[fk] += fv
                for dk, dv in (vf.get("branches_and_drops") or {}).items():
                    replay_drops_sum[dk] += int(dv)

                # Verify zero-callsite tests never receive SUPPORT_EXCLUSION in replay
                zero_cs_tids = {
                    m["test_id"]
                    for m in new_models["test_models"]
                    if not [
                        cs for inst in m["execution_instances"]
                        for cs in inst["target_callsites"]
                        if cs.get("binding_status") == "RESOLVED"
                    ]
                }
                for tk, pts in new_vr["per_test_summary"].items():
                    new_rec = pts["overall_recommendation"]
                    if new_rec == "SUPPORT_EXCLUSION" and tk in zero_cs_tids:
                        replay_totals["zero_callsite_support_exclusions"] += 1
                    old_rec = old_per_test_rec.get(tk)
                    if old_rec and old_rec != new_rec:
                        notable_transitions.append({
                            "task_id": tid,
                            "arm": arm,
                            "test_id": tk,
                            "old_recommendation": old_rec,
                            "new_recommendation": new_rec,
                        })

    for a in ("F0", "F0_plus", "F1", "F1_plus"):
        saved_reaccounted["by_arm_origin_rate"][a] = {
            "origin_bound_methods": arm_orig_num[a],
            "searched_methods": arm_orig_den[a],
            "rate": round(arm_orig_num[a] / arm_orig_den[a], 4) if arm_orig_den[a] else 0.0,
        }

    replay_origin_by_arm = {
        a: {
            "origin_bound_methods": replay_orig_num[a],
            "origin_semantics_modeled_methods": replay_orig_sem_num[a],
            "modeled_methods": replay_orig_den[a],
            "origin_resolution_rate": round(replay_orig_num[a] / replay_orig_den[a], 4) if replay_orig_den[a] else 0.0,
            "origin_semantics_modeled_rate": round(replay_orig_sem_num[a] / replay_orig_den[a], 4) if replay_orig_den[a] else 0.0,
        }
        for a in ("F0", "F0_plus", "F1", "F1_plus")
    }

    report = {
        "schema": "v53-phase21-offline-replay-v1",
        "replayed_at": now_utc(),
        "live_model_calls_made": 0,
        "spec_engine_version": SPEC_ENGINE_VERSION,
        "verify_engine_version": VERIFY_ENGINE_VERSION,
        "saved_experiment_root": str(saved_exp_root),
        "phase2_saved_multiround_reaccounting": saved_reaccounted,
        "phase21_replay_totals": replay_totals,
        "phase21_replay_origin_by_arm": replay_origin_by_arm,
        "phase21_replay_9stage_funnel_totals": dict(replay_funnel_sum),
        "phase21_replay_branches_and_drops": dict(replay_drops_sum),
        "recommendation_transitions_count": len(notable_transitions),
        "sample_recommendation_transitions": notable_transitions[:40],
    }
    if out_report_json is not None:
        write_json(out_report_json, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--saved-exp-root", type=Path, required=True)
    parser.add_argument("--stage1-model-root", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    rep = replay_saved_factorial_experiment(
        saved_exp_root=args.saved_exp_root,
        stage1_model_root=args.stage1_model_root,
        out_report_json=args.out,
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
