"""v5.3.2 Phase 3.4: Read-Only Paired 197-Task Replay (`parser_profile="v2.1"` vs `"v2.2"`).

Replays saved Phase 3 contracts & union candidate test IDs (zero live model calls, $0.00) under BOTH:
- `parser_profile="v2.1"` (delegating to frozen `public_v53` & `public_v53_verify`)
- `parser_profile="v2.2"` (running enhanced cross-file `test_modeler_v22` & `verifier_v22`)

Audits:
- Stage-by-stage 9-stage funnel delta (`v2.1 -> v2.2`)
- `resolution_source_totals` across `v2.2`
- `unknown_type_counts` across `v2.1` vs `v2.2`
- Zero-callsite `DISJOINT_SCOPE` / `SUPPORT_EXCLUSION` violation checks (`MUST == 0`)
- Every newly transitioned conflict / weak-assertion / exclusion pair (`false_origin_conflict_proof_count`)
- V0 -> V1..V4 task transitions (host-only file strictly on `/data2`, zero-label summary in `experiment-artifacts/`).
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

from public_v532 import model_tests_for_profile  # type: ignore
from public_v532_verify import run_machine_verification_for_profile  # type: ignore

from .multirepo_runner import FV_RUNTIME_DIR, now_utc, read_json, write_json
from .v532_phase31_audit import (
    DEFAULT_HOST_LABELS,
    DEFAULT_HOST_OUT,
    DEFAULT_PHASE21_ROOT,
    DEFAULT_PHASE3_ROOT,
    DEFAULT_STAGE1_ROOT,
    _find_scratch_dir,
    _load_latest_non_truncated_vr_and_vc,
)

DEFAULT_PUBLIC_REPLAY_OUT = REPO_ROOT / "experiment-artifacts/analysis/v532-phase34-replay/public"


def _tier_of_report(rep: dict[str, Any]) -> str:
    vm = rep.get("verification_metrics") or {}
    if int(vm.get("valid_weak_witness_count") or 0) > 0:
        return "V4"
    if int(vm.get("proven_conflict_formal_count") or vm.get("proven_conflict_count") or 0) > 0:
        return "V3"
    if int(vm.get("finite_sample_conflict_witness_count") or 0) > 0:
        return "V2"
    prs = rep.get("pair_results") or []
    if any(p.get("scope_status") in {"IN_SCOPE", "DISJOINT_SCOPE"} for p in prs):
        return "V1"
    return "V0"


def _resolve_stage1_task_dir(stage1_root: Path, tid: str) -> Path | None:
    for rel in (
        Path("tasks") / tid,
        Path("train157__A_stage1/tasks") / tid,
        Path("train_neg40__A_stage1/tasks") / tid,
    ):
        cand = stage1_root / rel
        if (cand / "workspace").is_dir():
            return cand
    return None


def _collect_task_replay_inputs(
    *,
    phase3_root: Path,
    phase21_root: Path,
    stage1_root: Path,
    tid: str,
) -> tuple[Path | None, dict[str, Any] | None, list[str], str]:
    tdir = _resolve_stage1_task_dir(stage1_root, tid)
    if tdir is None:
        return None, None, [], "missing_workspace"
    ws = tdir / "workspace"

    # Prefer F1_plus saved contract; fallback to F0_plus if F1_plus had no validated contract
    vc_doc: dict[str, Any] | None = None
    c_source = ""
    cand_ids: set[str] = set()

    for arm in ("F1_plus", "F0_plus", "F1", "F0"):
        sd = _find_scratch_dir(phase3_root, phase21_root, tid, arm)
        if not sd.is_dir():
            continue
        vr, vc = _load_latest_non_truncated_vr_and_vc(sd)
        if vc_doc is None and vc is not None and (vc.get("normalized_clauses") or vc.get("clauses")):
            vc_doc = vc
            c_source = arm
        if vr is not None:
            for pr in (vr.get("pair_results") or []):
                if pr.get("test_id"):
                    cand_ids.add(str(pr["test_id"]))
        # Also pull modeled candidate IDs from any saved test_models*.json
        for mf in sorted(sd.glob("*.json")):
            if "test_model" not in mf.name and "models" not in mf.name:
                continue
            try:
                mdoc = read_json(mf)
            except Exception:
                continue
            if isinstance(mdoc, dict) and isinstance(mdoc.get("test_models"), list):
                for tm in mdoc["test_models"]:
                    if isinstance(tm, dict) and tm.get("test_id"):
                        cand_ids.add(str(tm["test_id"]))

    if vc_doc is None:
        return ws, None, sorted(cand_ids), "no_saved_contract"
    return ws, vc_doc, sorted(cand_ids), c_source


def _sum_funnel(acc: dict[str, Any], funnel: dict[str, Any]) -> None:
    for k in (
        "clauses_total",
        "clauses_formalizable_p0_p1",
        "stage1_atomic_pairs",
        "stage2_formalizable_pairs",
        "stage3_target_callsite_found_pairs",
        "stage4_in_change_scope_pairs",
        "stage5_assertion_origin_bound_pairs",
        "stage5b_assertion_semantics_modeled_pairs",
        "stage6_old_behavior_consistent_pairs",
        "stage7_new_spec_satisfiable_pairs",
        "stage8_compatible_new_behavior_pairs",
        "stage9_valid_weak_assertion_witness_pairs",
    ):
        acc[k] = acc.get(k, 0) + int(funnel.get(k) or 0)
    br_acc = acc.setdefault("branches_and_drops", {})
    for bk, bv in (funnel.get("branches_and_drops") or {}).items():
        br_acc[bk] = br_acc.get(bk, 0) + int(bv or 0)


def _pair_key(p: dict[str, Any]) -> tuple[str, str]:
    return (str(p.get("clause_id") or ""), str(p.get("test_id") or ""))


def _is_meaningful_verdict(p: dict[str, Any]) -> bool:
    return (
        p.get("conflict_status") in {"PROVEN_CONFLICT", "FINITE_SAMPLE_CONFLICT_WITNESS"}
        or p.get("weak_assertion_status") == "WEAK_ASSERTION"
        or p.get("caller_preserved_status") == "PRESERVED_COUNTEREVIDENCE"
    )


def run_paired_replay_197(
    *,
    phase3_root: Path = DEFAULT_PHASE3_ROOT,
    phase21_root: Path = DEFAULT_PHASE21_ROOT,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    host_labels_path: Path = DEFAULT_HOST_LABELS,
    public_out_dir: Path = DEFAULT_PUBLIC_REPLAY_OUT,
    host_out_dir: Path = DEFAULT_HOST_OUT,
    limit: int | None = None,
    use_z3: bool = True,
) -> dict[str, Any]:
    """Execute read-only paired `v2.1` vs `v2.2` replay across all 197 saved Phase 3 tasks."""
    runs_jsonl = phase3_root / "execution/factorial-runs-all197.jsonl"
    rows = [json.loads(line) for line in runs_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
    if limit is not None:
        rows = rows[:limit]

    labels_doc = read_json(host_labels_path) if host_labels_path.is_file() else {}
    gold_by_tid = {
        str(k): set(v.get("gold_testcases") or [])
        for k, v in (labels_doc.get("tasks") or labels_doc).items()
        if isinstance(v, dict)
    }

    rt_dir = str(FV_RUNTIME_DIR) if (use_z3 and FV_RUNTIME_DIR.is_dir()) else None

    funnel_acc: dict[str, dict[str, Any]] = {"v2.1": {}, "v2.2": {}}
    unk_acc: dict[str, Counter[str]] = {"v2.1": Counter(), "v2.2": Counter()}
    res_src_acc: Counter[str] = Counter()
    tier_counts: dict[str, Counter[str]] = {"v2.1": Counter(), "v2.2": Counter()}
    tier_transitions: Counter[str] = Counter()
    tier_counts_pos: dict[str, Counter[str]] = {"v2.1": Counter(), "v2.2": Counter()}

    zero_cs_disjoint = {"v2.1": 0, "v2.2": 0}
    zero_cs_excl = {"v2.1": 0, "v2.2": 0}
    tasks_with_contract = 0
    tasks_with_candidates = 0
    tasks_skipped: Counter[str] = Counter()
    modeled_methods = {"v2.1": 0, "v2.2": 0}
    origin_bound_methods = {"v2.1": 0, "v2.2": 0}
    origin_sem_methods = {"v2.1": 0, "v2.2": 0}

    newly_transitioned_verdicts_host: list[dict[str, Any]] = []
    newly_transitioned_verdicts_public: list[dict[str, Any]] = []
    false_origin_conflict_proof_count = 0
    conservation_failures = {"v2.1": 0, "v2.2": 0}

    for row in rows:
        tid = str(row["task_id"])
        gold = gold_by_tid.get(tid, set())
        is_pos = len(gold) > 0
        ws, vc_doc, cand_ids, c_src = _collect_task_replay_inputs(
            phase3_root=phase3_root,
            phase21_root=phase21_root,
            stage1_root=stage1_root,
            tid=tid,
        )
        if ws is None or vc_doc is None:
            tasks_skipped[c_src] += 1
            continue
        tasks_with_contract += 1
        if not cand_ids:
            tasks_skipped["no_candidates"] += 1
            continue
        tasks_with_candidates += 1

        reps: dict[str, dict[str, Any]] = {}
        mods: dict[str, dict[str, Any]] = {}
        for prof in ("v2.1", "v2.2"):
            m_doc = model_tests_for_profile(
                repo_root=ws,
                raw_test_ids=cand_ids,
                contract_doc=vc_doc,
                parser_profile=prof,
            )
            rep = run_machine_verification_for_profile(
                contract_doc=vc_doc,
                test_models_doc=m_doc,
                runtime_dir=rt_dir,
                parser_profile=prof,
            )
            mods[prof] = m_doc
            reps[prof] = rep

            mm = m_doc.get("modeling_metrics") or {}
            modeled_methods[prof] += int(mm.get("modeled_method_count") or 0)
            origin_bound_methods[prof] += int(mm.get("origin_bound_method_count") or 0)
            origin_sem_methods[prof] += int(mm.get("origin_semantics_modeled_method_count") or 0)
            if prof == "v2.2":
                for sk, sv in (mm.get("resolution_source_totals") or {}).items():
                    res_src_acc[str(sk)] += int(sv or 0)

            _sum_funnel(funnel_acc[prof], rep.get("verification_funnel") or {})
            if not (rep.get("verification_funnel") or {}).get("conservation_ok", True):
                conservation_failures[prof] += 1
            for uk, uv in (rep.get("unknown_type_counts") or {}).items():
                unk_acc[prof][str(uk)] += int(uv or 0)

            vm = rep.get("verification_metrics") or {}
            zero_cs_disjoint[prof] += int(vm.get("zero_callsite_disjoint_violation_count") or 0)
            for p_res in (rep.get("pair_results") or []):
                if (
                    p_res.get("caller_preserved_status") == "PRESERVED_COUNTEREVIDENCE"
                    and p_res.get("scope_status") == "DISJOINT_SCOPE"
                    and (p_res.get("witness") or {}).get("resolved_callsite_count", 0) == 0
                ):
                    zero_cs_excl[prof] += 1

            tier = _tier_of_report(rep)
            tier_counts[prof][tier] += 1
            if is_pos:
                tier_counts_pos[prof][tier] += 1

        t21 = _tier_of_report(reps["v2.1"])
        t22 = _tier_of_report(reps["v2.2"])
        tier_transitions[f"{t21}->{t22}"] += 1

        # Compare pair-level transitions into strong/meaningful verdicts
        p21_map = {_pair_key(p): p for p in (reps["v2.1"].get("pair_results") or [])}
        p22_map = {_pair_key(p): p for p in (reps["v2.2"].get("pair_results") or [])}

        # Map test_id -> resolution sources in v2.2 model
        tm_sources: dict[str, list[str]] = {}
        for tm in (mods["v2.2"].get("test_models") or []):
            srcs = sorted({
                str(cs.get("resolution_source") or "direct")
                for inst in (tm.get("execution_instances") or [])
                for cs in (inst.get("target_callsites") or [])
            })
            tm_sources[str(tm["test_id"])] = srcs

        for key, p22 in p22_map.items():
            p21 = p21_map.get(key)
            if p21 is None:
                continue
            was_m = _is_meaningful_verdict(p21)
            now_m = _is_meaningful_verdict(p22)
            if now_m and not was_m:
                cid_k, tid_k = key
                is_gold_t = tid_k in gold
                pub_rec = {
                    "task_id": tid,
                    "clause_id": cid_k,
                    "test_id": tid_k,
                    "contract_source": c_src,
                    "v21_stage": p21.get("funnel_stage"),
                    "v22_stage": p22.get("funnel_stage"),
                    "v22_conflict_status": p22.get("conflict_status"),
                    "v22_weak_status": p22.get("weak_assertion_status"),
                    "v22_preserved_status": p22.get("caller_preserved_status"),
                    "v22_proof_scope": p22.get("proof_scope"),
                    "v22_resolution_sources": tm_sources.get(tid_k, []),
                }
                newly_transitioned_verdicts_public.append(pub_rec)
                newly_transitioned_verdicts_host.append({
                    **pub_rec,
                    "is_positive_task": is_pos,
                    "is_gold_test": is_gold_t,
                })
                # Flag any provenance-origin anomaly where a proof claims no resolved callsite
                if p22.get("conflict_status") == "PROVEN_CONFLICT" and not (p22.get("four_step_trace") or {}).get("callsite_line"):
                    if (p22.get("four_step_trace") or {}).get("mechanism") != "xfail_marker_flip":
                        false_origin_conflict_proof_count += 1

    public_summary = {
        "schema": "v532-phase34-paired-replay-summary-public-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "z3_runtime_used": rt_dir is not None,
        "tasks_evaluated_total": len(rows),
        "tasks_with_contract": tasks_with_contract,
        "tasks_with_candidates": tasks_with_candidates,
        "tasks_skipped": dict(sorted(tasks_skipped.items())),
        "modeled_methods": modeled_methods,
        "origin_bound_methods": origin_bound_methods,
        "origin_semantics_modeled_methods": origin_sem_methods,
        "resolution_source_totals_v22": dict(sorted(res_src_acc.items())),
        "funnel_totals": funnel_acc,
        "conservation_failures": conservation_failures,
        "unknown_type_counts": {k: dict(sorted(v.items())) for k, v in unk_acc.items()},
        "tier_counts_all": {k: dict(sorted(v.items())) for k, v in tier_counts.items()},
        "tier_transitions_all": dict(sorted(tier_transitions.items())),
        "zero_callsite_disjoint_violations": zero_cs_disjoint,
        "zero_callsite_support_exclusions": zero_cs_excl,
        "false_origin_conflict_proof_count": false_origin_conflict_proof_count,
        "newly_transitioned_verdict_count": len(newly_transitioned_verdicts_public),
        "newly_transitioned_verdicts_sample": newly_transitioned_verdicts_public[:50],
    }

    host_report = {
        **public_summary,
        "schema": "v532-phase34-paired-replay-host-v1",
        "tier_counts_positive": {k: dict(sorted(v.items())) for k, v in tier_counts_pos.items()},
        "newly_transitioned_verdicts_all": newly_transitioned_verdicts_host,
        "newly_transitioned_gold_breakdown": {
            "total": len(newly_transitioned_verdicts_host),
            "gold_test": sum(1 for r in newly_transitioned_verdicts_host if r["is_gold_test"]),
            "non_gold_test": sum(1 for r in newly_transitioned_verdicts_host if not r["is_gold_test"]),
        },
    }

    public_out_dir.mkdir(parents=True, exist_ok=True)
    host_out_dir.mkdir(parents=True, exist_ok=True)
    write_json(public_out_dir / "paired-replay-summary.json", public_summary)
    write_json(host_out_dir / "paired-replay-197.json", host_report)
    return host_report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--phase3-root", type=Path, default=DEFAULT_PHASE3_ROOT)
    parser.add_argument("--phase21-root", type=Path, default=DEFAULT_PHASE21_ROOT)
    parser.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    parser.add_argument("--host-labels", type=Path, default=DEFAULT_HOST_LABELS)
    parser.add_argument("--public-out", type=Path, default=DEFAULT_PUBLIC_REPLAY_OUT)
    parser.add_argument("--host-out", type=Path, default=DEFAULT_HOST_OUT)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--no-z3", action="store_true")
    args = parser.parse_args()

    rep = run_paired_replay_197(
        phase3_root=args.phase3_root,
        phase21_root=args.phase21_root,
        stage1_root=args.stage1_root,
        host_labels_path=args.host_labels,
        public_out_dir=args.public_out,
        host_out_dir=args.host_out,
        limit=args.limit,
        use_z3=not args.no_z3,
    )
    print(
        json.dumps(
            {
                "tasks_with_candidates": rep["tasks_with_candidates"],
                "stage3_v21": rep["funnel_totals"]["v2.1"].get("stage3_target_callsite_found_pairs", 0),
                "stage3_v22": rep["funnel_totals"]["v2.2"].get("stage3_target_callsite_found_pairs", 0),
                "stage5_v21": rep["funnel_totals"]["v2.1"].get("stage5_assertion_origin_bound_pairs", 0),
                "stage5_v22": rep["funnel_totals"]["v2.2"].get("stage5_assertion_origin_bound_pairs", 0),
                "zero_callsite_disjoint_violations": rep["zero_callsite_disjoint_violations"],
                "zero_callsite_support_exclusions": rep["zero_callsite_support_exclusions"],
                "false_origin_conflict_proof_count": rep["false_origin_conflict_proof_count"],
                "tier_counts_positive": rep["tier_counts_positive"],
                "newly_transitioned_gold_breakdown": rep["newly_transitioned_gold_breakdown"],
            },
            indent=2,
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
