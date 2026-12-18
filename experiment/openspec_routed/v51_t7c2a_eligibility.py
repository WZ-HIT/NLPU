"""v5.1.5 T7c.2a: Public eligibility evidence supplement exporter & host qualification ceiling auditor.

Strict separation:
1. Public side (`--public-output-dir`):
   - Processes ALL displayed candidates in `B0 Top-8 (8 KiB)` uniformly (zero PR/repo special cases).
   - Writes independent side-table `eligibility-evidence.jsonl` (does NOT touch D, B0, locations, or T8 facts).
2. Host side (`--host-output-dir` + `--train-labels` + `--t7c-oof-csv`):
   - Measures exact funnel: `originally_ineligible -> newly_eligible_with_supplement -> would_exceed_c2_threshold`
     (and `C0` threshold!), separated by `p0_empty` vs `p0_non_empty` and `pos_156` vs `neg_40`.
   - Breaks down misses into `parse_or_resolve_failed`, `insufficient_existing_evidence`, `truly_unmatched`.
   - Checks explicit STOP CONDITION: if newly eligible set is empty or adds only distractors with 0 extra
     positive theoretical gain, marks `stop_branch = True`.
   - Outputs `gate-eligibility-diff.csv`, `qualification-ceiling.csv`, and `t7c2a-summary.md`.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import json
from pathlib import Path
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    ELIGIBILITY_EVIDENCE_VERSION,
    build_or_load_source_index,
    extract_task_eligibility_evidence,
)


def _extract_worker(args_tuple: tuple[Any, ...]) -> list[dict[str, Any]]:
    model, tid, tgt_meta, disp_ids, ex_feats, cache_dir_str = args_tuple
    tdir = Path(tgt_meta["task_dir"])
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    return extract_task_eligibility_evidence(
        index=idx,
        task_id=tid,
        task_markdown=task_md,
        model_profile=model,
        base_sha=str(tgt_meta.get("base_sha") or ""),
        displayed_candidate_ids=disp_ids,
        existing_features_by_tid=ex_feats,
    )


def run_t7c2a_eligibility_audit(
    *,
    selected_candidates_jsonl: Path,
    public_features_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    public_output_dir: Path,
    host_output_dir: Path | None = None,
    train_labels_path: Path | None = None,
    t7c_oof_csv: Path | None = None,
    source_index_cache_dir: Path | None = None,
    workers: int = 1,
) -> dict[str, Any]:
    """Export public `eligibility-evidence.jsonl` and run host T7c.2a diff & stop-condition audit."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    # Load existing features for B0 Top-8 displayed candidates
    feats_by_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            feats_by_mt[(str(r["model_profile"]), str(r["task_id"]))][str(r["test_id"])] = r

    # Load B0 Top-8 8 KiB displayed candidate IDs
    disp_by_mt: dict[tuple[str, str], list[str]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if str(r["ranker"]) == "B0" and int(r["k"]) == 8 and int(r["max_bytes"]) == 8192:
            disp_by_mt[(str(r["model"]), str(r["task_id"]))] = list(r.get("displayed_candidate_ids") or [])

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
            disp_ids = disp_by_mt.get((m, tid)) or []
            if not disp_ids:
                continue
            jobs.append((
                m,
                tid,
                tgt_meta_by_tid[tid],
                disp_ids,
                feats_by_mt.get((m, tid)) or {},
                str(source_index_cache_dir) if source_index_cache_dir is not None else "",
            ))

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            results = list(pool.map(_extract_worker, jobs))
    else:
        results = [_extract_worker(j) for j in jobs]

    ev_path = public_output_dir / "eligibility-evidence.jsonl"
    ev_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    total_ev_rows = 0
    verified_ev_rows = 0
    miss_cat_counts: dict[str, int] = defaultdict(int)

    with ev_path.open("w", encoding="utf-8") as fh:
        for row_list in results:
            for r in row_list:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                ev_by_mt[(r["model_profile"], r["task_id"])].append(r)
                total_ev_rows += 1
                if r["supplement_verified"]:
                    verified_ev_rows += 1
                miss_cat_counts[str(r["miss_category"])] += 1

    pub_summary = {
        "schema": "v515-t7c2a-eligibility-evidence-summary-v1",
        "rule_version": ELIGIBILITY_EVIDENCE_VERSION,
        "exported_at": now_utc(),
        "live_model_calls_made": 0,
        "eligibility_evidence_sha256": sha256_file(ev_path),
        "total_displayed_candidate_rows": total_ev_rows,
        "supplement_verified_rows": verified_ev_rows,
        "miss_category_counts": dict(sorted(miss_cat_counts.items())),
    }
    write_json(public_output_dir / "eligibility-evidence-summary.json", pub_summary)

    # Host-only diff & qualification ceiling audit
    diff_rows: list[dict[str, Any]] = []
    ceil_rows: list[dict[str, Any]] = []
    stop_branch_by_model: dict[str, bool] = {}

    if host_output_dir is not None and train_labels_path is not None and t7c_oof_csv is not None:
        raw_lbl = read_json(train_labels_path)
        all_labels = raw_lbl.get("labels", raw_lbl)

        # Load C2 (and C0) per-task OOF records from T7c.1
        oof_by_mg_tid: dict[tuple[str, str, str], dict[str, str]] = {}
        with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if row["group"] in ("C0", "C2") and int(row["k"]) == 8 and row["budget"] == "b40":
                    oof_by_mg_tid[(row["model"], row["group"], row["task_id"])] = row

        for m in models:
            for grp in ("C2", "C0"):
                orig_inelig_empty_pos = 0
                orig_inelig_empty_pos_gain = 0.0
                newly_elig_empty_pos = 0
                newly_elig_empty_pos_gain = 0.0
                newly_elig_empty_neg = 0

                orig_inelig_nonempty_pos = 0
                orig_inelig_nonempty_pos_gain = 0.0
                newly_elig_nonempty_pos = 0
                newly_elig_nonempty_pos_gain = 0.0
                newly_elig_nonempty_neg = 0

                miss_breakdown_inelig: dict[str, int] = defaultdict(int)

                for tid, sname in sorted(splits_by_m[m].items()):
                    oof = oof_by_mg_tid.get((m, grp, tid))
                    if oof is None:
                        continue
                    if oof["block_reason"] != "no_eligible_candidate":
                        continue

                    p0_empty = (oof["p0_empty"] == "True")
                    v_j_pp = float(oof["v_joint_contrib_pp"])
                    ev_list = ev_by_mt.get((m, tid)) or []
                    seal = seals_by_m[m].get(tid) or {}
                    p0_set = set(seal.get("canonical_p0") or [])
                    lv = all_labels.get(tid)
                    g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or [])) if sname == "train_pos157" else set()
                    is_pos = (sname == "train_pos157" and len(g_set) > 0)
                    is_neg = (sname == "train_neg40")

                    # Check whether any displayed candidate (unselected if p0_non_empty) has verified supplement evidence!
                    new_ver = [
                        e for e in ev_list
                        if e["supplement_verified"] and (p0_empty or (e["test_id"] not in p0_set))
                    ]
                    has_new = len(new_ver) > 0
                    new_fn_hits = sum(1 for e in new_ver if e["test_id"] in (g_set - p0_set))

                    if not has_new:
                        cats = {e["miss_category"] for e in ev_list}
                        if "insufficient_existing_evidence" in cats:
                            miss_breakdown_inelig["insufficient_existing_evidence"] += 1
                        elif "parse_or_resolve_failed" in cats:
                            miss_breakdown_inelig["parse_or_resolve_failed"] += 1
                        else:
                            miss_breakdown_inelig["truly_unmatched"] += 1

                    if p0_empty:
                        if is_pos:
                            orig_inelig_empty_pos += 1
                            orig_inelig_empty_pos_gain += v_j_pp
                            if has_new:
                                newly_elig_empty_pos += 1
                                newly_elig_empty_pos_gain += v_j_pp
                        elif is_neg and has_new:
                            newly_elig_empty_neg += 1
                    else:
                        if is_pos:
                            orig_inelig_nonempty_pos += 1
                            orig_inelig_nonempty_pos_gain += v_j_pp
                            if has_new:
                                newly_elig_nonempty_pos += 1
                                newly_elig_nonempty_pos_gain += v_j_pp
                        elif is_neg and has_new:
                            newly_elig_nonempty_neg += 1

                    if grp == "C2" and (has_new or v_j_pp > 0.0):
                        diff_rows.append({
                            "model": m,
                            "task_id": tid,
                            "dataset": sname,
                            "p0_empty": p0_empty,
                            "orig_block_reason": oof["block_reason"],
                            "newly_eligible_by_supplement": has_new,
                            "verified_cand_count": len(new_ver),
                            "verified_fn_hits": new_fn_hits,
                            "verified_patterns": ";".join(sorted({p["pattern"] for e in new_ver for p in e["verified_paths"]})),
                            "miss_categories": ";".join(sorted({e["miss_category"] for e in ev_list})),
                            "v_joint_contrib_pp": round(v_j_pp, 6),
                        })

                stop_empty = (newly_elig_empty_pos_gain <= 1e-9)
                if grp == "C2":
                    stop_branch_by_model[m] = stop_empty

                ceil_rows.append({
                    "model": m,
                    "baseline_group": grp,
                    "p0_slice": "p0_empty",
                    "orig_ineligible_pos_tasks": orig_inelig_empty_pos,
                    "orig_ineligible_pos_gain_pp": round(orig_inelig_empty_pos_gain, 4),
                    "newly_eligible_pos_tasks": newly_elig_empty_pos,
                    "newly_eligible_pos_gain_pp": round(newly_elig_empty_pos_gain, 4),
                    "newly_eligible_neg40_tasks": newly_elig_empty_neg,
                    "miss_parse_failed": miss_breakdown_inelig["parse_or_resolve_failed"],
                    "miss_insufficient_evidence": miss_breakdown_inelig["insufficient_existing_evidence"],
                    "miss_truly_unmatched": miss_breakdown_inelig["truly_unmatched"],
                    "stop_branch_triggered": stop_empty,
                })
                ceil_rows.append({
                    "model": m,
                    "baseline_group": grp,
                    "p0_slice": "p0_non_empty",
                    "orig_ineligible_pos_tasks": orig_inelig_nonempty_pos,
                    "orig_ineligible_pos_gain_pp": round(orig_inelig_nonempty_pos_gain, 4),
                    "newly_eligible_pos_tasks": newly_elig_nonempty_pos,
                    "newly_eligible_pos_gain_pp": round(newly_elig_nonempty_pos_gain, 4),
                    "newly_eligible_neg40_tasks": newly_elig_nonempty_neg,
                    "miss_parse_failed": miss_breakdown_inelig["parse_or_resolve_failed"],
                    "miss_insufficient_evidence": miss_breakdown_inelig["insufficient_existing_evidence"],
                    "miss_truly_unmatched": miss_breakdown_inelig["truly_unmatched"],
                    "stop_branch_triggered": (newly_elig_nonempty_pos_gain <= 1e-9),
                })

        def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
            if not rows:
                path.write_text("", encoding="utf-8")
                return
            with path.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
                w.writeheader()
                w.writerows(rows)

        _write_csv(host_output_dir / "gate-eligibility-diff.csv", diff_rows)
        _write_csv(host_output_dir / "qualification-ceiling.csv", ceil_rows)

        md = [
            "# T7c.2a 公开证据补充与资格上限核查报告（宿主只读）",
            "",
            f"- 核查时间：`{now_utc()}`",
            f"- 公开侧表：`eligibility-evidence.jsonl`（共 `{total_ev_rows}` 条展示候选，其中 `{verified_ev_rows}` 条存在可核查调用+唯一定义+检查路径）",
            f"- 缺匹配统计：`{dict(sorted(miss_cat_counts.items()))}`",
            "",
            "| 模型 | 基线组 | 初稿切片 | 原无资格正例数(总损pp) | 补充后新增正例数(潜在增益pp) | 补充后新增Neg40题数 | 触发停止条件 |",
            "|---|---|---|---:|---:|---:|---|",
        ]
        for r in ceil_rows:
            md.append(
                f"| `{r['model']}` | `{r['baseline_group']}` | `{r['p0_slice']}` | "
                f"{r['orig_ineligible_pos_tasks']} ({r['orig_ineligible_pos_gain_pp']:.4f}) | "
                f"{r['newly_eligible_pos_tasks']} ({r['newly_eligible_pos_gain_pp']:.4f}) | "
                f"{r['newly_eligible_neg40_tasks']} | `{'STOP' if r['stop_branch_triggered'] else 'continue'}` |"
            )
        (host_output_dir / "t7c2a-summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    return {
        "schema": "v515-t7c2a-audit-summary-v1",
        "live_model_calls_made": 0,
        "public_summary": pub_summary,
        "diff_rows": len(diff_rows),
        "ceiling_rows": len(ceil_rows),
        "stop_branch_by_model_p0_empty": stop_branch_by_model,
        "passed": True,
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T7c.2a eligibility evidence supplement & ceiling audit")
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--t7c-oof-csv", type=Path, default=None)
    parser.add_argument("--source-index-cache", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    res = run_t7c2a_eligibility_audit(
        selected_candidates_jsonl=args.selected_candidates,
        public_features_jsonl=args.public_features,
        stage1_root=args.stage1_root,
        models=args.models,
        public_output_dir=args.public_output_dir,
        host_output_dir=args.host_output_dir,
        train_labels_path=args.train_labels,
        t7c_oof_csv=args.t7c_oof_csv,
        source_index_cache_dir=args.source_index_cache,
        workers=max(1, int(args.workers)),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
