"""v5.3.2 Phase 3.6: Zero-Cost Offline G0/G1/G2 Re-Evaluation for Sealed Pilot-32 Outputs.

Strictly read-only over the sealed Phase 3.5 ledger and raw agent responses:
- `G0`: exact original Phase 3.5 gate (`invalid_edit_location` hard-blocks before `source_ref` / `independence_from_p0`).
- `G1`: decoupled `edit_location` gate (removes ONLY the `invalid_edit_location` hard block; keeps all
  remaining substantive checks — AST+MRO `test_id`, `clause_id`, `reason_type`, `evidence`, physical
  `source_ref` format/bounds, 3-point `independence_from_p0` for `|P0|==1`, and `remove` counterevidence).
- `G2`: unfiltered pre-gate canonical `test_id`-resolved predictions (`p1_unfiltered_ids`).

Asserts 100% exact `G0` parity against the sealed `stage2-runs.jsonl` across all 128 `{A, B, C, D}` runs
and verifies the sealed ledger's SHA-256 is unchanged before and after execution. Writes host-evaluated
outputs strictly outside Git under `--host-eval-dir`.
"""
from __future__ import annotations

import argparse
from collections import Counter
import copy
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v53_factorial_scoring import compute_method_set_metrics
from .v532_selective_contract import (
    ALLOWED_GATE_POLICIES,
    V532_OPTIONAL_CTRL_ARM,
    V532_STAGE2_ARMS,
    parse_and_apply_v532_structured_delta,
)
from .v532_stage2_scoring import score_v532_stage2_runs

DEFAULT_SEALED_RUNS_JSONL = Path(
    "/data2/wangzuohit/NLPU-experiments/v532-phase35-pilot32-ds-120k-20261223-v1/execution/stage2-runs.jsonl"
)
DEFAULT_STAGE1_ROOT = Path(
    "/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1/deepseek-flash"
)
DEFAULT_HOST_LABELS = Path(
    "/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json"
)
DEFAULT_HISTORICAL_PHASE3_JSONL = Path(
    "/data2/wangzuohit/NLPU-experiments/v53-phase3-train197-ds-370k-20261223-v1/execution/factorial-runs-all197.jsonl"
)
DEFAULT_HOST_EVAL_DIR = Path(
    "/data2/wangzuohit/NLPU-experiments/v532-phase35-pilot32-ds-120k-20261223-v1/host-eval"
)
EXPECTED_SEALED_SHA256 = "77addb1593c8c3e89c79804817479d40542844311a0f9064c9bdbcfdde0fa883"


def _resolve_workspace_root(stage1_root: Path, task_id: str) -> Path:
    for pool in ("train157__A_stage1", "train_neg40__A_stage1"):
        cand = stage1_root / pool / "tasks" / task_id / "workspace"
        if cand.is_dir():
            return cand
    raise FileNotFoundError(f"Task workspace not found for {task_id!r} under {stage1_root}")


def _extract_raw_add_edit_locations(raw_text: str) -> dict[str, str]:
    """Best-effort map of raw `test_id` -> `edit_location` from the raw JSON response (for audit)."""
    from .v532_selective_contract import _extract_json_object_text

    obj, _ = _extract_json_object_text(raw_text)
    if not isinstance(obj, dict):
        return {}
    out: dict[str, str] = {}
    for entry in (obj.get("add") or []):
        if isinstance(entry, dict):
            tid = str(entry.get("test_id") or "").strip()
            el = str(entry.get("edit_location") or "").strip()
            if tid and tid not in out:
                out[tid] = el
    return out


def _ensure_runs_symlink(derived_policy_dir: Path, exec_runs_dir: Path) -> None:
    link_p = derived_policy_dir / "runs"
    if link_p.is_symlink():
        if link_p.resolve() == exec_runs_dir.resolve():
            return
        link_p.unlink()
    elif link_p.exists():
        raise RuntimeError(f"Refusing to overwrite non-symlink path {link_p}")
    link_p.symlink_to(exec_runs_dir)


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    path.write_text(text, encoding="utf-8")


def _build_arm_snapshot(summary: dict[str, Any], gate_entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "macro_f1": summary["macro_f1"],
        "macro_precision": summary["macro_precision"],
        "macro_recall": summary["macro_recall"],
        "micro_f1": summary["micro_f1"],
        "tp": summary["tp"],
        "fp": summary["fp"],
        "fn": summary["fn"],
        "neg_clean_empty": summary["neg_clean_empty"],
        "neg_specificity": summary["neg_specificity"],
        "neg_fp_methods": summary["neg_fp_methods"],
        "neg_added_fp_methods": summary["neg_added_fp_methods"],
        "exact_match_p0_protected": summary["exact_match_p0_protected"],
        "exact_match_p0_total": summary["exact_match_p0_total"],
        "exact_p0_protection_rate": summary["exact_p0_protection_rate"],
        "exact_match_p0_damaged": summary["exact_match_p0_damaged"],
        "add_tp": summary["add_tp"],
        "add_fp": summary["add_fp"],
        "pos_add_precision": summary["pos_add_precision"],
        "all_tasks_add_precision": summary["all_tasks_add_precision"],
        "pos_empty_p0_hits": summary["pos_empty_p0_hits"],
        "pos_empty_p0_total": summary["pos_empty_p0_total"],
        "empty_p0_rescue_rate": summary["empty_p0_rescue_rate"],
        "delta_gate_macro_f1": gate_entry["delta_gate_macro_f1"],
        "blocked_fp_adds_pos": gate_entry["blocked_fp_adds_pos"],
        "blocked_fp_adds_neg": gate_entry["blocked_fp_adds_neg"],
        "blocked_fp_adds_total": gate_entry["blocked_fp_adds_total"],
        "blocked_tp_adds": gate_entry["blocked_tp_adds"],
        "prevented_tp_removals": gate_entry["prevented_tp_removals"],
        "prevented_fp_removals": gate_entry["prevented_fp_removals"],
        "quarantine_reasons_add": gate_entry["quarantine_reasons_add"],
        "quarantine_reasons_remove": gate_entry["quarantine_reasons_remove"],
    }


def _compute_tier_decomposition(
    *,
    rows_by_policy: dict[str, list[dict[str, Any]]],
    gold_by_tid: dict[str, set[str]],
    score_by_policy: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    g0_d = score_by_policy["G0"]["arms"]["D"]["macro_f1"]
    g1_d = score_by_policy["G1"]["arms"]["D"]["macro_f1"]
    g2_d = score_by_policy["G2"]["arms"]["D"]["macro_f1"]
    g0_c = score_by_policy["G0"]["arms"]["C"]["macro_f1"]
    g1_c = score_by_policy["G1"]["arms"]["C"]["macro_f1"]
    ctrl = score_by_policy["G0"]["arms"].get(V532_OPTIONAL_CTRL_ARM, {}).get("macro_f1")

    # Determine per-task V tier for arm D from latest non-truncated VR in execution/runs
    from .v532_stage2_scoring import _load_latest_non_truncated_vr, _tier_from_vr_or_telemetry

    g0_rows = rows_by_policy["G0"]
    g1_rows = rows_by_policy["G1"]
    g1_by_tid = {str(r["task_id"]): r for r in g1_rows}
    g0_by_tid = {str(r["task_id"]): r for r in g0_rows}
    pos_tids = [str(r["task_id"]) for r in g0_rows if len(gold_by_tid.get(str(r["task_id"]), set())) > 0]
    n_pos = len(pos_tids)

    tier_by_tid_d: dict[str, str] = {}
    task_changes_d: list[dict[str, Any]] = []
    task_changes_other: list[dict[str, Any]] = []
    v0_diffs_dc: list[float] = []
    v14_diffs_dc: list[float] = []
    v0_diffs_dctrl: list[float] = []
    v14_diffs_dctrl: list[float] = []

    for tid in pos_tids:
        r0 = g0_by_tid[tid]
        r1 = g1_by_tid[tid]
        gold = gold_by_tid[tid]
        ar_d0 = r0["arms"]["D"]
        ar_d1 = r1["arms"]["D"]
        ar_c1 = r1["arms"]["C"]
        # Use telemetry / VR tier
        vr_d = None
        if "_exec_runs_root" in r0:
            vr_d = _load_latest_non_truncated_vr(Path(r0["_exec_runs_root"]) / tid / "D" / "scratch")
        tier = _tier_from_vr_or_telemetry(vr_d, ar_d0.get("telemetry") or {})
        tier_by_tid_d[tid] = tier

        f1_d0 = compute_method_set_metrics(set(ar_d0["final_pred"]), gold)["f1"]
        f1_d1 = compute_method_set_metrics(set(ar_d1["final_pred"]), gold)["f1"]
        f1_c1 = compute_method_set_metrics(set(ar_c1["final_pred"]), gold)["f1"]

        if set(ar_d0["final_pred"]) != set(ar_d1["final_pred"]):
            task_changes_d.append({
                "task_id": tid,
                "v_tier_d": tier,
                "g0_f1": f1_d0,
                "g1_f1": f1_d1,
                "delta_f1": round(f1_d1 - f1_d0, 6),
                "macro_contribution_pp": round(100.0 * (f1_d1 - f1_d0) / n_pos, 4) if n_pos else 0.0,
                "added_in_g1": sorted(set(ar_d1["final_pred"]) - set(ar_d0["final_pred"])),
                "gold_in_added": sorted((set(ar_d1["final_pred"]) - set(ar_d0["final_pred"])) & gold),
            })

        for arm in ("A", "B", "C"):
            p0a = set(r0["arms"][arm]["final_pred"])
            p1a = set(r1["arms"][arm]["final_pred"])
            if p0a != p1a:
                fa0 = compute_method_set_metrics(p0a, gold)["f1"]
                fa1 = compute_method_set_metrics(p1a, gold)["f1"]
                task_changes_other.append({
                    "task_id": tid,
                    "arm": arm,
                    "g0_f1": fa0,
                    "g1_f1": fa1,
                    "delta_f1": round(fa1 - fa0, 6),
                    "macro_contribution_pp": round(100.0 * (fa1 - fa0) / n_pos, 4) if n_pos else 0.0,
                    "added_in_g1": sorted(p1a - p0a),
                    "gold_in_added": sorted((p1a - p0a) & gold),
                })

        diff_dc = f1_d1 - f1_c1
        if tier == "V0":
            v0_diffs_dc.append(diff_dc)
        else:
            v14_diffs_dc.append(diff_dc)

        if V532_OPTIONAL_CTRL_ARM in r1["arms"]:
            f1_ctrl = compute_method_set_metrics(set(r1["arms"][V532_OPTIONAL_CTRL_ARM]["final_pred"]), gold)["f1"]
            diff_dctrl = f1_d1 - f1_ctrl
            if tier == "V0":
                v0_diffs_dctrl.append(diff_dctrl)
            else:
                v14_diffs_dctrl.append(diff_dctrl)

    def _sum_contrib(vals: list[float]) -> dict[str, Any]:
        return {
            "n_pos": len(vals),
            "mean_delta_f1": round(sum(vals) / len(vals), 6) if vals else 0.0,
            "contribution_to_overall_macro_pp": round(100.0 * sum(vals) / n_pos, 4) if n_pos else 0.0,
            "wins": sum(1 for v in vals if v > 1e-9),
            "ties": sum(1 for v in vals if abs(v) <= 1e-9),
            "losses": sum(1 for v in vals if v < -1e-9),
        }

    return {
        "n_pos": n_pos,
        "D_macro_f1": {"G0": g0_d, "G1": g1_d, "G2": g2_d},
        "C_macro_f1": {"G0": g0_c, "G1": g1_c},
        "CTRL_macro_f1": ctrl,
        "edit_location_bug_impact_on_D_macro_pp": round(100.0 * (g1_d - g0_d), 4),
        "edit_location_bug_impact_on_C_macro_pp": round(100.0 * (g1_c - g0_c), 4),
        "D_minus_C_G0_pp": round(100.0 * (g0_d - g0_c), 4),
        "D_minus_C_G1_pp": round(100.0 * (g1_d - g1_c), 4),
        "D_minus_C_shift_G1_minus_G0_pp": round(100.0 * ((g1_d - g1_c) - (g0_d - g0_c)), 4),
        "D_minus_CTRL_G0_pp": round(100.0 * (g0_d - ctrl), 4) if ctrl is not None else None,
        "D_minus_CTRL_G1_pp": round(100.0 * (g1_d - ctrl), 4) if ctrl is not None else None,
        "remaining_G1_D_minus_C_by_v_tier": {
            "V0": _sum_contrib(v0_diffs_dc),
            "V1_to_V4": _sum_contrib(v14_diffs_dc),
        },
        "remaining_G1_D_minus_CTRL_by_v_tier": {
            "V0": _sum_contrib(v0_diffs_dctrl),
            "V1_to_V4": _sum_contrib(v14_diffs_dctrl),
        }
        if ctrl is not None
        else None,
        "changed_pos_tasks_D_G0_to_G1": task_changes_d,
        "changed_pos_tasks_ABC_G0_to_G1": task_changes_other,
    }


def run_phase36_offline_reeval(
    *,
    sealed_runs_jsonl: Path = DEFAULT_SEALED_RUNS_JSONL,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    host_labels_path: Path = DEFAULT_HOST_LABELS,
    historical_phase3_jsonl: Path | None = DEFAULT_HISTORICAL_PHASE3_JSONL,
    host_eval_dir: Path = DEFAULT_HOST_EVAL_DIR,
    expected_sealed_sha256: str | None = EXPECTED_SEALED_SHA256,
    n_iter: int = 10_000,
) -> dict[str, Any]:
    """Run full read-only Phase 3.6 `G0 / G1 / G2` offline re-evaluation."""
    if not sealed_runs_jsonl.is_file():
        raise FileNotFoundError(f"Sealed ledger not found: {sealed_runs_jsonl}")
    sha_before = sha256_file(sealed_runs_jsonl)
    if expected_sealed_sha256 and sha_before != expected_sealed_sha256:
        raise RuntimeError(
            f"Sealed ledger SHA-256 mismatch before re-eval: got {sha_before}, expected {expected_sealed_sha256}"
        )

    exec_runs_dir = sealed_runs_jsonl.parent / "runs"
    sealed_rows = [
        json.loads(ln) for ln in sealed_runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    labels_doc = read_json(host_labels_path)
    gold_by_tid = {
        str(k): set(v.get("gold_testcases") or [])
        for k, v in (labels_doc.get("tasks") or labels_doc).items()
        if isinstance(v, dict)
    }

    rows_by_policy: dict[str, list[dict[str, Any]]] = {p: [] for p in ALLOWED_GATE_POLICIES}
    parity_checked = 0
    parity_mismatches: list[dict[str, Any]] = []
    quarantine_transitions: list[dict[str, Any]] = []
    non_canonical_accepted_g1: list[dict[str, Any]] = []

    for row in sealed_rows:
        tid = str(row["task_id"])
        ws = _resolve_workspace_root(stage1_root, tid)
        canon_p0 = list(row.get("canonical_p0") or [])
        gold = gold_by_tid.get(tid, set())
        is_pos = len(gold) > 0
        arms_src = row.get("arms") or {}

        policy_rows: dict[str, dict[str, Any]] = {}
        for p in ALLOWED_GATE_POLICIES:
            new_row = copy.deepcopy(row)
            new_row["reeval_gate_policy"] = p
            policy_rows[p] = new_row

        for arm in V532_STAGE2_ARMS:
            if arm not in arms_src:
                continue
            ar_src = arms_src[arm]
            resp_path = exec_runs_dir / tid / arm / "output" / "final-response.txt"
            if not resp_path.is_file():
                raise FileNotFoundError(f"Missing sealed raw response: {resp_path}")
            raw_text = resp_path.read_text(encoding="utf-8")
            raw_edit_locs = _extract_raw_add_edit_locations(raw_text)

            parsed_by_policy: dict[str, dict[str, Any]] = {}
            for p in ALLOWED_GATE_POLICIES:
                if ar_src.get("execution_failed"):
                    ar_new = copy.deepcopy(ar_src)
                    ar_new["reeval_gate_policy"] = p
                    ar_new["final_pred"] = list(canon_p0)
                    ar_new["p1_unfiltered_ids"] = list(canon_p0)
                    ar_new["fallback_to_p0"] = True
                    policy_rows[p]["arms"][arm] = ar_new
                    continue
                res = parse_and_apply_v532_structured_delta(
                    repo_root=ws,
                    canonical_p0=canon_p0,
                    raw_text=raw_text,
                    gate_policy=p,
                )
                parsed_by_policy[p] = res
                ar_new = copy.deepcopy(ar_src)
                ar_new["reeval_gate_policy"] = p
                if not res["ok"]:
                    ar_new["final_pred"] = list(canon_p0)
                    ar_new["p1_unfiltered_ids"] = list(canon_p0)
                    ar_new["parse_failed"] = True
                    ar_new["fallback_to_p0"] = True
                    ar_new["valid_add"] = []
                    ar_new["valid_remove"] = []
                else:
                    ar_new["final_pred"] = list(res["p1"])
                    ar_new["p1_unfiltered_ids"] = list(res["p1_unfiltered_ids"])
                    ar_new["valid_add"] = list(res["valid_add"])
                    ar_new["valid_remove"] = list(res["valid_remove"])
                    ar_new["quarantined_add"] = list(res["quarantined_add"])
                    ar_new["quarantined_remove"] = list(res["quarantined_remove"])
                    ar_new["non_canonical_edit_locations"] = list(res["non_canonical_edit_locations"])
                policy_rows[p]["arms"][arm] = ar_new

            if "G0" in parsed_by_policy:
                parity_checked += 1
                g0_res = parsed_by_policy["G0"]
                if (
                    g0_res["p1"] != ar_src.get("final_pred")
                    or g0_res["p1_unfiltered_ids"] != ar_src.get("p1_unfiltered_ids")
                    or g0_res["quarantined_add"] != ar_src.get("quarantined_add")
                ):
                    parity_mismatches.append({
                        "task_id": tid,
                        "arm": arm,
                        "sealed_final_pred": ar_src.get("final_pred"),
                        "reeval_g0_p1": g0_res["p1"],
                        "sealed_unfiltered": ar_src.get("p1_unfiltered_ids"),
                        "reeval_g0_unfiltered": g0_res["p1_unfiltered_ids"],
                        "sealed_q_add": ar_src.get("quarantined_add"),
                        "reeval_g0_q_add": g0_res["quarantined_add"],
                    })

                g1_res = parsed_by_policy["G1"]
                g2_res = parsed_by_policy["G2"]
                g1_valid_set = set(g1_res["valid_add"])
                g2_valid_set = set(g2_res["valid_add"])
                g1_q_by_tid: dict[str, str] = {}
                for q1 in g1_res["quarantined_add"]:
                    key1 = str(q1.get("test_id") or q1.get("raw_test_id") or "")
                    if key1 and key1 not in g1_q_by_tid:
                        g1_q_by_tid[key1] = str(q1.get("reason") or "unknown")

                for nc in g1_res["non_canonical_edit_locations"]:
                    non_canonical_accepted_g1.append({
                        "task_id": tid,
                        "arm": arm,
                        "is_pos_task": is_pos,
                        "test_id": nc["test_id"],
                        "is_gold": nc["test_id"] in gold,
                        "edit_location": nc["edit_location"],
                    })

                for q0 in g0_res["quarantined_add"]:
                    q_tid = str(q0.get("test_id") or "")
                    raw_tid = str(q0.get("raw_test_id") or "")
                    q0_reason = str(q0.get("reason") or "unknown")
                    in_gold = bool(q_tid) and (q_tid in gold)
                    if q_tid and q_tid in g1_valid_set:
                        g1_outcome = "released_in_G1"
                        g1_reason = None
                    else:
                        g1_outcome = "blocked_in_G1"
                        g1_reason = g1_q_by_tid.get(q_tid) or g1_q_by_tid.get(raw_tid) or "blocked_other"
                    g2_outcome = "released_in_G2" if (q_tid and q_tid in g2_valid_set) else "blocked_in_G2"
                    quarantine_transitions.append({
                        "task_id": tid,
                        "arm": arm,
                        "is_pos_task": is_pos,
                        "p0_count": len(canon_p0),
                        "test_id": q_tid or None,
                        "raw_test_id": raw_tid,
                        "is_gold": in_gold,
                        "raw_edit_location": raw_edit_locs.get(raw_tid) or raw_edit_locs.get(q_tid) or None,
                        "g0_reason": q0_reason,
                        "g1_outcome": g1_outcome,
                        "g1_block_reason": g1_reason,
                        "g2_outcome": g2_outcome,
                    })

        if V532_OPTIONAL_CTRL_ARM in arms_src:
            for p in ALLOWED_GATE_POLICIES:
                ctrl_copy = copy.deepcopy(arms_src[V532_OPTIONAL_CTRL_ARM])
                ctrl_copy["reeval_gate_policy"] = p
                policy_rows[p]["arms"][V532_OPTIONAL_CTRL_ARM] = ctrl_copy

        for p in ALLOWED_GATE_POLICIES:
            rows_by_policy[p].append(policy_rows[p])

    if parity_mismatches:
        raise RuntimeError(
            f"G0 exact parity FAILED on {len(parity_mismatches)}/{parity_checked} runs; "
            f"first mismatch: {parity_mismatches[0]}"
        )

    derived_root = host_eval_dir / "derived-runs"
    score_by_policy: dict[str, dict[str, Any]] = {}
    for p in ALLOWED_GATE_POLICIES:
        p_dir = derived_root / p
        p_dir.mkdir(parents=True, exist_ok=True)
        p_jsonl = p_dir / "stage2-runs.jsonl"
        _write_jsonl(p_jsonl, rows_by_policy[p])
        if exec_runs_dir.is_dir():
            _ensure_runs_symlink(p_dir, exec_runs_dir)
        score_by_policy[p] = score_v532_stage2_runs(
            runs_jsonl=p_jsonl,
            host_labels_path=host_labels_path,
            historical_phase3_jsonl=historical_phase3_jsonl if (historical_phase3_jsonl and historical_phase3_jsonl.is_file()) else None,
            n_iter=n_iter,
        )

    # Inject transient _exec_runs_root for VR tier lookup in decomposition only
    rows_for_decomp = copy.deepcopy(rows_by_policy)
    for p in ("G0", "G1"):
        for r in rows_for_decomp[p]:
            r["_exec_runs_root"] = str(exec_runs_dir)
    decomp = _compute_tier_decomposition(
        rows_by_policy=rows_for_decomp,
        gold_by_tid=gold_by_tid,
        score_by_policy=score_by_policy,
    )

    # Answer Q1 / Q2 quantitatively from transition ledger
    g0_blocked_gold = [t for t in quarantine_transitions if t["is_gold"]]
    g0_blocked_fp = [t for t in quarantine_transitions if not t["is_gold"]]
    fp_released_g1 = [t for t in g0_blocked_fp if t["g1_outcome"] == "released_in_G1"]
    fp_still_blocked_g1 = [t for t in g0_blocked_fp if t["g1_outcome"] == "blocked_in_G1"]
    fp_released_g1_by_arm_pool: dict[str, dict[str, int]] = {}
    for arm in V532_STAGE2_ARMS:
        sub = [t for t in fp_released_g1 if t["arm"] == arm]
        fp_released_g1_by_arm_pool[arm] = {
            "total": len(sub),
            "pos_tasks": sum(1 for t in sub if t["is_pos_task"]),
            "neg_tasks": sum(1 for t in sub if not t["is_pos_task"]),
        }

    g1_block_reasons_fp = Counter(str(t["g1_block_reason"] or "unknown") for t in fp_still_blocked_g1)
    g0_block_reasons_all = Counter(
        "invalid_edit_location" if str(t["g0_reason"]).startswith("invalid_edit_location:") else str(t["g0_reason"])
        for t in quarantine_transitions
    )

    arm_comparison: dict[str, dict[str, Any]] = {}
    for p in ALLOWED_GATE_POLICIES:
        sc = score_by_policy[p]
        arm_comparison[p] = {
            arm: _build_arm_snapshot(sc["arms"][arm], sc["gate_net_effect"][arm])
            for arm in sc["arms_present"]
        }

    contrasts_comparison: dict[str, dict[str, Any]] = {}
    for p in ALLOWED_GATE_POLICIES:
        sc = score_by_policy[p]
        contrasts_comparison[p] = {
            "primary_RQs": sc["contrasts"],
            "aux_contrasts": sc["aux_contrasts"],
        }

    sha_after = sha256_file(sealed_runs_jsonl)
    if sha_after != sha_before:
        raise RuntimeError(f"CRITICAL: sealed ledger mutated during re-eval ({sha_before} -> {sha_after})")

    report = {
        "schema": "v532-phase36-offline-reeval-v1",
        "evaluated_at": now_utc(),
        "live_model_calls_made": 0,
        "api_cost_usd": 0.0,
        "sealed_runs_jsonl": str(sealed_runs_jsonl),
        "sealed_sha256_before": sha_before,
        "sealed_sha256_after": sha_after,
        "sealed_unchanged": sha_before == sha_after,
        "g0_parity_checked_runs": parity_checked,
        "g0_parity_mismatch_count": len(parity_mismatches),
        "native_baseline": score_by_policy["G0"]["native_baseline"],
        "quarantine_summary": {
            "total_g0_quarantined_adds": len(quarantine_transitions),
            "g0_reasons_grouped": dict(sorted(g0_block_reasons_all.items())),
            "q1_gold_tp_recovery": {
                "g0_blocked_gold_tp_total": len(g0_blocked_gold),
                "recovered_in_g1_count": sum(1 for t in g0_blocked_gold if t["g1_outcome"] == "released_in_G1"),
                "still_blocked_in_g1_count": sum(1 for t in g0_blocked_gold if t["g1_outcome"] == "blocked_in_G1"),
                "items": g0_blocked_gold,
            },
            "q2_fp_release": {
                "g0_blocked_fp_total": len(g0_blocked_fp),
                "released_in_g1_count": len(fp_released_g1),
                "released_in_g1_pos_tasks": sum(1 for t in fp_released_g1 if t["is_pos_task"]),
                "released_in_g1_neg_tasks": sum(1 for t in fp_released_g1 if not t["is_pos_task"]),
                "released_in_g1_by_arm_pool": fp_released_g1_by_arm_pool,
                "still_blocked_in_g1_count": len(fp_still_blocked_g1),
                "still_blocked_in_g1_reasons": dict(sorted(g1_block_reasons_fp.items())),
                "released_in_g2_total": sum(1 for t in g0_blocked_fp if t["g2_outcome"] == "released_in_G2"),
                "released_in_g1_items": fp_released_g1,
                "still_blocked_in_g1_items": fp_still_blocked_g1,
            },
            "non_canonical_edit_locations_accepted_in_g1": non_canonical_accepted_g1,
        },
        "arm_comparison": arm_comparison,
        "contrasts_comparison": contrasts_comparison,
        "q4_D_drop_decomposition": decomp,
        "full_scores_by_policy": score_by_policy,
    }

    out_path = host_eval_dir / "phase36-g0-g1-g2-reeval.json"
    write_json(out_path, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sealed-runs-jsonl", type=Path, default=DEFAULT_SEALED_RUNS_JSONL)
    parser.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    parser.add_argument("--host-labels", type=Path, default=DEFAULT_HOST_LABELS)
    parser.add_argument("--historical-phase3-jsonl", type=Path, default=DEFAULT_HISTORICAL_PHASE3_JSONL)
    parser.add_argument("--host-eval-dir", type=Path, default=DEFAULT_HOST_EVAL_DIR)
    parser.add_argument("--n-iter", type=int, default=10_000)
    args = parser.parse_args()

    rep = run_phase36_offline_reeval(
        sealed_runs_jsonl=args.sealed_runs_jsonl,
        stage1_root=args.stage1_root,
        host_labels_path=args.host_labels,
        historical_phase3_jsonl=args.historical_phase3_jsonl,
        host_eval_dir=args.host_eval_dir,
        n_iter=args.n_iter,
    )
    compact = {
        "evaluated_at": rep["evaluated_at"],
        "sealed_unchanged": rep["sealed_unchanged"],
        "g0_parity_checked_runs": rep["g0_parity_checked_runs"],
        "g0_parity_mismatch_count": rep["g0_parity_mismatch_count"],
        "output_json": str(args.host_eval_dir / "phase36-g0-g1-g2-reeval.json"),
        "q1_recovered_gold": (
            f"{rep['quarantine_summary']['q1_gold_tp_recovery']['recovered_in_g1_count']}"
            f"/{rep['quarantine_summary']['q1_gold_tp_recovery']['g0_blocked_gold_tp_total']}"
        ),
        "q2_fp_released_g1": (
            f"{rep['quarantine_summary']['q2_fp_release']['released_in_g1_count']}"
            f"/{rep['quarantine_summary']['q2_fp_release']['g0_blocked_fp_total']}"
        ),
        "q2_fp_still_blocked_g1": rep["quarantine_summary"]["q2_fp_release"]["still_blocked_in_g1_reasons"],
        "macro_f1_by_policy": {
            p: {a: round(100.0 * d["macro_f1"], 2) for a, d in ad.items()}
            for p, ad in rep["arm_comparison"].items()
        },
        "d_drop_decomp": {
            k: v
            for k, v in rep["q4_D_drop_decomposition"].items()
            if k not in {"changed_pos_tasks_D_G0_to_G1", "changed_pos_tasks_ABC_G0_to_G1"}
        },
    }
    print(json.dumps(compact, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
