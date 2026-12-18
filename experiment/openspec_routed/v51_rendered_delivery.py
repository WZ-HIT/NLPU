"""v5.1.5 T6a: Actual rendered `displayed_candidate_ids` delivery & 8/12/16 KiB budget auditor.

Strict invariants:
1. Projects candidates STRICTLY in T5b `ranked-oof.jsonl` order via `render_location_pair(..., ordered_candidate_ids=...)`.
2. Main table: `max_bytes = 8192` UTF-8 bytes across `k in (4, 6, 8, 12)` for `R0`, `B0`, `B3`.
3. Fixed-location budget scaling (`12288` / `16384` UTF-8 bytes): LOCKS the exact `8192`-byte
   `displayed_candidate_ids` and `locations` table, expanding ONLY `relations` (never swaps candidates!).
4. Pure-public `selected-candidates.jsonl` contains ZERO gold labels, ZERO scores, ZERO historical error tags.
5. Host-only `rank-width-rendered.csv` recomputes visible FN, FP, TP, full-evidence coverage, distractors,
   and `k=8` vs `k=12` added/evicted/retained deltas.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_oracle_analysis import _set_metrics, compute_five_oracles

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    ANALYZER_VERSION,
    build_or_load_source_index,
    extract_task_evidence,
    render_location_pair,
)

DELIVERY_CONFIG_VERSION = "v515-t6-rendered-delivery-v2"
MAIN_WIDTHS_K: tuple[int, ...] = (4, 6, 8, 12)
MAIN_RANKERS: tuple[str, ...] = ("R0", "R1", "B0", "B3")
MAIN_BUDGET_BYTES = 8_192
EXPANDED_BUDGETS_BYTES: tuple[int, ...] = (12_288, 16_384)
EXPANDED_RANKERS: tuple[str, ...] = ("R0", "R1", "B0", "B3")
EXPANDED_WIDTHS_K: tuple[int, ...] = (8, 12)

FORBIDDEN_PUBLIC_KEYS: frozenset[str] = frozenset({
    "gold_testcases", "gold_set", "fn_covered", "fp_covered", "tp_covered",
    "joint_f1", "base_f1", "delta_f1_pp", "add_score", "review_score", "raw_score",
})


def _render_single_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    """Render all requested `(ranker, k, max_bytes)` configs for one sealed `(model, task_id)`."""
    (
        model,
        tid,
        tgt_meta,
        p0,
        cache_dir_str,
        oof_mixed_by_rk,
        rankers,
        widths_k,
        expanded_budgets,
        expanded_rankers,
        expanded_widths,
    ) = args_tuple

    s1_tdir = Path(tgt_meta["task_dir"])
    ws = s1_tdir / "workspace"
    task_md_path = s1_tdir / "experiment-inputs/task.md"
    task_md = task_md_path.read_text(encoding="utf-8")
    task_md_sha = sha256_file(task_md_path)
    p0_sha = hashlib.sha256(
        json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()

    cache_dir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cache_dir, use_disk_cache=(cache_dir is not None))
    bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)
    d_set = {g.test_id for g in bundle.groups}

    selected_records: list[dict[str, Any]] = []
    audit_issues: list[dict[str, Any]] = []
    # Keep 8 KiB displayed IDs & locations_sha256 per (ranker, k) to lock 12/16 KiB
    locked_8kib: dict[tuple[str, int], tuple[list[str], str]] = {}

    def _pack_record(rk: str, k_val: int, budget: int, locked: bool, ord_ids: list[str]) -> dict[str, Any]:
        lpair = render_location_pair(
            index=idx,
            bundle=bundle,
            canonical_p0=p0,
            max_groups=max(k_val, len(ord_ids)) if locked else k_val,
            max_bytes=budget,
            ordered_candidate_ids=ord_ids,
        )
        # Verify invariants
        if lpair.l_locations_sha256 != lpair.s_locations_sha256 or lpair.locations_sha256 != lpair.l_locations_sha256:
            audit_issues.append({"model": model, "task_id": tid, "ranker": rk, "k": k_val, "max_bytes": budget, "error": "l_s_locations_sha_mismatch"})
        if lpair.l_bytes > budget or lpair.s_bytes > budget:
            audit_issues.append({"model": model, "task_id": tid, "ranker": rk, "k": k_val, "max_bytes": budget, "error": f"budget_exceeded:{lpair.l_bytes}/{lpair.s_bytes}>{budget}"})
        if lpair.audit_errors:
            audit_issues.append({"model": model, "task_id": tid, "ranker": rk, "k": k_val, "max_bytes": budget, "error": f"audit_errors:{len(lpair.audit_errors)}"})
        outside_d = [cid for cid in lpair.displayed_candidate_ids if cid not in d_set]
        if outside_d:
            audit_issues.append({"model": model, "task_id": tid, "ranker": rk, "k": k_val, "max_bytes": budget, "error": f"outside_frozen_D:{outside_d[:3]}"})

        cands_with_rel = sorted({
            lpair.displayed_candidate_ids[r["candidate"] - 1]
            for r in lpair.relations
            if 1 <= int(r["candidate"]) <= len(lpair.displayed_candidate_ids)
        })
        return {
            "config_version": DELIVERY_CONFIG_VERSION,
            "analyzer_version": ANALYZER_VERSION,
            "model": model,
            "task_id": tid,
            "base_sha": str(tgt_meta.get("base_sha") or ""),
            "tree_sha256": idx.tree_sha256,
            "task_md_sha256": task_md_sha,
            "p0_sha256": p0_sha,
            "ranker": rk,
            "k": int(k_val),
            "max_bytes": int(budget),
            "locations_locked_from_8kib": bool(locked),
            "requested_candidate_ids": list(ord_ids),
            "displayed_candidate_ids": list(lpair.displayed_candidate_ids),
            "candidates_with_relations": cands_with_rel,
            "locations": list(lpair.locations),
            "locations_sha256": lpair.locations_sha256,
            "l_locations_sha256": lpair.l_locations_sha256,
            "s_locations_sha256": lpair.s_locations_sha256,
            "relations_sha256": lpair.relations_sha256,
            "rendered_fact_ids": list(lpair.rendered_fact_ids),
            "relation_count": len(lpair.relations),
            "l_bytes": int(lpair.l_bytes),
            "s_bytes": int(lpair.s_bytes),
            "locations_overflowed_budget": bool(lpair.locations_overflowed_budget),
            "omitted_candidate_count": int(lpair.omitted_candidate_count),
            "truncation_reason": lpair.truncation_reason,
            "audit_error_count": len(lpair.audit_errors),
        }

    # 1. Main 8 KiB table
    for rk in rankers:
        for k_val in widths_k:
            ord_ids = list((oof_mixed_by_rk.get(rk) or {}).get(str(k_val)) or [])
            rec = _pack_record(rk, k_val, MAIN_BUDGET_BYTES, False, ord_ids)
            selected_records.append(rec)
            locked_8kib[(rk, k_val)] = (rec["displayed_candidate_ids"], rec["locations_sha256"])

    # 2. Fixed-location 12/16 KiB scaling (STRICTLY locks 8 KiB displayed_candidate_ids!)
    for rk in expanded_rankers:
        if rk not in rankers:
            continue
        for k_val in expanded_widths:
            if (rk, k_val) not in locked_8kib:
                continue
            base_ids, base_loc_sha = locked_8kib[(rk, k_val)]
            for exp_b in expanded_budgets:
                rec = _pack_record(rk, k_val, exp_b, True, base_ids)
                if rec["locations_sha256"] != base_loc_sha or rec["displayed_candidate_ids"] != base_ids:
                    audit_issues.append({
                        "model": model, "task_id": tid, "ranker": rk, "k": k_val, "max_bytes": exp_b,
                        "error": "fixed_location_lock_violated_on_expanded_budget",
                    })
                selected_records.append(rec)

    return {
        "model": model,
        "task_id": tid,
        "records": selected_records,
        "audit_issues": audit_issues,
    }


def run_rendered_delivery_audit(
    *,
    ranked_oof_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    public_output_dir: Path,
    host_output_dir: Path | None = None,
    train_labels_path: Path | None = None,
    source_index_cache_dir: Path | None = None,
    rankers: tuple[str, ...] = MAIN_RANKERS,
    widths_k: tuple[int, ...] = MAIN_WIDTHS_K,
    expanded_budgets: tuple[int, ...] = EXPANDED_BUDGETS_BYTES,
    expanded_rankers: tuple[str, ...] = EXPANDED_RANKERS,
    expanded_widths: tuple[int, ...] = EXPANDED_WIDTHS_K,
    workers: int = 1,
) -> dict[str, Any]:
    """Run T6a rendered delivery export (`selected-candidates.jsonl`, `delivery-audit.json`) and host scoring."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    # Load ranked-oof.jsonl grouped by (model, task_id) -> {ranker: mixed_top_k}
    oof_by_mt: dict[tuple[str, str], dict[str, dict[str, list[str]]]] = defaultdict(dict)
    for ln in ranked_oof_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        oof_by_mt[(str(r["model"]), str(r["task_id"]))][str(r["ranker"])] = dict(r.get("mixed_top_k") or {})

    jobs: list[tuple[Any, ...]] = []
    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    splits_by_m: dict[str, dict[str, str]] = {}

    for m in models:
        m_s1 = stage1_root / m
        seals_by_m[m] = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        tgt_meta_by_tid: dict[str, dict[str, Any]] = {}
        sp: dict[str, str] = {}
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    tgt_meta_by_tid[tgt["task_id"]] = tgt
                    sp[tgt["task_id"]] = sname
        splits_by_m[m] = sp

        for tid in sorted(tgt_meta_by_tid.keys()):
            seal = seals_by_m[m].get(tid)
            if not seal or seal.get("sealed") is not True:
                continue
            p0 = list(seal.get("canonical_p0") or [])
            jobs.append((
                m,
                tid,
                tgt_meta_by_tid[tid],
                p0,
                str(source_index_cache_dir) if source_index_cache_dir is not None else "",
                oof_by_mt.get((m, tid)) or {},
                rankers,
                widths_k,
                expanded_budgets,
                expanded_rankers,
                expanded_widths,
            ))

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            results = list(pool.map(_render_single_task_worker, jobs))
    else:
        results = [_render_single_task_worker(j) for j in jobs]

    sel_path = public_output_dir / "selected-candidates.jsonl"
    all_records: list[dict[str, Any]] = []
    all_issues: list[dict[str, Any]] = []
    overflow_counts: dict[tuple[str, str, int, int], int] = defaultdict(int)
    leak_errors = 0

    with sel_path.open("w", encoding="utf-8") as fh:
        for res in results:
            all_issues.extend(res["audit_issues"])
            for rec in res["records"]:
                if FORBIDDEN_PUBLIC_KEYS & set(rec.keys()):
                    leak_errors += 1
                    all_issues.append({"model": rec["model"], "task_id": rec["task_id"], "error": "forbidden_host_key_in_public"})
                if rec["locations_overflowed_budget"]:
                    overflow_counts[(rec["model"], rec["ranker"], rec["k"], rec["max_bytes"])] += 1
                all_records.append(rec)
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # k=8 vs k=12 added / evicted / retained report (purely public set comparison)
    by_cfg_task: dict[tuple[str, str, int, int], dict[str, dict[str, Any]]] = defaultdict(dict)
    for rec in all_records:
        by_cfg_task[(rec["model"], rec["ranker"], rec["k"], rec["max_bytes"])][rec["task_id"]] = rec

    k8_vs_k12: dict[str, Any] = {}
    for m in models:
        for rk in rankers:
            m8 = by_cfg_task.get((m, rk, 8, MAIN_BUDGET_BYTES)) or {}
            m12 = by_cfg_task.get((m, rk, 12, MAIN_BUDGET_BYTES)) or {}
            if not m8 or not m12:
                continue
            added_cnt = 0
            evicted_cnt = 0
            retained_cnt = 0
            for tid in sorted(set(m8) & set(m12)):
                s8 = set(m8[tid]["displayed_candidate_ids"])
                s12 = set(m12[tid]["displayed_candidate_ids"])
                added_cnt += len(s12 - s8)
                evicted_cnt += len(s8 - s12)
                retained_cnt += len(s8 & s12)
            k8_vs_k12[f"{m}::{rk}"] = {
                "tasks_compared": len(set(m8) & set(m12)),
                "added_in_k12": added_cnt,
                "evicted_from_k8": evicted_cnt,
                "retained_from_k8": retained_cnt,
            }

    audit_doc = {
        "schema": "v515-t6-delivery-audit-v1",
        "config_version": DELIVERY_CONFIG_VERSION,
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "selected_candidates_sha256": sha256_file(sel_path),
        "total_selected_records": len(all_records),
        "audit_issue_count": len(all_issues),
        "public_leak_errors": leak_errors,
        "locations_overflow_by_config": {
            f"{m}::{rk}::k{k}::b{b}": cnt for (m, rk, k, b), cnt in sorted(overflow_counts.items())
        },
        "k8_vs_k12_transitions": k8_vs_k12,
        "issues_sample": all_issues[:20],
        "passed": len(all_issues) == 0 and leak_errors == 0,
    }
    write_json(public_output_dir / "delivery-audit.json", audit_doc)

    # Host-only rendered Oracle evaluation (`rank-width-rendered.csv`)
    rw_rows: list[dict[str, Any]] = []
    if host_output_dir is not None and train_labels_path is not None:
        raw_lbl = read_json(train_labels_path)
        all_labels = raw_lbl.get("labels", raw_lbl)

        for (m, rk, k_val, budget), tmap in sorted(by_cfg_task.items()):
            pos_tasks: list[dict[str, Any]] = []
            neg_tasks: list[dict[str, Any]] = []
            for tid, sname in sorted(splits_by_m[m].items()):
                seal = seals_by_m[m].get(tid) or {}
                is_sealed = bool(seal.get("sealed"))
                p0_set = set(seal.get("canonical_p0") or []) if is_sealed else set()
                if sname == "train_pos157":
                    lv = all_labels.get(tid)
                    g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                    if g_set:
                        pos_tasks.append({"task_id": tid, "sealed": is_sealed, "p0_set": p0_set, "gold_set": g_set})
                elif sname == "train_neg40":
                    neg_tasks.append({"task_id": tid, "sealed": is_sealed, "p0_set": p0_set})

            n = len(pos_tasks)
            base_f1_sum = 0.0
            sums = {op: 0.0 for op in ("Joint", "Add", "Remove", "First-hit", "Swap")}
            fn_cov = 0
            fn_prs = 0
            fn_with_rel = 0
            fp_cov = 0
            tp_cov = 0
            disp_total = 0
            disp_with_rel = 0
            rel_total = 0
            extra_distr = 0
            overflow_pos = 0

            for t in pos_tasks:
                tid = t["task_id"]
                p0_set = t["p0_set"]
                g_set = t["gold_set"]
                _, _, _, bf1 = _set_metrics(p0_set, g_set)
                base_f1_sum += bf1
                rec = tmap.get(tid)
                ord_b = list(rec["displayed_candidate_ids"]) if (t["sealed"] and rec) else []
                rel_cands = set(rec["candidates_with_relations"]) if (t["sealed"] and rec) else set()
                if rec and rec["locations_overflowed_budget"]:
                    overflow_pos += 1
                if rec:
                    rel_total += int(rec["relation_count"])
                b_set = set(ord_b)
                disp_total += len(b_set)
                disp_with_rel += len(b_set & rel_cands)

                fn_set = g_set - p0_set
                fp_set = p0_set - g_set
                tp_set = p0_set & g_set
                c_fn = len(fn_set & b_set)
                fn_cov += c_fn
                if c_fn > 0:
                    fn_prs += 1
                fn_with_rel += len(fn_set & rel_cands)
                fp_cov += len(fp_set & b_set)
                tp_cov += len(tp_set & b_set)
                extra_distr += len(b_set - (p0_set | g_set))

                res = compute_five_oracles(p0_set, g_set, ord_b)
                for op in sums:
                    sums[op] += _set_metrics(res[op], g_set)[3]

            neg_distr = sum(
                len(set((tmap.get(t["task_id"]) or {}).get("displayed_candidate_ids") or []) - t["p0_set"])
                for t in neg_tasks if t["sealed"]
            )
            neg_empty_distr = sum(
                len(set((tmap.get(t["task_id"]) or {}).get("displayed_candidate_ids") or []))
                for t in neg_tasks if t["sealed"] and len(t["p0_set"]) == 0
            )
            base_macro = base_f1_sum / max(1, n)
            rw_rows.append({
                "model": m,
                "ranker": rk,
                "k": k_val,
                "max_bytes": budget,
                "locations_locked_8kib": budget > MAIN_BUDGET_BYTES,
                "pos_tasks": n,
                "joint_gain_pp": round(((sums["Joint"] / max(1, n)) - base_macro) * 100.0, 4),
                "add_gain_pp": round(((sums["Add"] / max(1, n)) - base_macro) * 100.0, 4),
                "remove_gain_pp": round(((sums["Remove"] / max(1, n)) - base_macro) * 100.0, 4),
                "fn_covered": fn_cov,
                "fn_prs": fn_prs,
                "fn_with_relation": fn_with_rel,
                "fp_covered": fp_cov,
                "tp_covered": tp_cov,
                "displayed_total": disp_total,
                "displayed_with_relation": disp_with_rel,
                "total_relations_rendered": rel_total,
                "extra_distractors": extra_distr,
                "neg40_distractors": neg_distr,
                "neg40_empty_distractors": neg_empty_distr,
                "locations_overflow_pos_tasks": overflow_pos,
            })

        rw_path = host_output_dir / "rank-width-rendered.csv"
        if rw_rows:
            with rw_path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rw_rows[0].keys()))
                w.writeheader()
                w.writerows(rw_rows)

        # Host-only k=8 vs k=12 FN/FP/distractor transition report
        k812_host_rows: list[dict[str, Any]] = []
        for m in models:
            for rk in rankers:
                m8 = by_cfg_task.get((m, rk, 8, MAIN_BUDGET_BYTES)) or {}
                m12 = by_cfg_task.get((m, rk, 12, MAIN_BUDGET_BYTES)) or {}
                if not m8 or not m12:
                    continue
                add_fn = evict_fn = ret_fn = 0
                add_fp = evict_fp = ret_fp = 0
                add_distr = evict_distr = ret_distr = 0
                for tid, sname in sorted(splits_by_m[m].items()):
                    if sname != "train_pos157" or tid not in m8 or tid not in m12:
                        continue
                    lv = all_labels.get(tid)
                    g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                    if not g_set:
                        continue
                    seal = seals_by_m[m].get(tid) or {}
                    p0_set = set(seal.get("canonical_p0") or [])
                    fn_s = g_set - p0_set
                    fp_s = p0_set - g_set
                    s8 = set(m8[tid]["displayed_candidate_ids"])
                    s12 = set(m12[tid]["displayed_candidate_ids"])
                    added, evicted, retained = s12 - s8, s8 - s12, s8 & s12
                    add_fn += len(added & fn_s)
                    evict_fn += len(evicted & fn_s)
                    ret_fn += len(retained & fn_s)
                    add_fp += len(added & fp_s)
                    evict_fp += len(evicted & fp_s)
                    ret_fp += len(retained & fp_s)
                    add_distr += len(added - (p0_set | g_set))
                    evict_distr += len(evicted - (p0_set | g_set))
                    ret_distr += len(retained - (p0_set | g_set))
                k812_host_rows.append({
                    "model": m,
                    "ranker": rk,
                    "max_bytes": MAIN_BUDGET_BYTES,
                    "added_fn": add_fn,
                    "evicted_fn": evict_fn,
                    "retained_fn": ret_fn,
                    "added_fp": add_fp,
                    "evicted_fp": evict_fp,
                    "retained_fp": ret_fp,
                    "added_distractors": add_distr,
                    "evicted_distractors": evict_distr,
                    "retained_distractors": ret_distr,
                })
        if k812_host_rows:
            with (host_output_dir / "k8-vs-k12-report.csv").open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(k812_host_rows[0].keys()))
                w.writeheader()
                w.writerows(k812_host_rows)

        write_json(host_output_dir / "delivery-audit.json", audit_doc)

    return {
        "schema": "v515-t6-rendered-delivery-summary-v2",
        "live_model_calls_made": 0,
        "delivery_audit": audit_doc,
        "rank_width_rendered_rows": len(rw_rows),
        "passed": audit_doc["passed"],
    }


def export_gate_decisions_joined(
    *,
    selected_candidates_jsonl: Path,
    gate_decisions_records: list[dict[str, Any]],
    output_path: Path,
) -> dict[str, Any]:
    """T6b: Write public `gate-decisions.jsonl` joined 1-to-1 with `selected-candidates.jsonl` by `locations_sha256`.

    Verifies zero forbidden host keys and exact `(model, task_id, ranker, k, max_bytes, locations_sha256)` join.
    """
    loc_sha_by_key: dict[tuple[str, str, str, int, int], str] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        key = (str(r["model"]), str(r["task_id"]), str(r["ranker"]), int(r["k"]), int(r["max_bytes"]))
        loc_sha_by_key[key] = str(r["locations_sha256"])

    output_path.parent.mkdir(parents=True, exist_ok=True)
    join_errors: list[str] = []
    written = 0
    with output_path.open("w", encoding="utf-8") as fh:
        for rec in gate_decisions_records:
            if FORBIDDEN_PUBLIC_KEYS & set(rec.keys()):
                join_errors.append(f"forbidden_key_in_gate_decision:{rec.get('model')}/{rec.get('task_id')}")
                continue
            key = (str(rec["model"]), str(rec["task_id"]), str(rec["ranker"]), int(rec["k"]), int(rec["max_bytes"]))
            exp_sha = loc_sha_by_key.get(key)
            if exp_sha is None:
                join_errors.append(f"missing_selected_candidate_key:{key}")
                continue
            out_rec = {
                "config_version": DELIVERY_CONFIG_VERSION,
                "model": key[0],
                "task_id": key[1],
                "ranker": key[2],
                "k": key[3],
                "max_bytes": key[4],
                "locations_sha256": exp_sha,
                "policy": str(rec["policy"]),
                "triggered": bool(rec["triggered"]),
                "winning_entry": str(rec.get("winning_entry") or "none"),
                "block_reason": str(rec.get("block_reason") or "none"),
            }
            fh.write(json.dumps(out_rec, ensure_ascii=False) + "\n")
            written += 1

    return {
        "schema": "v515-t6b-gate-decisions-audit-v1",
        "written_rows": written,
        "join_error_count": len(join_errors),
        "join_errors_sample": join_errors[:10],
        "gate_decisions_sha256": sha256_file(output_path),
        "passed": len(join_errors) == 0 and written > 0,
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T6a rendered candidate delivery & budget auditor")
    parser.add_argument("--ranked-oof", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--source-index-cache", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    res = run_rendered_delivery_audit(
        ranked_oof_jsonl=args.ranked_oof,
        stage1_root=args.stage1_root,
        models=args.models,
        public_output_dir=args.public_output_dir,
        host_output_dir=args.host_output_dir,
        train_labels_path=args.train_labels,
        source_index_cache_dir=args.source_index_cache,
        workers=max(1, int(args.workers)),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
