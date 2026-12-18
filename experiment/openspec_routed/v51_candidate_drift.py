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
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, write_json
from .v51_oracle_analysis import _set_metrics, compute_five_oracles

REPO_ROOT = Path(__file__).resolve().parents[2]

SPOTLIGHT_PRS: tuple[str, ...] = (
    "scrapy__scrapy__pr7566",
    "scrapy__scrapy__pr7808",
    "scrapy__scrapy__pr7968",
)
RESIDUAL_SPOTLIGHT_PR = "scrapy__scrapy__pr7920"
DEFAULT_P6_COMMIT = "2401274"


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


def _load_p6_plan_tree_meta(p6_root: Path, model: str) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Load P6 `paired-plan.json.items` order and per-task same-tree occurrence metadata."""
    plan_f = p6_root / model / "materials/paired-plan.json"
    if not plan_f.is_file():
        return [], {}
    items = list(read_json(plan_f).get("items") or [])
    first_by_tree: dict[str, str] = {}
    occ_by_tree: dict[str, int] = defaultdict(int)
    meta: dict[str, dict[str, Any]] = {}
    for idx, it in enumerate(items, start=1):
        tid = str(it["task_id"])
        tsha = str(it.get("tree_sha256") or "")
        occ_by_tree[tsha] += 1
        if tsha not in first_by_tree:
            first_by_tree[tsha] = tid
        meta[tid] = {
            "p6_plan_index": idx,
            "tree_sha256": tsha,
            "tree_first_task_id": first_by_tree[tsha],
            "tree_occurrence_index": occ_by_tree[tsha],
            "stage1_task_dir": it.get("stage1_task_dir") or "",
            "base_sha": it.get("base_sha") or "",
            "canonical_p0": list(it.get("canonical_p0") or []),
        }
    return items, meta


def _sha256_json(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _run_batch_replay_subprocess(
    *,
    pkg_parent_dir: Path,
    groups_payload: list[dict[str, Any]],
    cache_dir: Path,
) -> dict[str, Any]:
    """Run isolated cold/warm replay for same-tree groups using `pkg_parent_dir/public_static_evidence`."""
    script = r'''
import hashlib
import json
import sys
from pathlib import Path

pkg_parent = Path(sys.argv[1])
payload_path = Path(sys.argv[2])
cache_dir = Path(sys.argv[3])
out_path = Path(sys.argv[4])

sys.path.insert(0, str(pkg_parent))
from public_static_evidence import build_or_load_source_index, extract_task_evidence

def sha_obj(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()

def helper_sig(idx):
    tbl = getattr(idx, "tests_by_called_leaf_lower", {}) or {}
    norm = sorted((str(k), sorted(str(x) for x in v)) for k, v in tbl.items())
    n_pairs = sum(len(v) for _, v in norm)
    return {
        "helper_keys": len(norm),
        "helper_pairs": n_pairs,
        "helper_sha256": sha_obj(norm),
    }

groups = json.loads(payload_path.read_text(encoding="utf-8"))
results = {}
for grp in groups:
    first = grp["first_task"]
    ws_first = Path(first["stage1_task_dir"]) / "workspace"
    # Warm cache using the group's first task in P6 paired-plan order
    idx_first = build_or_load_source_index(ws_first, cache_dir=cache_dir, use_disk_cache=True)
    first_sig = helper_sig(idx_first)

    for sub in grp["subsequent_tasks"]:
        key = f"{sub['model']}::{sub['task_id']}"
        tdir = Path(sub["stage1_task_dir"])
        ws = tdir / "workspace"
        task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        p0 = list(sub.get("canonical_p0") or [])

        idx_cached = build_or_load_source_index(ws, cache_dir=cache_dir, use_disk_cache=True)
        b_cached = extract_task_evidence(task_id=sub["task_id"], task_markdown=task_md, index=idx_cached, canonical_p0=p0)
        ids_cached = [g.test_id for g in b_cached.groups]

        idx_nocache = build_or_load_source_index(ws, cache_dir=None, use_disk_cache=False)
        b_nocache = extract_task_evidence(task_id=sub["task_id"], task_markdown=task_md, index=idx_nocache, canonical_p0=p0)
        ids_nocache = [g.test_id for g in b_nocache.groups]

        results[key] = {
            "first_helper": first_sig,
            "cached": {
                "cache_hit": bool(getattr(idx_cached, "cache_hit", True)),
                **helper_sig(idx_cached),
                "d_ids": ids_cached,
                "d_len": len(ids_cached),
                "d_set_sha256": sha_obj(sorted(set(ids_cached))),
                "d_order_sha256": sha_obj(ids_cached),
            },
            "nocache": {
                "cache_hit": bool(getattr(idx_nocache, "cache_hit", False)),
                **helper_sig(idx_nocache),
                "d_ids": ids_nocache,
                "d_len": len(ids_nocache),
                "d_set_sha256": sha_obj(sorted(set(ids_nocache))),
                "d_order_sha256": sha_obj(ids_nocache),
            },
        }

out_path.write_text(json.dumps(results, ensure_ascii=False), encoding="utf-8")
'''
    with tempfile.TemporaryDirectory(prefix="v515-replay-io-") as io_tmp:
        io_dir = Path(io_tmp)
        payload_f = io_dir / "payload.json"
        out_f = io_dir / "out.json"
        payload_f.write_text(json.dumps(groups_payload, ensure_ascii=False), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-c", script, str(pkg_parent_dir), str(payload_f), str(cache_dir), str(out_f)],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Replay subprocess failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        return json.loads(out_f.read_text(encoding="utf-8"))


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
        _, plan_meta = _load_p6_plan_tree_meta(p6_root, model)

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
                pm = plan_meta.get(tid) or {}
                drift_rows.append({
                    "model": model,
                    "task_id": tid,
                    "repo": _task_repo(tid),
                    "dataset": dset,
                    "p6_plan_index": pm.get("p6_plan_index", ""),
                    "tree_sha256": pm.get("tree_sha256", ""),
                    "tree_first_task_id": pm.get("tree_first_task_id", ""),
                    "tree_occurrence_index": pm.get("tree_occurrence_index", ""),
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


def _eval_subset_joint_gain(
    *,
    pos_tasks: list[dict[str, Any]],
    displayed_by_tid: dict[str, list[str]],
    exclude_tids: set[str] | None = None,
) -> dict[str, Any]:
    """Compute Macro F1 Joint gain (pp) on `pos_tasks` (optionally excluding `exclude_tids`)."""
    excl = exclude_tids or set()
    kept = [t for t in pos_tasks if t["task_id"] not in excl]
    if not kept:
        return {"task_count": 0, "joint_gain_pp": 0.0, "fn_covered": 0}
    base_sum = 0.0
    joint_sum = 0.0
    fn_cov = 0
    for t in kept:
        tid = t["task_id"]
        p0 = t["p0_set"]
        g = t["gold_set"]
        _, _, _, bf1 = _set_metrics(p0, g)
        base_sum += bf1
        ord_b = list(displayed_by_tid.get(tid) or []) if t["sealed"] else []
        fn_cov += len((g - p0) & set(ord_b))
        jf1 = _set_metrics(compute_five_oracles(p0, g, ord_b)["Joint"], g)[3]
        joint_sum += jf1
    n = len(kept)
    return {
        "task_count": n,
        "joint_gain_pp": round(((joint_sum - base_sum) / n) * 100.0, 4),
        "fn_covered": fn_cov,
    }


def run_residual_replay_audit(
    *,
    p6_root: Path,
    fixed_features: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
    p6_commit: str = DEFAULT_P6_COMMIT,
    ranked_oof_jsonl: Path | None = None,
    p6_source_index_override: str | None = None,
) -> dict[str, Any]:
    """T5a: Replay P6 (`2401274`) vs fixed cache behavior on all same-tree subsequent tasks.

    Outputs `residual-replay.csv`, `residual-impact.md`, and `residual-replay-summary.json`.
    NEVER writes to `p6_root`.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    # Load P6 historical source_index.py text from git (or override in tests)
    if p6_source_index_override is not None:
        p6_src_text = p6_source_index_override
    else:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "show", f"{p6_commit}:sdd-bench/scrapy-sdd/batch/public_static_evidence/source_index.py"],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to read {p6_commit} source_index.py via git show: {proc.stderr}")
        p6_src_text = proc.stdout

    # Collect same-tree groups per model in P6 paired-plan.json order
    p6_maps: dict[str, dict[str, list[str]]] = {}
    fix_maps: dict[str, dict[str, list[str]]] = {}
    seals_by_model: dict[str, dict[str, dict[str, Any]]] = {}
    groups_payload: list[dict[str, Any]] = []
    sub_meta_by_key: dict[str, dict[str, Any]] = {}
    residual_tids_by_model: dict[str, set[str]] = defaultdict(set)

    for model in models:
        p6_maps[model] = _load_p6_d_lists(p6_root, model)
        fix_maps[model] = _load_features_d_lists(fixed_features, model)
        seals_f = stage1_root / model / "native-train-seals.jsonl"
        seals_by_model[model] = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        items, plan_meta = _load_p6_plan_tree_meta(p6_root, model)
        by_tree: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for it in items:
            tsha = str(it.get("tree_sha256") or "")
            if tsha:
                by_tree[tsha].append(it)

        for tsha, t_items in by_tree.items():
            if len(t_items) < 2:
                continue
            first_it = t_items[0]
            subs = t_items[1:]
            grp_subs_payload = []
            for sub_it in subs:
                tid = str(sub_it["task_id"])
                pm = plan_meta[tid]
                key = f"{model}::{tid}"
                l_p6 = p6_maps[model].get(tid, [])
                l_fix = fix_maps[model].get(tid, [])
                has_res = (l_p6 != l_fix)
                if has_res:
                    residual_tids_by_model[model].add(tid)
                sub_entry = {
                    "model": model,
                    "task_id": tid,
                    "dataset": sub_it.get("dataset", ""),
                    "stage1_task_dir": str(sub_it["stage1_task_dir"]),
                    "canonical_p0": list(sub_it.get("canonical_p0") or []),
                }
                grp_subs_payload.append(sub_entry)
                sub_meta_by_key[key] = {
                    **sub_entry,
                    "repo": _task_repo(tid),
                    "tree_sha256": tsha,
                    "tree_first_task_id": str(first_it["task_id"]),
                    "tree_occurrence_index": int(pm["tree_occurrence_index"]),
                    "p6_plan_index": int(pm["p6_plan_index"]),
                    "has_p6_vs_fixed_residual": has_res,
                }
            groups_payload.append({
                "model": model,
                "tree_sha256": tsha,
                "first_task": {
                    "model": model,
                    "task_id": str(first_it["task_id"]),
                    "stage1_task_dir": str(first_it["stage1_task_dir"]),
                },
                "subsequent_tasks": grp_subs_payload,
            })

    # Execute isolated P6 (2401274) and Fixed replays in temporary directories
    src_pkg = BENCH / "batch" / "public_static_evidence"
    with tempfile.TemporaryDirectory(prefix="v515-t5a-replay-") as tmp_root_str:
        tmp_root = Path(tmp_root_str)
        p6_pkg_parent = tmp_root / "p6_code"
        p6_pkg_parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(src_pkg, p6_pkg_parent / "public_static_evidence")
        (p6_pkg_parent / "public_static_evidence" / "source_index.py").write_text(p6_src_text, encoding="utf-8")

        p6_cache_dir = tmp_root / "p6_cache"
        fixed_cache_dir = tmp_root / "fixed_cache"
        p6_cache_dir.mkdir(parents=True, exist_ok=True)
        fixed_cache_dir.mkdir(parents=True, exist_ok=True)

        p6_replay = _run_batch_replay_subprocess(
            pkg_parent_dir=p6_pkg_parent,
            groups_payload=groups_payload,
            cache_dir=p6_cache_dir,
        )
        fixed_replay = _run_batch_replay_subprocess(
            pkg_parent_dir=BENCH / "batch",
            groups_payload=groups_payload,
            cache_dir=fixed_cache_dir,
        )

    replay_rows: list[dict[str, Any]] = []
    counts_by_model: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    spotlight_7920: dict[str, Any] = {}
    any_fixed_inconsistent = False

    for key in sorted(sub_meta_by_key.keys(), key=lambda k: (sub_meta_by_key[k]["model"], sub_meta_by_key[k]["p6_plan_index"])):
        meta = sub_meta_by_key[key]
        m = meta["model"]
        tid = meta["task_id"]
        l_p6_rec = p6_maps[m].get(tid, [])
        l_fix_rec = fix_maps[m].get(tid, [])

        p6_r = p6_replay[key]
        fx_r = fixed_replay[key]

        p6_c = p6_r["cached"]
        p6_nc = p6_r["nocache"]
        fx_c = fx_r["cached"]
        fx_nc = fx_r["nocache"]

        fixed_self_consistent = (
            fx_c["d_ids"] == fx_nc["d_ids"]
            and fx_c["helper_sha256"] == fx_nc["helper_sha256"]
            and fx_c["d_ids"] == l_fix_rec
        )
        p6_cached_eq_recorded = (p6_c["d_ids"] == l_p6_rec)
        p6_nocache_eq_fixed = (p6_nc["d_ids"] == fx_c["d_ids"])
        p6_cached_vs_nocache_diff = (p6_c["d_ids"] != p6_nc["d_ids"])
        p6_helper_dropped = (p6_c["helper_pairs"] != p6_nc["helper_pairs"])

        if not fixed_self_consistent:
            status = "fixed_inconsistent"
            any_fixed_inconsistent = True
        elif not meta["has_p6_vs_fixed_residual"]:
            status = "control_no_residual_reproducible" if p6_cached_eq_recorded else "historical_state_unknown"
        elif p6_cached_eq_recorded and p6_nocache_eq_fixed:
            status = "reproducible_p6_warm_cache_bug"
        else:
            status = "historical_state_unknown"

        counts_by_model[m]["total_subsequent"] += 1
        counts_by_model[m][status] += 1
        if meta["has_p6_vs_fixed_residual"]:
            counts_by_model[m]["residual_total"] += 1
        else:
            counts_by_model[m]["control_total"] += 1

        # Rank / top-k inspection
        top4_eq = (l_p6_rec[:4] == l_fix_rec[:4])
        top8_eq = (l_p6_rec[:8] == l_fix_rec[:8])
        top12_eq = (l_p6_rec[:12] == l_fix_rec[:12])

        # Spotlight Scrapy #7920
        if tid == RESIDUAL_SPOTLIGHT_PR:
            seal = seals_by_model[m].get(tid) or {}
            p0_set = set(seal.get("canonical_p0") or [])
            lv = all_labels.get(tid)
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
            fn_set = g_set - p0_set
            p6_rank_map = {mid: i for i, mid in enumerate(l_p6_rec, start=1)}
            fx_rank_map = {mid: i for i, mid in enumerate(l_fix_rec, start=1)}
            lost_fns = sorted((fn_set & set(l_p6_rec)) - set(l_fix_rec))
            gained_fns = sorted((fn_set & set(l_fix_rec)) - set(l_p6_rec))
            spotlight_7920[m] = {
                "status": status,
                "d_len_p6": len(l_p6_rec),
                "d_len_fixed": len(l_fix_rec),
                "top4_eq": top4_eq,
                "top6_eq": l_p6_rec[:6] == l_fix_rec[:6],
                "top8_eq": top8_eq,
                "top12_eq": top12_eq,
                "p6_top12_diff_count": sum(1 for a, b in zip(l_p6_rec[:12], l_fix_rec[:12]) if a != b),
                "lost_fns_with_p6_rank": [{"test_id": x, "p6_rank": p6_rank_map[x]} for x in lost_fns],
                "gained_fns_with_fixed_rank": [{"test_id": x, "fixed_rank": fx_rank_map[x]} for x in gained_fns],
                "p6_helper_pairs_cached": p6_c["helper_pairs"],
                "p6_helper_pairs_nocache": p6_nc["helper_pairs"],
                "fixed_helper_pairs_cached": fx_c["helper_pairs"],
                "fixed_helper_pairs_nocache": fx_nc["helper_pairs"],
            }

        replay_rows.append({
            "model": m,
            "task_id": tid,
            "repo": meta["repo"],
            "dataset": meta["dataset"],
            "p6_plan_index": meta["p6_plan_index"],
            "tree_sha256": meta["tree_sha256"],
            "tree_first_task_id": meta["tree_first_task_id"],
            "tree_occurrence_index": meta["tree_occurrence_index"],
            "has_p6_vs_fixed_residual": meta["has_p6_vs_fixed_residual"],
            "status": status,
            "fixed_self_consistent": fixed_self_consistent,
            "p6_cached_eq_recorded": p6_cached_eq_recorded,
            "p6_nocache_eq_fixed": p6_nocache_eq_fixed,
            "p6_cached_vs_nocache_diff": p6_cached_vs_nocache_diff,
            "p6_helper_dropped": p6_helper_dropped,
            "p6_helper_pairs_cached": p6_c["helper_pairs"],
            "p6_helper_pairs_nocache": p6_nc["helper_pairs"],
            "fixed_helper_pairs_cached": fx_c["helper_pairs"],
            "fixed_helper_pairs_nocache": fx_nc["helper_pairs"],
            "d_len_p6_recorded": len(l_p6_rec),
            "d_len_p6_replay_cached": p6_c["d_len"],
            "d_len_p6_replay_nocache": p6_nc["d_len"],
            "d_len_fixed_cached": fx_c["d_len"],
            "d_len_fixed_nocache": fx_nc["d_len"],
            "top4_p6_eq_fixed": top4_eq,
            "top8_p6_eq_fixed": top8_eq,
            "top12_p6_eq_fixed": top12_eq,
        })

    csv_path = output_dir / "residual-replay.csv"
    if replay_rows:
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(replay_rows[0].keys()))
            w.writeheader()
            w.writerows(replay_rows)
    else:
        csv_path.write_text("model,task_id,status\n", encoding="utf-8")

    # Sensitivity: B0 vs R0 with vs without residual tasks (official denominator 156 untouched)
    sensitivity: dict[str, Any] = {}
    oof_mixed_by_mrk: dict[tuple[str, str, int], dict[str, list[str]]] = defaultdict(dict)
    if ranked_oof_jsonl is not None and ranked_oof_jsonl.is_file():
        for ln in ranked_oof_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            rk = str(r["ranker"])
            if rk not in ("R0", "B0"):
                continue
            for k_str, ids in (r.get("mixed_top_k") or {}).items():
                oof_mixed_by_mrk[(str(r["model"]), rk, int(k_str))][str(r["task_id"])] = list(ids)

    for model in models:
        m_s1 = stage1_root / model
        pos_tasks: list[dict[str, Any]] = []
        pf = m_s1 / "train157__A_stage1/plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                tid = tgt["task_id"]
                lv = all_labels.get(tid)
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                if not g_set:
                    continue
                seal = seals_by_model[model].get(tid) or {}
                is_sealed = bool(seal.get("sealed"))
                p0_set = set(seal.get("canonical_p0") or []) if is_sealed else set()
                pos_tasks.append({"task_id": tid, "sealed": is_sealed, "p0_set": p0_set, "gold_set": g_set})

        res_pos_tids = {t["task_id"] for t in pos_tasks if t["task_id"] in residual_tids_by_model[model]}
        rows_sens: list[dict[str, Any]] = []
        for k in (4, 6, 8, 12):
            r0_disp = oof_mixed_by_mrk.get((model, "R0", k)) or {
                tid: ids[:k] for tid, ids in fix_maps[model].items()
            }
            r0_full = _eval_subset_joint_gain(pos_tasks=pos_tasks, displayed_by_tid=r0_disp)
            r0_excl = _eval_subset_joint_gain(pos_tasks=pos_tasks, displayed_by_tid=r0_disp, exclude_tids=res_pos_tids)
            entry: dict[str, Any] = {
                "k": k,
                "official_n": r0_full["task_count"],
                "excl_n": r0_excl["task_count"],
                "r0_full_pp": r0_full["joint_gain_pp"],
                "r0_excl_pp": r0_excl["joint_gain_pp"],
            }
            if (model, "B0", k) in oof_mixed_by_mrk:
                b0_disp = oof_mixed_by_mrk[(model, "B0", k)]
                b0_full = _eval_subset_joint_gain(pos_tasks=pos_tasks, displayed_by_tid=b0_disp)
                b0_excl = _eval_subset_joint_gain(pos_tasks=pos_tasks, displayed_by_tid=b0_disp, exclude_tids=res_pos_tids)
                entry["b0_full_pp"] = b0_full["joint_gain_pp"]
                entry["b0_excl_pp"] = b0_excl["joint_gain_pp"]
                entry["b0_gt_r0_full"] = b0_full["joint_gain_pp"] > r0_full["joint_gain_pp"]
                entry["b0_gt_r0_excl"] = b0_excl["joint_gain_pp"] > r0_excl["joint_gain_pp"]
                entry["direction_unchanged"] = (entry["b0_gt_r0_full"] == entry["b0_gt_r0_excl"])
            rows_sens.append(entry)
        sensitivity[model] = {
            "residual_pos_count": len(res_pos_tids),
            "residual_pos_tids": sorted(res_pos_tids),
            "by_k": rows_sens,
        }

    summary = {
        "schema": "v515-t5a-residual-replay-v1",
        "audited_at": now_utc(),
        "p6_commit": p6_commit,
        "any_fixed_inconsistent": any_fixed_inconsistent,
        "can_continue_new_batch": not any_fixed_inconsistent,
        "counts_by_model": {m: dict(c) for m, c in counts_by_model.items()},
        "spotlight_scrapy_7920": spotlight_7920,
        "residual_excluded_sensitivity": sensitivity,
        "replay_csv": str(csv_path),
    }
    write_json(output_dir / "residual-replay-summary.json", summary)

    # Render residual-impact.md
    md: list[str] = [
        "# T5a 同树缓存残差复现与影响评估报告",
        "",
        f"- 核验时间：`{summary['audited_at']}`",
        f"- 对照历史代码版本：`{p6_commit}`（只读临时副本，未向 P6 原目录写入）",
        f"- 修复版同输入一致性判定：`{'PASS（无自相矛盾）' if not any_fixed_inconsistent else 'FAIL（停用受影响产物并定位）'}`",
        "",
        "## 1. 同树后续任务复现分类汇总",
        "",
        "| 模型 | 同树后续总数 | 残差题数 | 对照题数 | 可复现（P6 旧缓存丢 helper） | 对照无残差可复现 | 历史状态未知 | 修复版自不一致 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for m in models:
        cm = counts_by_model.get(m, {})
        md.append(
            f"| `{m}` | {cm.get('total_subsequent', 0)} | {cm.get('residual_total', 0)} | "
            f"{cm.get('control_total', 0)} | {cm.get('reproducible_p6_warm_cache_bug', 0)} | "
            f"{cm.get('control_no_residual_reproducible', 0)} | {cm.get('historical_state_unknown', 0)} | "
            f"{cm.get('fixed_inconsistent', 0)} |"
        )

    md.extend(["", "## 2. `scrapy__scrapy__pr7920` 单列核查", ""])
    for m in models:
        sp = spotlight_7920.get(m)
        if not sp:
            md.append(f"- `{m}`：未出现在同树后续任务列表中。")
            continue
        md.append(
            f"- `{m}`：状态 `{sp['status']}`；D 长度 P6=`{sp['d_len_p6']}` vs 修复版=`{sp['d_len_fixed']}`；"
            f"Top-4/6/8/12 一致=`{sp['top4_eq']}/{sp['top6_eq']}/{sp['top8_eq']}/{sp['top12_eq']}`（前 12 位位置差异数=`{sp['p6_top12_diff_count']}`）；"
            f"helper 索引条数 P6(有缓存/无缓存)=`{sp['p6_helper_pairs_cached']}/{sp['p6_helper_pairs_nocache']}`，"
            f"修复版=`{sp['fixed_helper_pairs_cached']}/{sp['fixed_helper_pairs_nocache']}`；"
            f"相对 P6 减少的漏报及原名次：`{sp['lost_fns_with_p6_rank']}`。"
        )

    md.extend(["", "## 3. 去掉残差题后的 B0 / R0 敏感性核算（正式分母仍为 156）", ""])
    for m in models:
        ms = sensitivity.get(m) or {}
        md.append(f"### `{m}`（正例残差题数：`{ms.get('residual_pos_count', 0)}`）")
        md.append("")
        md.append("| k | 正式分母 (156) R0 | 剔除残差 R0 | 正式分母 (156) B0 | 剔除残差 B0 | B0 > R0 方向不变 |")
        md.append("|---:|---:|---:|---:|---:|---|")
        for row in ms.get("by_k") or []:
            b0_f = f"+{row['b0_full_pp']:.4f}" if "b0_full_pp" in row else "N/A"
            b0_e = f"+{row['b0_excl_pp']:.4f}" if "b0_excl_pp" in row else "N/A"
            unch = str(row["direction_unchanged"]) if "direction_unchanged" in row else "N/A"
            md.append(
                f"| {row['k']} | +{row['r0_full_pp']:.4f} | +{row['r0_excl_pp']:.4f} | {b0_f} | {b0_e} | `{unch}` |"
            )
        md.append("")

    (output_dir / "residual-impact.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T3/T5a candidate pool drift & residual replay auditor")
    parser.add_argument("--p6-root", type=Path, required=True)
    parser.add_argument("--old-gate1-features", type=Path, default=None)
    parser.add_argument("--fixed-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--replay-residuals", action="store_true", help="Run T5a isolated P6 vs fixed same-tree replay")
    parser.add_argument("--p6-commit", type=str, default=DEFAULT_P6_COMMIT)
    parser.add_argument("--ranked-oof", type=Path, default=None, help="Optional T5b ranked-oof.jsonl for B0/R0 sensitivity")
    args = parser.parse_args()

    out: dict[str, Any] = {}
    if args.old_gate1_features is not None:
        out["drift_audit"] = run_candidate_drift_audit(
            p6_root=args.p6_root,
            old_gate1_features=args.old_gate1_features,
            fixed_features=args.fixed_features,
            stage1_root=args.stage1_root,
            models=args.models,
            train_labels_path=args.train_labels,
            output_dir=args.output_dir,
        )
    if args.replay_residuals:
        out["residual_replay"] = run_residual_replay_audit(
            p6_root=args.p6_root,
            fixed_features=args.fixed_features,
            stage1_root=args.stage1_root,
            models=args.models,
            train_labels_path=args.train_labels,
            output_dir=args.output_dir,
            p6_commit=args.p6_commit,
            ranked_oof_jsonl=args.ranked_oof,
        )
    if not out:
        raise SystemExit("Provide --old-gate1-features and/or --replay-residuals")
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
