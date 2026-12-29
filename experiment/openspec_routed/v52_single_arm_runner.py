"""v5.2 Phase 2 (T13c): Single-arm selective Stage-2 runner & full paired evaluator.

Reuses `v51_pair_runner`'s battle-tested isolated read-only Codex Docker sandbox, subnet slot
management (`10.246.<slot>.0/24` / `10.247.<slot>.0/24`), and missing-token `None` semantics
without touching any `v5.1 / v5.1.5` multi-arm runner behavior.

Key Guarantees:
- Fail-closed preflight (`--authorize-live-models` required for live container execution).
- Two-phase atomic ledger (`DISPATCHED` -> `COMPLETED`) with `fcntl.flock` concurrency guard
  and `PENDING_RECONCILIATION` protection on interrupted dispatches.
- Applies `parse_v52_structured_delta` + `apply_v52_structured_delta` (logging BOTH
  `p1_structured_only` and `p1` post-`T12c` static necessity verification), falling back
  deterministically `p1 = canonical_p0` on any container or JSON error while retaining all
  tasks in evaluation denominators.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import csv
import hashlib
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any

from .model_profiles import resolve_model_profile, resolve_secret_file
from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_pair_runner import (
    ArmExecutorFn,
    _acquire_runner_lock,
    _atomic_write_json,
    _default_container_arm_executor,
    _is_strict_int,
    _normalize_usage,
    _prepare_stage2_runtime_bundle,
    _validate_slot_range,
    check_stage2_runtime,
)
from .v51_paired_stage2 import (
    ALLOWED_TRAIN_DATASETS,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
)
from .v52_loro_eval import (
    DEFAULT_PHASE0_DIR,
    DEFAULT_PHASE1_DIR,
    DEFAULT_TRAIN_LABELS,
    _paired_bootstrap_ci,
    _set_prf,
    _write_csv,
)
from .v52_state_features import (
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    load_cached_source_index_payload,
)
from .v52_structured_contract import (
    ALLOWED_ROUTED_EVIDENCE_ARMS,
    V52_CONTRACT_VERSION,
    V52_EVIDENCE_MODE,
    V52_PLAN_SCHEMA,
    V52_SINGLE_ARM,
    apply_v52_structured_delta,
    parse_v52_structured_delta,
    verify_assembled_v52_single_arm_prompt,
)

RATES_PER_1M: dict[str, tuple[float, float, float]] = {
    "deepseek-flash": (0.28, 0.028, 0.42),
    "glm-5-3-flash": (0.15, 0.030, 0.45),
}
ALLOWED_DEV_OOS_DATASETS: frozenset[str] = frozenset({"dev_pos33", "dev_neg30"})


def preflight_v52_single_arm_run(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    max_runs: int,
    max_parallel: int = 1,
    slot_base: int = 10,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    require_credentials: bool = False,
    allow_dev_oos: bool = False,
) -> dict[str, Any]:
    """Fail-closed preflight validating `v52-plan.json`, prompt SHA-256s, T9d binding, budget cap, and credentials."""
    if not _is_strict_int(max_runs) or max_runs <= 0:
        raise ValueError(f"max_runs must be a positive integer, got {max_runs!r}")
    _validate_slot_range(slot_base, max_parallel)

    if not plan_path.is_file():
        raise FileNotFoundError(f"Missing v52-plan.json: {plan_path}")
    if not pilot_ids_path.is_file():
        raise FileNotFoundError(f"Missing pilot-ids.json: {pilot_ids_path}")

    actual_plan_sha = sha256_file(plan_path)
    if expected_plan_sha256 and actual_plan_sha != expected_plan_sha256:
        raise RuntimeError(f"v52-plan.json SHA-256 mismatch: expected {expected_plan_sha256}, got {actual_plan_sha}")

    actual_pilot_sha = sha256_file(pilot_ids_path)
    if expected_pilot_ids_sha256 and actual_pilot_sha != expected_pilot_ids_sha256:
        raise RuntimeError(f"pilot-ids.json SHA-256 mismatch: expected {expected_pilot_ids_sha256}, got {actual_pilot_sha}")

    spec = resolve_model_profile(model_profile)
    plan = read_json(plan_path)
    if plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(f"Model profile mismatch: plan has {plan.get('model_profile')!r}, requested {spec.profile_name!r}")
    if plan.get("schema") != V52_PLAN_SCHEMA:
        raise RuntimeError(f"Unsupported plan schema: {plan.get('schema')!r} (expected {V52_PLAN_SCHEMA!r})")
    if plan.get("evidence_mode") != V52_EVIDENCE_MODE:
        raise RuntimeError(f"Unsupported evidence_mode: {plan.get('evidence_mode')!r}")
    if plan.get("contract_version") != V52_CONTRACT_VERSION:
        raise RuntimeError(f"Unsupported contract_version: {plan.get('contract_version')!r}")
    if list(plan.get("arms") or []) != [V52_SINGLE_ARM]:
        raise RuntimeError(f"Expected single arm [{V52_SINGLE_ARM!r}], got {plan.get('arms')}")

    t9d_p = Path(str(plan.get("t9d_audit_path") or ""))
    if not t9d_p.is_file():
        raise FileNotFoundError(f"Missing bound T9d delivery audit report: {t9d_p}")
    if sha256_file(t9d_p) != plan.get("t9d_audit_sha256"):
        raise RuntimeError("T9d delivery audit report SHA-256 mismatch")
    t9d_doc = read_json(t9d_p)
    if t9d_doc.get("passed") is not True or int(t9d_doc.get("failed_configs") or 0) != 0:
        raise RuntimeError("Bound T9d delivery audit report did not pass")
    if str(t9d_doc.get("arms_text_sha256") or "") != str(plan.get("arms_text_sha256") or ""):
        raise RuntimeError("Bound arms_text_sha256 mismatch with T9d delivery audit report")

    pilot_ids = read_json(pilot_ids_path)
    if not isinstance(pilot_ids, list) or not pilot_ids or any(not isinstance(x, str) or not x for x in pilot_ids):
        raise ValueError("pilot-ids.json must be a non-empty JSON list of task ID strings")
    if len(pilot_ids) != len(set(pilot_ids)):
        raise ValueError("Duplicate task IDs detected in pilot-ids.json")

    if len(pilot_ids) > max_runs:
        raise RuntimeError(f"Budget cap exceeded: {len(pilot_ids)} tasks > max_runs={max_runs}")

    if require_credentials:
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file for {spec.profile_name}: {secret}")

    items_by_tid: dict[str, dict[str, Any]] = {}
    for it in plan.get("items") or []:
        tid = it.get("task_id")
        if not isinstance(tid, str) or not tid:
            raise RuntimeError(f"Invalid task_id in plan: {tid!r}")
        if tid in items_by_tid:
            raise ValueError(f"Duplicate task_id {tid!r} in {plan_path}")
        items_by_tid[tid] = it

    materials_dir = plan_path.parent
    validated_items: list[dict[str, Any]] = []
    for tid in pilot_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Pilot task_id {tid!r} not found in {plan_path}")
        it = items_by_tid[tid]
        dset = str(it.get("dataset") or "")
        allowed_dsets = (
            (set(ALLOWED_TRAIN_DATASETS) | set(ALLOWED_DEV_OOS_DATASETS))
            if allow_dev_oos
            else set(ALLOWED_TRAIN_DATASETS)
        )
        if dset not in allowed_dsets:
            raise RuntimeError(f"Illegal dataset partition {dset!r} for {tid}; allowed={sorted(allowed_dsets)}")
        if str(it.get("routed_evidence_arm") or "") not in ALLOWED_ROUTED_EVIDENCE_ARMS:
            raise RuntimeError(f"Illegal routed_evidence_arm for {tid}: {it.get('routed_evidence_arm')!r}")
        p0_bytes = json.dumps(list(it.get("canonical_p0") or []), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if hashlib.sha256(p0_bytes).hexdigest() != it.get("p0_sha256"):
            raise RuntimeError(f"p0_sha256 mismatch for {tid}")
        vres = verify_assembled_v52_single_arm_prompt(item=it, materials_dir=materials_dir)
        if not vres["ok"]:
            raise RuntimeError(f"v5.2 prompt preflight failed for {tid}: " + "; ".join(vres["errors"][:5]))

        ws = Path(it["stage1_task_dir"]) / "workspace"
        if not ws.is_dir():
            raise FileNotFoundError(f"Missing base workspace for {tid}: {ws}")
        tmd = Path(it["stage1_task_dir"]) / "experiment-inputs/task.md"
        if not tmd.is_file() or sha256_file(tmd) != it.get("task_md_sha256"):
            raise RuntimeError(f"task.md missing or SHA-256 mismatch for {tid}")
        pf = materials_dir / f"arm_{V52_SINGLE_ARM}" / "tasks" / tid / "prompt.txt"
        validated_items.append({**it, "_prompt_path": pf, "_workspace": ws, "_task_md_path": tmd})

    return {
        "status": "PREFLIGHT_PASS",
        "plan_schema": V52_PLAN_SCHEMA,
        "contract_version": V52_CONTRACT_VERSION,
        "evidence_mode": V52_EVIDENCE_MODE,
        "arms": [V52_SINGLE_ARM],
        "plan_sha256": actual_plan_sha,
        "pilot_ids_sha256": actual_pilot_sha,
        "model_profile": spec.profile_name,
        "pilot_task_count": len(validated_items),
        "planned_arm_runs": len(validated_items),
        "planned_unique_physical_runs": len(validated_items),
        "max_runs": max_runs,
        "items": validated_items,
    }


def _build_v52_fingerprint(
    *,
    pre: dict[str, Any],
    item: dict[str, Any],
    enable_t12c_v2_w6_contract: bool = False,
) -> dict[str, Any]:
    fp = {
        "schema": pre["plan_schema"],
        "contract_version": pre["contract_version"],
        "evidence_mode": pre["evidence_mode"],
        "task_id": item["task_id"],
        "arm": V52_SINGLE_ARM,
        "routed_evidence_arm": item["routed_evidence_arm"],
        "model_profile": pre["model_profile"],
        "plan_sha256": pre["plan_sha256"],
        "pilot_ids_sha256": pre["pilot_ids_sha256"],
        "p0_sha256": item["p0_sha256"],
        "prompt_sha256": item["prompt_sha256_by_arm"][V52_SINGLE_ARM],
        "base_sha": item.get("base_sha"),
        "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
        "timeout_seconds": TIMEOUT_SECONDS_S2,
    }
    if enable_t12c_v2_w6_contract:
        fp["t12c_v2_w6_contract"] = True
    if item.get("allow_remove") is False:
        fp["allow_remove"] = False
    if bool(item.get("enable_extension_host_allowance", False)):
        fp["extension_host_allowance"] = True
    return fp


def execute_v52_single_arm(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    output_dir: Path,
    max_runs: int = 110,
    max_parallel: int = 4,
    slot_base: int = 10,
    authorize_live: bool = False,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    public_features_jsonl: Path | None = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path | None = DEFAULT_SOURCE_INDEX_CACHE,
    allow_dev_oos: bool = False,
    enable_t12c_v2_w6_contract: bool = False,
    executor_fn: ArmExecutorFn | None = None,
) -> dict[str, Any]:
    """Run (or preflight-only) single-arm `v5.2` Stage-2 verification with atomic ledger resume."""
    pre = preflight_v52_single_arm_run(
        plan_path=plan_path,
        pilot_ids_path=pilot_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        max_parallel=max_parallel,
        slot_base=slot_base,
        expected_plan_sha256=expected_plan_sha256,
        expected_pilot_ids_sha256=expected_pilot_ids_sha256,
        require_credentials=(authorize_live and executor_fn is None),
        allow_dev_oos=allow_dev_oos,
    )
    if not authorize_live:
        return {
            **{k: v for k, v in pre.items() if k != "items"},
            "dispatched_arm_runs": 0,
            "dispatched_unique_physical_runs": 0,
            "note": "Preflight passed. Pass --authorize-live-models to dispatch v5.2 Stage-2 runs.",
        }

    # Pre-load optional D-layer structural features for triggered tasks ONLY (fast & small memory)
    pilot_tids_set = {it["task_id"] for it in pre["items"]}
    d_feats_by_tid: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    if public_features_jsonl is not None and public_features_jsonl.is_file():
        with public_features_jsonl.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if not ln.strip():
                    continue
                o = json.loads(ln)
                if str(o.get("model_profile")) == pre["model_profile"] and str(o.get("task_id")) in pilot_tids_set:
                    tid_o = str(o["task_id"])
                    d_feats_by_tid[tid_o][str(o["test_id"])] = o
                    if o.get("tree_sha256"):
                        tree_by_tid[tid_o] = str(o["tree_sha256"])

    with _acquire_runner_lock(output_dir):
        ledger_dir = output_dir / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        runtime_bundle = (
            _prepare_stage2_runtime_bundle(output_dir / "runtime-bundle", model_profile)
            if executor_fn is None
            else {}
        )
        run_fn = executor_fn or _default_container_arm_executor

        slots: queue.Queue[int] = queue.Queue()
        want_ring = max(16, max_parallel * 2) if (executor_fn is None and slot_base + max(16, max_parallel * 2) <= 250) else max(1, max_parallel)
        _validate_slot_range(slot_base, want_ring)
        live_slot_count = want_ring
        for s in range(live_slot_count):
            slots.put(slot_base + s)

        state_lock = threading.Lock()
        infra_abort_reason: str | None = None

        def _acquire_slot() -> int:
            while True:
                with state_lock:
                    if infra_abort_reason is not None:
                        raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")
                    if live_slot_count <= 0:
                        raise RuntimeError("All Stage-2 Docker subnet slots were quarantined.")
                try:
                    return slots.get(timeout=0.5)
                except queue.Empty:
                    continue

        def _release_slot(slot: int, *, poisoned: bool) -> None:
            nonlocal live_slot_count, infra_abort_reason
            if not poisoned:
                slots.put(slot)
                return
            with state_lock:
                live_slot_count = max(0, live_slot_count - 1)
                if live_slot_count <= 0 and infra_abort_reason is None:
                    infra_abort_reason = f"all_slots_poisoned_last_slot_{slot}"

        def _run_one(item: dict[str, Any]) -> tuple[str, dict[str, Any], int, int, list[dict[str, str]]]:
            nonlocal infra_abort_reason
            tid = item["task_id"]
            ws: Path = item["_workspace"]
            tmd_path: Path = item["_task_md_path"]
            p0 = list(item["canonical_p0"])
            fp = _build_v52_fingerprint(
                pre=pre,
                item=item,
                enable_t12c_v2_w6_contract=enable_t12c_v2_w6_contract,
            )
            ledger_f = ledger_dir / f"{pre['model_profile']}__{tid}__{V52_SINGLE_ARM}.json"

            if ledger_f.is_file():
                existing = read_json(ledger_f)
                if existing.get("fingerprint") != fp:
                    raise RuntimeError(f"Ledger fingerprint mismatch for ({tid}, {V52_SINGLE_ARM}); refusing modified-input resume.")
                st = existing.get("status")
                if st == "DISPATCHED":
                    rec_p = {
                        **existing,
                        "status": "PENDING_RECONCILIATION",
                        "reconciled_at": now_utc(),
                        "p1": list(p0),
                        "p1_structured_only": list(p0),
                        "fallback_to_p0": True,
                        "failure_reason": "pending_reconciliation_interrupted_dispatch",
                    }
                    _atomic_write_json(ledger_f, rec_p)
                    return tid, {"task_id": tid, "dataset": item["dataset"], "canonical_p0": p0, "routed_evidence_arm": item["routed_evidence_arm"], "arms": {V52_SINGLE_ARM: rec_p}}, 0, 0, [{"task_id": tid, "arm": V52_SINGLE_ARM}]
                if st == "PENDING_RECONCILIATION":
                    return tid, {"task_id": tid, "dataset": item["dataset"], "canonical_p0": p0, "routed_evidence_arm": item["routed_evidence_arm"], "arms": {V52_SINGLE_ARM: existing}}, 0, 0, [{"task_id": tid, "arm": V52_SINGLE_ARM}]
                if st != "COMPLETED":
                    raise RuntimeError(f"Unexpected ledger status {st!r} for ({tid}, {V52_SINGLE_ARM})")
                return tid, {"task_id": tid, "dataset": item["dataset"], "canonical_p0": p0, "routed_evidence_arm": item["routed_evidence_arm"], "arms": {V52_SINGLE_ARM: existing}}, 0, 1, []

            with state_lock:
                if infra_abort_reason is not None:
                    raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")

            disp_rec = {
                "status": "DISPATCHED",
                "fingerprint": fp,
                "task_id": tid,
                "arm": V52_SINGLE_ARM,
                "routed_evidence_arm": item["routed_evidence_arm"],
                "model_profile": pre["model_profile"],
                "dispatched_at": now_utc(),
            }
            _atomic_write_json(ledger_f, disp_rec)

            raw_res: dict[str, Any] = {}
            max_pre_tries = 3 if executor_fn is None else 1
            for pre_try in range(max_pre_tries):
                try:
                    slot = _acquire_slot()
                except Exception:
                    with contextlib.suppress(OSError):
                        ledger_f.unlink()
                    raise

                slot_poisoned = False
                try:
                    raw_res = run_fn({
                        "task_id": tid,
                        "arm": V52_SINGLE_ARM,
                        "model_profile": model_profile,
                        "prompt_path": str(item["_prompt_path"]),
                        "prompt_sha256": item["prompt_sha256_by_arm"][V52_SINGLE_ARM],
                        "base_workspace": str(ws),
                        "stage1_task_dir": item["stage1_task_dir"],
                        "arm_run_dir": str(output_dir / "runs" / tid / f"arm_{V52_SINGLE_ARM}"),
                        "runtime_bundle": runtime_bundle,
                        "slot": slot,
                    })
                    slot_poisoned = bool(raw_res.get("slot_poisoned", False))
                except Exception as exc:
                    raw_res = {
                        "returncode": -1,
                        "raw_response": "",
                        "failure_reason": f"executor_exception:{type(exc).__name__}:{exc}",
                        "cleanup_error": None,
                        "started_at": disp_rec["dispatched_at"],
                        "finished_at": now_utc(),
                        "elapsed_seconds": None,
                        "usage": None,
                    }
                finally:
                    _release_slot(slot, poisoned=slot_poisoned)

                if not raw_res.get("pre_dispatch_error"):
                    break
                if pre_try + 1 < max_pre_tries:
                    time.sleep(4.0 * (pre_try + 1))

            if raw_res.get("pre_dispatch_error"):
                fail_msg = str(raw_res.get("failure_reason") or "pre_dispatch_infra_error")
                with state_lock:
                    if infra_abort_reason is None:
                        infra_abort_reason = f"{tid}:{V52_SINGLE_ARM}:{fail_msg}"
                with contextlib.suppress(OSError):
                    ledger_f.unlink()
                raise RuntimeError(f"Pre-dispatch Docker infrastructure failure on ({tid}, {V52_SINGLE_ARM}) [0 model calls]: {fail_msg}")

            raw_txt = str(raw_res.get("raw_response") or "")
            exec_fail = raw_res.get("failure_reason")
            delta_doc: dict[str, Any] | None = None
            parse_err: str | None = None
            if not exec_fail:
                delta_doc, parse_err = parse_v52_structured_delta(raw_txt)

            final_fail = exec_fail or parse_err

            # Load cached source_index when T12c (or W6-coupled T12c-v2) verification requires AST features
            s_idx_payload: dict[str, Any] | None = None
            eff_batch_min = 1 if enable_t12c_v2_w6_contract else 3
            need_cached_sidx = (
                not final_fail
                and delta_doc is not None
                and (
                    len(delta_doc.get("add") or []) >= eff_batch_min
                    or (enable_t12c_v2_w6_contract and bool(delta_doc.get("remove")))
                )
            )
            if need_cached_sidx:
                if source_index_cache_dir is not None and source_index_cache_dir.is_dir() and tid in tree_by_tid:
                    s_idx_payload = load_cached_source_index_payload(
                        tree_sha256=tree_by_tid[tid],
                        workspace_dir=ws,
                        cache_dir=source_index_cache_dir,
                    )

            merged = apply_v52_structured_delta(
                repo_root=ws,
                canonical_p0=p0,
                delta=(None if final_fail else delta_doc),
                task_markdown=tmd_path.read_text(encoding="utf-8"),
                d_features_by_id=(d_feats_by_tid.get(tid) or {}) if (public_features_jsonl is not None and public_features_jsonl.is_file()) else None,
                displayed_candidate_ids=list(item.get("displayed_candidate_ids") or []),
                rendered_repo_facts=list(item.get("rendered_repo_facts") or []),
                source_index_payload=s_idx_payload,
                source_index_cache_dir=source_index_cache_dir,
                enable_t12c_verifier=True,
                batch_threshold=3,
                enable_t12c_v2_w6_contract=enable_t12c_v2_w6_contract,
                allow_remove=bool(item.get("allow_remove", True)),
                enable_extension_host_allowance=bool(item.get("enable_extension_host_allowance", False)),
            )

            done_rec = {
                "status": "COMPLETED",
                "fingerprint": fp,
                "arm": V52_SINGLE_ARM,
                "routed_evidence_arm": item["routed_evidence_arm"],
                "p1": merged["p1"],
                "p1_structured_only": merged["p1_structured_only"],
                "fallback_to_p0": merged["fallback_to_p0"],
                "valid_add": merged["valid_add"],
                "valid_add_structured_only": merged["valid_add_structured_only"],
                "t12c_rejected_add": merged["t12c_rejected_add"],
                "t12c_rejected_remove": merged["t12c_rejected_remove"],
                "t12c_verdicts": merged["t12c_verdicts"],
                "valid_remove": merged["valid_remove"],
                "dropped_invalid_add": merged["dropped_invalid_add"],
                "conflict_canceled": merged["conflict_canceled"],
                "structured_add": merged["structured_add"],
                "structured_remove": merged["structured_remove"],
                "unsubstantiated_add": merged["unsubstantiated_add"],
                "unsubstantiated_remove": merged["unsubstantiated_remove"],
                "json_backslash_repaired": merged["json_backslash_repaired"],
                "json_trailing_comma_repaired": merged["json_trailing_comma_repaired"],
                "failure_reason": final_fail,
                "cleanup_error": raw_res.get("cleanup_error"),
                "prompt_sha256": item["prompt_sha256_by_arm"][V52_SINGLE_ARM],
                "raw_output_sha256": hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(),
                "notes": (delta_doc or {}).get("notes", ""),
                "started_at": raw_res.get("started_at"),
                "finished_at": raw_res.get("finished_at"),
                "elapsed_seconds": raw_res.get("elapsed_seconds"),
                "usage": _normalize_usage(raw_res.get("usage")),
            }
            _atomic_write_json(ledger_f, done_rec)
            row = {
                "task_id": tid,
                "dataset": item["dataset"],
                "canonical_p0": p0,
                "routed_evidence_arm": item["routed_evidence_arm"],
                "arms": {V52_SINGLE_ARM: done_rec},
            }
            return tid, row, 1, 0, []

        dispatched_total = 0
        reused_total = 0
        pending_all: list[dict[str, str]] = []
        results_by_tid: dict[str, dict[str, Any]] = {}

        with ThreadPoolExecutor(max_workers=max(1, max_parallel)) as pool:
            futs = [pool.submit(_run_one, it) for it in pre["items"]]
            for fut in as_completed(futs):
                tid, row, d_cnt, r_cnt, p_list = fut.result()
                results_by_tid[tid] = row
                dispatched_total += d_cnt
                reused_total += r_cnt
                pending_all.extend(p_list)

        ordered_rows = [results_by_tid[it["task_id"]] for it in pre["items"]]
        runs_jsonl = output_dir / "v52-runs.jsonl"
        with runs_jsonl.open("w", encoding="utf-8") as fh:
            for r in ordered_rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")

        completion = {
            "schema": "v52-stage2-single-arm-completion-v1",
            "completed_at": now_utc(),
            "model_profile": pre["model_profile"],
            "plan_schema": pre["plan_schema"],
            "contract_version": pre["contract_version"],
            "evidence_mode": pre["evidence_mode"],
            "plan_sha256": pre["plan_sha256"],
            "pilot_ids_sha256": pre["pilot_ids_sha256"],
            "task_count": len(ordered_rows),
            "logical_arm_results": len(ordered_rows),
            "dispatched_unique_physical_runs": dispatched_total,
            "reused_ledger_arm_runs": reused_total,
            "cumulative_physical_runs_used": dispatched_total + reused_total + len(pending_all),
            "pending_reconciliation_count": len(pending_all),
            "pending_reconciliation": pending_all,
            "runs_jsonl_sha256": sha256_file(runs_jsonl),
        }
        _atomic_write_json(output_dir / "v52-run-completion.json", completion)
        return completion


def evaluate_v52_t13c_results(
    *,
    run_root_by_model: dict[str, Path],
    phase0_dir: Path = DEFAULT_PHASE0_DIR,
    phase1_dir: Path = DEFAULT_PHASE1_DIR,
    sealed_t10b_dir: Path = DEFAULT_SEALED_DIR,
    train_labels_json: Path = DEFAULT_TRAIN_LABELS,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    output_dir: Path,
) -> dict[str, Any]:
    """Evaluate `T13c` live single-arm runs against `P0`, `B (SameTrigger_R)`, `FrozenC2`, `Always_CS`, and `Phase1_LORO`.

    Explicitly discloses attribution boundary: `T13c` live arm measures the joint effect of
    `Phase 1 selective policy + T13a/T13b structured prompt/contract (+ T12c guardrail)`, while
    also reporting `E_T13c_StructuredOnly` (before `T12c` host AST filter) for generation-side inspection.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_labels = read_json(train_labels_json)
    labels_map = raw_labels.get("labels", raw_labels)

    with (phase0_dir / "v52-inference-features.csv").open("r", encoding="utf-8") as fh:
        inf_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}
    with (phase0_dir / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    # Load sealed T10b runs (`P0`, `R`, `S`, `S+Repo`, `S+Repo+CS`)
    t10b_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in run_root_by_model:
        with (sealed_t10b_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    t10b_by_mt[(m, o["task_id"])] = o

    # Load live T13c runs
    t13c_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m, m_dir in run_root_by_model.items():
        rf = m_dir / "v52-runs.jsonl"
        if not rf.is_file():
            raise FileNotFoundError(f"Missing v52-runs.jsonl for {m}: {rf}")
        with rf.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    t13c_by_mt[(m, o["task_id"])] = o

    # Reconstruct Phase 1 T12c-verified predictions on triggered routed arms for exact apples-to-apples comparison
    from .v52_state_features import DEFAULT_PROMPT_MANIFEST, DEFAULT_STAGE1_ROOT
    from public_static_evidence import extract_task_clues, verify_candidate_additions  # type: ignore

    s1_tdir_by_mt: dict[tuple[str, str], Path] = {}
    for m in run_root_by_model:
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            for t in read_json(DEFAULT_STAGE1_ROOT / m / sub / "plan.json").get("targets") or []:
                s1_tdir_by_mt[(m, t["task_id"])] = Path(t["task_dir"])

    batch_tids = {
        tid
        for (m, tid), row in t13c_by_mt.items()
        if len((t10b_by_mt[(m, tid)]["arms"][row["routed_evidence_arm"]].get("valid_add") or [])) >= 3
        and not t10b_by_mt[(m, tid)]["arms"][row["routed_evidence_arm"]].get("fallback_to_p0")
    }
    d_feats_batch: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    tree_by_tid: dict[str, str] = {}
    if batch_tids and public_features_jsonl.is_file():
        with public_features_jsonl.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if o["task_id"] in batch_tids:
                        d_feats_batch[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                        if o.get("tree_sha256"):
                            tree_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

    man_batch: dict[tuple[str, str], dict[str, Any]] = {}
    if batch_tids and DEFAULT_PROMPT_MANIFEST.is_file():
        with DEFAULT_PROMPT_MANIFEST.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if o.get("task_id") in batch_tids and o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                        man_batch[(str(o["model"]), str(o["task_id"]))] = o

    phase1_ver_pred: dict[tuple[str, str], set[str]] = {}
    for tid in sorted(batch_tids):
        m_ref = "deepseek-flash" if ("deepseek-flash", tid) in s1_tdir_by_mt else "glm-5-3-flash"
        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_by_tid.get(tid, ""),
            workspace_dir=s1_tdir_by_mt[(m_ref, tid)] / "workspace",
            cache_dir=source_index_cache_dir,
        )
        for m in run_root_by_model:
            if (m, tid) not in t13c_by_mt:
                continue
            r_arm = t13c_by_mt[(m, tid)]["routed_evidence_arm"]
            aobj = t10b_by_mt[(m, tid)]["arms"][r_arm]
            v_add = list(aobj.get("valid_add") or [])
            if len(v_add) >= 3 and not aobj.get("fallback_to_p0"):
                p0_list = list(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
                tmd = (s1_tdir_by_mt[(m, tid)] / "experiment-inputs/task.md").read_text(encoding="utf-8")
                man = man_batch.get((m, tid)) or {}
                ver_add, _ = verify_candidate_additions(
                    canonical_p0=p0_list,
                    valid_add=v_add,
                    task_clues=extract_task_clues(tmd),
                    d_features_by_id=d_feats_batch.get((m, tid)) or {},
                    displayed_candidate_ids=list(man.get("displayed_candidate_ids") or []),
                    rendered_repo_facts=list(man.get("rendered_repo_facts") or []),
                    source_index=s_idx,
                )
                phase1_ver_pred[(m, tid)] = (set(p0_list) | set(ver_add)) - set(aobj.get("valid_remove") or [])

    shared_pos_set = {
        tid for (m, tid), dg in diag_by_mt.items()
        if m == "deepseek-flash" and dg["dataset"] == "train_pos157" and dg["is_zero_target_pos"] != "True"
    } & {
        tid for (m, tid), dg in diag_by_mt.items()
        if m == "glm-5-3-flash" and dg["dataset"] == "train_pos157" and dg["is_zero_target_pos"] != "True"
    }

    main_rows: list[dict[str, Any]] = []
    contrast_rows: list[dict[str, Any]] = []
    engineering_summary: dict[str, Any] = {}
    reason_breakdown_rows: list[dict[str, Any]] = []

    for m in sorted(run_root_by_model.keys()):
        # Engineering & cost accounting across triggered live runs
        in_tok = cached_tok = out_tok = turns = 0
        tok_complete = tok_partial = tok_missing = 0
        elapsed_sum = 0.0
        fail_counter: Counter[str] = Counter()
        parse_ok_cnt = 0
        backslash_rep_cnt = 0
        unsub_add_cnt = unsub_rem_cnt = t12c_rej_cnt = 0
        reason_tp_fp: dict[str, Counter[str]] = defaultdict(Counter)

        for (mm, tid), row in sorted(t13c_by_mt.items()):
            if mm != m:
                continue
            rec = row["arms"][V52_SINGLE_ARM]
            fr = rec.get("failure_reason")
            if fr:
                fail_counter[str(fr)] += 1
            else:
                parse_ok_cnt += 1
            if rec.get("json_backslash_repaired"):
                backslash_rep_cnt += 1
            unsub_add_cnt += len(rec.get("unsubstantiated_add") or [])
            unsub_rem_cnt += len(rec.get("unsubstantiated_remove") or [])
            t12c_rej_cnt += len(rec.get("t12c_rejected_add") or [])
            elapsed_sum += float(rec.get("elapsed_seconds") or 0.0)

            u = rec.get("usage") or {}
            ust = u.get("usage_status")
            if ust == "COMPLETE":
                tok_complete += 1
                in_tok += int(u["input_tokens"])
                cached_tok += int(u["cached_input_tokens"])
                out_tok += int(u["output_tokens"])
                turns += int(u.get("turn_count") or 0)
            elif ust == "PARTIAL":
                tok_partial += 1
            else:
                tok_missing += 1

            # Attribute structured `reason_type` accuracy on positive/negative additions
            dg = diag_by_mt[(mm, tid)]
            g_set: set[str] = set()
            if dg["dataset"] != "train_neg40":
                lv = labels_map[tid]
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            p0_set = set(row.get("canonical_p0") or [])
            v_add_final = set(rec.get("valid_add") or [])
            # Map canonical resolved IDs back to structured reason_type
            ws = s1_tdir_by_mt[(mm, tid)] / "workspace"
            import identity_resolver as id_res  # type: ignore
            for s_entry in rec.get("structured_add") or []:
                rt = s_entry["reason_type"]
                res_l = id_res.resolve_test_identity_list(ws, [s_entry["test_id"]])["canonical_p0"]
                for cid in res_l:
                    if cid in p0_set:
                        continue
                    reason_tp_fp[rt]["proposed_struct"] += 1
                    if cid in g_set:
                        reason_tp_fp[rt]["struct_tp"] += 1
                    else:
                        reason_tp_fp[rt]["struct_fp"] += 1
                    if cid in v_add_final:
                        reason_tp_fp[rt]["final_kept"] += 1
                        if cid in g_set:
                            reason_tp_fp[rt]["final_tp"] += 1
                        else:
                            reason_tp_fp[rt]["final_fp"] += 1

        n_live = sum(1 for (mm, _) in t13c_by_mt if mm == m)
        r_in, r_cache, r_out = RATES_PER_1M[m]
        est_usd = ((in_tok - cached_tok) * r_in + cached_tok * r_cache + out_tok * r_out) / 1_000_000.0
        engineering_summary[m] = {
            "triggered_physical_runs": n_live,
            "parse_success_count": parse_ok_cnt,
            "parse_success_rate_pct": round(100.0 * parse_ok_cnt / max(1, n_live), 2),
            "failures_by_reason": dict(fail_counter),
            "json_backslash_repaired_runs": backslash_rep_cnt,
            "unsubstantiated_add_quarantined": unsub_add_cnt,
            "unsubstantiated_remove_quarantined": unsub_rem_cnt,
            "t12c_host_rejected_add": t12c_rej_cnt,
            "tok_complete": tok_complete,
            "tok_partial": tok_partial,
            "tok_missing": tok_missing,
            "turns_total": turns,
            "input_tokens": in_tok,
            "cached_input_tokens": cached_tok,
            "uncached_input_tokens": in_tok - cached_tok,
            "cache_hit_pct": round(100.0 * cached_tok / max(1, in_tok), 2),
            "output_tokens": out_tok,
            "est_usd_reference": round(est_usd, 4),
            "sum_elapsed_sec": round(elapsed_sum, 1),
            "mean_elapsed_sec": round(elapsed_sum / max(1, n_live), 2),
        }
        for rt, cnts in sorted(reason_tp_fp.items()):
            fk = cnts["final_kept"]
            reason_breakdown_rows.append({
                "model": m,
                "reason_type": rt,
                "proposed_struct": cnts["proposed_struct"],
                "struct_tp": cnts["struct_tp"],
                "struct_fp": cnts["struct_fp"],
                "final_kept": fk,
                "final_tp": cnts["final_tp"],
                "final_fp": cnts["final_fp"],
                "final_precision_pct": round(100.0 * cnts["final_tp"] / fk, 2) if fk > 0 else 0.0,
            })

        # Define the 7 systems on the full dataset (156 policy positives + 40 negatives)
        def _get_pred(sys_name: str, tid: str) -> tuple[set[str], bool]:
            t10 = t10b_by_mt[(m, tid)]
            p0_s = set(t10.get("canonical_p0") or [])
            dg = diag_by_mt[(m, tid)]
            is_trig = (m, tid) in t13c_by_mt
            if sys_name == "A_Native_P0":
                return p0_s, False
            if sys_name == "Always_R":
                return set(t10["arms"]["R"]["p1"]), True
            if sys_name == "Always_S_Repo_CS":
                return set(t10["arms"]["S+Repo+CS"]["p1"]), True
            if sys_name == "FrozenC2_S_Repo_CS":
                w = dg["c2_triggered"] == "True"
                return (set(t10["arms"]["S+Repo+CS"]["p1"]) if w else p0_s), w
            if sys_name == "B_SameTrigger_R":
                return (set(t10["arms"]["R"]["p1"]) if is_trig else p0_s), is_trig
            if sys_name == "E_Phase1_LORO_Unstructured":
                if not is_trig:
                    return p0_s, False
                r_arm = t13c_by_mt[(m, tid)]["routed_evidence_arm"]
                if (m, tid) in phase1_ver_pred:
                    return phase1_ver_pred[(m, tid)], True
                return set(t10["arms"][r_arm]["p1"]), True
            if sys_name == "E_T13c_Live_StructuredOnly":
                if not is_trig:
                    return p0_s, False
                return set(t13c_by_mt[(m, tid)]["arms"][V52_SINGLE_ARM]["p1_structured_only"]), True
            if sys_name == "E_T13c_Live_v52_Full":
                if not is_trig:
                    return p0_s, False
                return set(t13c_by_mt[(m, tid)]["arms"][V52_SINGLE_ARM]["p1"]), True
            raise ValueError(sys_name)

        systems = (
            "A_Native_P0",
            "Always_R",
            "Always_S_Repo_CS",
            "FrozenC2_S_Repo_CS",
            "B_SameTrigger_R",
            "E_Phase1_LORO_Unstructured",
            "E_T13c_Live_StructuredOnly",
            "E_T13c_Live_v52_Full",
        )

        f1_map_by_sys_slice: dict[tuple[str, str], dict[str, float]] = {}

        for slice_mode in ("policy_156", "shared_155", "triggered_pos_only"):
            for sname in systems:
                f1_sum = f2_sum = p_sum = r_sum = 0.0
                tp_tot = fp_tot = fn_tot = 0
                fn_rec = tp_lost = fp_add = fp_rem = max_fp_add = 0
                exact_p0 = exact_dmg = 0
                neg_tot = neg_clean = neg_dmg = 0
                woken_cnt = eval_cnt = 0
                per_tid_f1: dict[str, float] = {}

                for (mm, tid), dg in sorted(diag_by_mt.items()):
                    if mm != m or dg["is_zero_target_pos"] == "True":
                        continue
                    is_neg = dg["dataset"] == "train_neg40"
                    is_trig = (m, tid) in t13c_by_mt
                    if slice_mode == "shared_155" and (not is_neg) and (tid not in shared_pos_set):
                        continue
                    if slice_mode == "triggered_pos_only" and not is_trig:
                        continue

                    p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
                    p1_s, woken = _get_pred(sname, tid)
                    eval_cnt += 1
                    if woken:
                        woken_cnt += 1

                    if is_neg:
                        neg_tot += 1
                        if len(p1_s) == 0:
                            neg_clean += 1
                        if len(p0_s) == 0 and len(p1_s) > 0:
                            neg_dmg += 1
                        continue

                    lv = labels_map[tid]
                    g_s = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
                    _, _, p0_f1, _, _, _, _ = _set_prf(p0_s, g_s)
                    p1_p, p1_r, p1_f1, p1_f2, tp, fp, fn = _set_prf(p1_s, g_s)
                    f1_sum += p1_f1
                    f2_sum += p1_f2
                    p_sum += p1_p
                    r_sum += p1_r
                    tp_tot += tp
                    fp_tot += fp
                    fn_tot += fn
                    added = p1_s - p0_s
                    removed = p0_s - p1_s
                    a_tp = len(added & g_s)
                    a_fp = len(added - g_s)
                    fn_rec += a_tp
                    fp_add += a_fp
                    tp_lost += len(removed & g_s)
                    fp_rem += len(removed - g_s)
                    if a_fp > max_fp_add:
                        max_fp_add = a_fp
                    if p0_f1 >= 1.0 - 1e-9:
                        exact_p0 += 1
                        if p1_f1 < 1.0 - 1e-9:
                            exact_dmg += 1
                    per_tid_f1[tid] = 100.0 * p1_f1

                if slice_mode == "policy_156":
                    pos_denom = 156
                    # Account for GLM's 1 unsealed Stage-1 task in policy_156 denominator (0.0 F1, gold FN included)
                    sealed_pos_seen = len(per_tid_f1)
                    if sealed_pos_seen < 156:
                        for tid_all, lv_all in labels_map.items():
                            # Find the missing train_pos157 task if any
                            pass
                elif slice_mode == "shared_155":
                    pos_denom = len(shared_pos_set)
                else:
                    pos_denom = max(1, len(per_tid_f1))

                # For GLM's 1 Stage-1 failed positive task (`policy_156`), add its gold count to `fn_tot` and `0.0` to `per_tid_f1`
                if slice_mode == "policy_156" and m == "glm-5-3-flash":
                    ds_pos_tids = {
                        tid_d for (md, tid_d), dgd in diag_by_mt.items()
                        if md == "deepseek-flash" and dgd["dataset"] == "train_pos157" and dgd["is_zero_target_pos"] != "True"
                    }
                    for miss_tid in sorted(ds_pos_tids - set(per_tid_f1.keys())):
                        lv_m = labels_map[miss_tid]
                        g_m = set(lv_m["gold_testcases"] if isinstance(lv_m, dict) else lv_m)
                        fn_tot += len(g_m)
                        per_tid_f1[miss_tid] = 0.0

                f1_map_by_sys_slice[(sname, slice_mode)] = per_tid_f1
                micro_f1 = (200.0 * tp_tot / (2 * tp_tot + fp_tot + fn_tot)) if (2 * tp_tot + fp_tot + fn_tot) else 0.0
                add_tot = fn_rec + fp_add
                main_rows.append({
                    "model": m,
                    "slice": slice_mode,
                    "system": sname,
                    "pos_denom": pos_denom,
                    "trigger_rate_pct": round(100.0 * woken_cnt / max(1, eval_cnt), 2),
                    "woken_tasks": woken_cnt,
                    "macro_f1_pct": round(100.0 * f1_sum / pos_denom, 4),
                    "macro_f2_pct": round(100.0 * f2_sum / pos_denom, 4),
                    "macro_prec_pct": round(100.0 * p_sum / pos_denom, 4),
                    "macro_rec_pct": round(100.0 * r_sum / pos_denom, 4),
                    "micro_f1_pct": round(micro_f1, 4),
                    "TP": tp_tot,
                    "FP": fp_tot,
                    "FN": fn_tot,
                    "FN_rec": fn_rec,
                    "TP_lost": tp_lost,
                    "FP_add": fp_add,
                    "FP_rem": fp_rem,
                    "added_precision_pct": round(100.0 * fn_rec / add_tot, 2) if add_tot > 0 else 0.0,
                    "max_task_fp_add": max_fp_add,
                    "exact_p0_damaged": f"{exact_dmg}/{exact_p0}",
                    "damage_rate_pct": round(100.0 * exact_dmg / max(1, exact_p0), 2),
                    "neg_clean": f"{neg_clean}/{neg_tot}",
                    "neg_specificity_pct": round(100.0 * neg_clean / max(1, neg_tot), 2),
                    "neg_damaged_vs_p0": neg_dmg,
                })

            for lhs in ("E_T13c_Live_v52_Full", "E_T13c_Live_StructuredOnly"):
                for rhs in (
                    "A_Native_P0",
                    "B_SameTrigger_R",
                    "FrozenC2_S_Repo_CS",
                    "Always_S_Repo_CS",
                    "E_Phase1_LORO_Unstructured",
                ):
                    m_lhs = f1_map_by_sys_slice[(lhs, slice_mode)]
                    m_rhs = f1_map_by_sys_slice[(rhs, slice_mode)]
                    common_tids = sorted(m_lhs.keys())
                    deltas = [m_lhs[t] - m_rhs[t] for t in common_tids]
                    mean_d = sum(deltas) / max(1, len(deltas))
                    ci_lo, ci_hi = _paired_bootstrap_ci(deltas)
                    wins = sum(1 for d in deltas if d > 1e-9)
                    losses = sum(1 for d in deltas if d < -1e-9)
                    ties = len(deltas) - wins - losses
                    contrast_rows.append({
                        "model": m,
                        "slice": slice_mode,
                        "lhs": lhs,
                        "rhs": rhs,
                        "tasks": len(common_tids),
                        "delta_macro_f1_pp": round(mean_d, 4),
                        "ci95_lo_pp": round(ci_lo, 4),
                        "ci95_hi_pp": round(ci_hi, 4),
                        "ci_excludes_zero": bool(ci_lo > 0.0 or ci_hi < 0.0),
                        "wins": wins,
                        "ties": ties,
                        "losses": losses,
                    })

    _write_csv(output_dir / "t13c-main-metrics.csv", main_rows)
    _write_csv(output_dir / "t13c-paired-contrasts.csv", contrast_rows)
    _write_csv(output_dir / "t13c-reason-type-precision.csv", reason_breakdown_rows)

    summary_doc = {
        "schema": "v52-t13c-evaluation-summary-v1",
        "evaluated_at": now_utc(),
        "attribution_disclosure": (
            "Single-arm T13c measures the joint live effect of Phase 1 selective policy "
            "(Option A G_C2_Plus_T12a + R3_DualLayer_v52 on frozen Q0 candidate graphs) "
            "plus T13a/T13b structured prompt & contract (with and without T12c AST guardrail). "
            "It does not separately decompose T13a vs T13b in isolation."
        ),
        "engineering_and_cost": engineering_summary,
        "headline_policy_156": [
            r for r in main_rows
            if r["slice"] == "policy_156"
            and r["system"] in (
                "A_Native_P0",
                "B_SameTrigger_R",
                "FrozenC2_S_Repo_CS",
                "Always_S_Repo_CS",
                "E_Phase1_LORO_Unstructured",
                "E_T13c_Live_StructuredOnly",
                "E_T13c_Live_v52_Full",
            )
        ],
        "headline_contrasts_policy_156": [
            r for r in contrast_rows
            if r["slice"] == "policy_156" and r["lhs"] == "E_T13c_Live_v52_Full"
        ],
    }
    write_json(output_dir / "t13c-summary.json", summary_doc)
    return summary_doc


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.2 Phase 2 single-arm selective Stage-2 runner")
    parser.add_argument("--check-runtime", action="store_true")
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--pilot-ids", type=Path)
    parser.add_argument("--model-profile", required=True)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--max-runs", type=int, default=110)
    parser.add_argument("--max-parallel", type=int, default=4)
    parser.add_argument("--slot-base", type=int, default=10)
    parser.add_argument("--expected-plan-sha256", default=None)
    parser.add_argument("--expected-pilot-ids-sha256", default=None)
    parser.add_argument("--public-features", type=Path, default=DEFAULT_PUBLIC_FEATURES)
    parser.add_argument("--source-index-cache", type=Path, default=DEFAULT_SOURCE_INDEX_CACHE)
    parser.add_argument("--allow-dev-oos", action="store_true")
    parser.add_argument("--enable-t12c-v2-w6", action="store_true")
    parser.add_argument("--authorize-live-models", action="store_true")
    args = parser.parse_args()

    if args.check_runtime:
        rep = check_stage2_runtime(model_profile=args.model_profile)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0 if rep["ready_for_live_dispatch"] else 2

    if not args.plan or not args.pilot_ids or not args.output_dir:
        parser.error("--plan, --pilot-ids, and --output-dir are required unless --check-runtime is set")

    res = execute_v52_single_arm(
        plan_path=args.plan,
        pilot_ids_path=args.pilot_ids,
        model_profile=args.model_profile,
        output_dir=args.output_dir,
        max_runs=args.max_runs,
        max_parallel=args.max_parallel,
        slot_base=args.slot_base,
        authorize_live=args.authorize_live_models,
        expected_plan_sha256=args.expected_plan_sha256,
        expected_pilot_ids_sha256=args.expected_pilot_ids_sha256,
        public_features_jsonl=args.public_features,
        source_index_cache_dir=args.source_index_cache,
        allow_dev_oos=args.allow_dev_oos,
        enable_t12c_v2_w6_contract=args.enable_t12c_v2_w6,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
