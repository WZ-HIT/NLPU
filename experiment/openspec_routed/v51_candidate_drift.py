"""Three-way candidate pool drift auditor for v5.1.5 Phase 1 (T3).

Compares deep-analyzed `D`-layer candidate pools across three batches per `(model, task_id)`:
1. `P6`: original sealed P5c/P6 batch (`<p6_root>/<model>/host/trace/candidates.jsonl`)
2. `old_gate1`: pre-fix Gate 1 warm-cache export (`<old_g1_features>`)
3. `fixed`: post-T1 cache-parity fixed export (`<fixed_features>`)

Quantifies exactly how many of the `P6 vs old_gate1` candidate drifts disappear after T1
(`P6 == fixed`), isolates any unexplained residual drift, and computes host-only FN recovery
(highlighting `scrapy__scrapy__pr7566`, `scrapy__scrapy__pr7808`, and full 156 positives).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, write_json

SPOTLIGHT_PRS: tuple[str, ...] = (
    "scrapy__scrapy__pr7566",
    "scrapy__scrapy__pr7808",
    "scrapy__scrapy__pr7968",
)


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def _load_p6_d_lists(p6_root: Path, model: str) -> dict[str, list[str]]:
    f = p6_root / model / "host/trace/candidates.jsonl"
    by_tid: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for ln in f.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        dr = r.get("deep_rank")
        if dr is not None:
            by_tid[r["task_id"]].append((int(dr), r["test_id"]))
    return {tid: [mid for _, mid in sorted(v, key=lambda x: (x[0], x[1]))] for tid, v in by_tid.items()}


def _load_features_d_lists(feat_jsonl: Path, model: str) -> dict[str, list[str]]:
    by_tid: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for ln in feat_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if r.get("model_profile") != model:
            continue
        by_tid[r["task_id"]].append((int(r["raw_deep_rank"]), r["test_id"]))
    return {tid: [mid for _, mid in sorted(v, key=lambda x: (x[0], x[1]))] for tid, v in by_tid.items()}


def run_candidate_drift_audit(
    *,
    p6_root: Path,
    old_gate1_features: Path,
    fixed_features: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Compare P6, old Gate 1, and fixed candidate pools and write `candidate-drift.csv` + `drift-summary.md`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    drift_rows: list[dict[str, Any]] = []
    model_summaries: dict[str, Any] = {}

    for model in models:
        p6_map = _load_p6_d_lists(p6_root, model)
        old_map = _load_features_d_lists(old_gate1_features, model)
        fix_map = _load_features_d_lists(fixed_features, model)

        seals_f = stage1_root / model / "native-train-seals.jsonl"
        seals_by_tid = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
        }

        all_tids = sorted(set(p6_map) | set(old_map) | set(fix_map))
        p6_vs_old_set_diff = 0
        p6_vs_old_order_diff = 0
        explained_by_cache_fix_set = 0
        explained_by_cache_fix_order = 0
        unexplained_p6_vs_fix_set = 0
        unexplained_p6_vs_fix_order = 0
        unexplained_tids: list[str] = []

        fn_p6_total = 0
        fn_old_total = 0
        fn_fix_total = 0
        fn_lost_in_old_recovered_in_fix = 0
        fn_still_missing_vs_p6 = 0
        fn_newly_gained_vs_p6 = 0
        spotlight: dict[str, Any] = {}

        for tid in all_tids:
            seal = seals_by_tid.get(tid) or {}
            dset = seal.get("dataset", "")
            p0_set = set(seal.get("canonical_p0") or [])
            if dset == "train_pos157" and tid in all_labels:
                lv = all_labels[tid]
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            else:
                g_set = set()
            fn_set = g_set - p0_set

            l_p6 = p6_map.get(tid, [])
            l_old = old_map.get(tid, [])
            l_fix = fix_map.get(tid, [])
            s_p6, s_old, s_fix = set(l_p6), set(l_old), set(l_fix)

            set_diff_po = (s_p6 != s_old)
            ord_diff_po = (l_p6 != l_old)
            set_diff_pf = (s_p6 != s_fix)
            ord_diff_pf = (l_p6 != l_fix)

            if set_diff_po:
                p6_vs_old_set_diff += 1
                if not set_diff_pf:
                    explained_by_cache_fix_set += 1
            if ord_diff_po:
                p6_vs_old_order_diff += 1
                if not ord_diff_pf:
                    explained_by_cache_fix_order += 1
            if set_diff_pf:
                unexplained_p6_vs_fix_set += 1
            if ord_diff_pf:
                unexplained_p6_vs_fix_order += 1
                unexplained_tids.append(tid)

            fn_p6 = fn_set & s_p6
            fn_old = fn_set & s_old
            fn_fix = fn_set & s_fix
            if len(g_set) > 0:
                fn_p6_total += len(fn_p6)
                fn_old_total += len(fn_old)
                fn_fix_total += len(fn_fix)
                lost_in_old = fn_p6 - fn_old
                fn_lost_in_old_recovered_in_fix += len(lost_in_old & fn_fix)
                fn_still_missing_vs_p6 += len(fn_p6 - fn_fix)
                fn_newly_gained_vs_p6 += len(fn_fix - fn_p6)

            if tid in SPOTLIGHT_PRS:
                spotlight[tid] = {
                    "fn_total": len(fn_set),
                    "fn_in_p6_D": len(fn_p6),
                    "fn_in_old_g1_D": len(fn_old),
                    "fn_in_fixed_D": len(fn_fix),
                    "d_len_p6": len(l_p6),
                    "d_len_old_g1": len(l_old),
                    "d_len_fixed": len(l_fix),
                    "p6_equals_fixed": not ord_diff_pf,
                }

            if ord_diff_po or ord_diff_pf:
                reason = (
                    "cache_helper_parity_fixed"
                    if (ord_diff_po and not ord_diff_pf)
                    else ("unexplained_residual_drift" if ord_diff_pf else "none")
                )
                drift_rows.append({
                    "model": model,
                    "task_id": tid,
                    "repo": _task_repo(tid),
                    "dataset": dset,
                    "d_len_p6": len(l_p6),
                    "d_len_old_g1": len(l_old),
                    "d_len_fixed": len(l_fix),
                    "p6_vs_old_set_diff": set_diff_po,
                    "p6_vs_old_order_diff": ord_diff_po,
                    "p6_vs_fixed_set_diff": set_diff_pf,
                    "p6_vs_fixed_order_diff": ord_diff_pf,
                    "top4_p6_eq_fixed": l_p6[:4] == l_fix[:4],
                    "top8_p6_eq_fixed": l_p6[:8] == l_fix[:8],
                    "top12_p6_eq_fixed": l_p6[:12] == l_fix[:12],
                    "fn_p6": len(fn_p6),
                    "fn_old_g1": len(fn_old),
                    "fn_fixed": len(fn_fix),
                    "reason": reason,
                    "p6_minus_fixed_sample": ";".join(sorted(s_p6 - s_fix)[:4]),
                    "fixed_minus_p6_sample": ";".join(sorted(s_fix - s_p6)[:4]),
                })

        model_summaries[model] = {
            "total_tasks": len(all_tids),
            "p6_vs_old_g1_set_diff_tasks": p6_vs_old_set_diff,
            "p6_vs_old_g1_order_diff_tasks": p6_vs_old_order_diff,
            "explained_by_cache_fix_set_tasks": explained_by_cache_fix_set,
            "explained_by_cache_fix_order_tasks": explained_by_cache_fix_order,
            "unexplained_p6_vs_fixed_set_tasks": unexplained_p6_vs_fix_set,
            "unexplained_p6_vs_fixed_order_tasks": unexplained_p6_vs_fix_order,
            "unexplained_tids": unexplained_tids,
            "fn_in_d_p6": fn_p6_total,
            "fn_in_d_old_g1": fn_old_total,
            "fn_in_d_fixed": fn_fix_total,
            "fn_lost_in_old_recovered_in_fixed": fn_lost_in_old_recovered_in_fix,
            "fn_still_missing_vs_p6": fn_still_missing_vs_p6,
            "fn_newly_gained_vs_p6": fn_newly_gained_vs_p6,
            "spotlight_prs": spotlight,
        }

    csv_path = output_dir / "candidate-drift.csv"
    if drift_rows:
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(drift_rows[0].keys()))
            w.writeheader()
            w.writerows(drift_rows)
    else:
        csv_path.write_text("model,task_id,reason\n", encoding="utf-8")

    summary = {
        "schema": "v515-t3-candidate-drift-v1",
        "audited_at": now_utc(),
        "models": model_summaries,
        "drift_csv": str(csv_path),
    }
    write_json(output_dir / "drift-summary.json", summary)

    md_lines = [
        "# T3 三方候选池漂移归因报告（P6 vs 原闸门一 vs T1 修复版）",
        "",
        f"- 核验时间：`{summary['audited_at']}`",
        "",
        "| 模型 | 总题数 | P6 vs 原闸门一 成员变化题数 | T1 缓存修复后完全消除（P6==修复版） | 残余未解释题数（集合 / 顺序） | D 中 FN（P6 / 原闸门一 / 修复版） | 找回原闸门一丢失 FN |",
        "|---|---:|---:|---:|---|---|---:|",
    ]
    for m, ms in model_summaries.items():
        md_lines.append(
            f"| `{m}` | {ms['total_tasks']} | {ms['p6_vs_old_g1_set_diff_tasks']} | "
            f"{ms['explained_by_cache_fix_set_tasks']} / {ms['p6_vs_old_g1_set_diff_tasks']} | "
            f"{ms['unexplained_p6_vs_fixed_set_tasks']} / {ms['unexplained_p6_vs_fixed_order_tasks']} | "
            f"{ms['fn_in_d_p6']} / {ms['fn_in_d_old_g1']} / {ms['fn_in_d_fixed']} | "
            f"{ms['fn_lost_in_old_recovered_in_fixed']} |"
        )
    md_lines.extend(["", "## 重点大题单列（Scrapy #7566 / #7808 / #7968）", ""])
    for m, ms in model_summaries.items():
        md_lines.append(f"### `{m}`")
        for tid, sp in ms["spotlight_prs"].items():
            md_lines.append(
                f"- `{tid}`：FN in D = `{sp['fn_in_p6_D']}`（P6）/ `{sp['fn_in_old_g1_D']}`（原闸门一）/ `{sp['fn_in_fixed_D']}`（修复版），"
                f"P6==修复版：`{sp['p6_equals_fixed']}`"
            )
        if ms["unexplained_tids"]:
            md_lines.append(f"- 残余未解释题清单（{len(ms['unexplained_tids'])}）：`{', '.join(ms['unexplained_tids'][:20])}`")
        md_lines.append("")

    (output_dir / "drift-summary.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T3 three-way candidate pool drift auditor")
    parser.add_argument("--p6-root", type=Path, required=True)
    parser.add_argument("--old-gate1-features", type=Path, required=True)
    parser.add_argument("--fixed-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    res = run_candidate_drift_audit(
        p6_root=args.p6_root,
        old_gate1_features=args.old_gate1_features,
        fixed_features=args.fixed_features,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
