"""Host-only per-method Native Stage-1 review, true output visibility audit, and tri-model disagreement builder.

Follows `README.md` Section 3.2 and `reverse-review-plan.md` Section 1 & 4:
- Never conflates a file path appearing in a shell command with the Agent actually seeing
  a method definition in returned command output (`aggregated_output`).
- Cross-tabulates `TP / FP / FN / NEG_FP` against Stage-0 sealed `facts.jsonl` and
  `visible-evidence.jsonl` (by exact `(task_id, physical_test_id)`).
- Reusable across `deepseek-flash`, `glm-5-3-flash`, and `glm-5-4`, plus cross-model
  disagreement extraction once multiple models are sealed.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
from pathlib import Path
import re
from typing import Any

from .multirepo_runner import now_utc, read_json, write_json

DEFAULT_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1")
DEFAULT_STAGE0_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-stage0-offline-20261216-v1")
DEFAULT_POS_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_NEG_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-negative-data-20261216-v1")
DEFAULT_ANALYSIS_DIR = Path(__file__).resolve().parents[2] / "experiment-artifacts/analysis/v51-static-evidence-20261216-v1"

TRUNCATION_MARKERS = ("truncated", "omitted", "bytes remaining", "... [")


def _load_command_events(agent_jsonl_path: Path) -> list[dict[str, Any]]:
    if not agent_jsonl_path.is_file():
        return []
    events: list[dict[str, Any]] = []
    for ln in agent_jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not ln.strip():
            continue
        try:
            ev = json.loads(ln)
        except ValueError:
            continue
        if ev.get("type") != "item.completed":
            continue
        item = ev.get("item") or {}
        if item.get("type") == "command_execution":
            events.append({
                "command": str(item.get("command") or ""),
                "output": str(item.get("aggregated_output") or ""),
                "exit_code": item.get("exit_code"),
            })
    return events


def evaluate_method_visibility(
    cmd_events: list[dict[str, Any]] | None,
    test_id: str,
) -> dict[str, Any]:
    """Classify whether a test method definition was actually visible in returned command output."""
    if cmd_events is None:
        return {"status": "LOG_MISSING", "cmd_mentions": 0, "def_hits": 0}
    if "::" not in test_id:
        return {"status": "INVALID_ID", "cmd_mentions": 0, "def_hits": 0}

    rel_path, qual_name = test_id.split("::", 1)
    file_base = Path(rel_path).name
    leaf = qual_name.rsplit(".", 1)[-1]
    def_pat = re.compile(rf"\b(?:async\s+)?def\s+{re.escape(leaf)}\s*\(")
    name_pat = re.compile(rf"\b{re.escape(leaf)}\b")

    file_cmd_mentions = 0
    file_returned = False
    method_def_visible = False
    method_name_visible = False
    had_trunc_or_err = False

    for ev in cmd_events:
        cmd = ev["command"]
        out = ev["output"]
        rc = ev["exit_code"]
        cmd_targets_file = (rel_path in cmd) or (file_base in cmd)
        out_mentions_file = (rel_path in out) or (file_base in out)

        if cmd_targets_file:
            file_cmd_mentions += 1
            if rc not in (0, None):
                had_trunc_or_err = True
            if out.strip() and rc == 0:
                file_returned = True
            if any(m in out.lower() for m in TRUNCATION_MARKERS):
                had_trunc_or_err = True

        if out_mentions_file and out.strip():
            file_returned = True

        if cmd_targets_file or out_mentions_file:
            if def_pat.search(out):
                method_def_visible = True
            elif name_pat.search(out):
                method_name_visible = True
        else:
            # Global grep (`rg "def test_foo"`) without naming file in command
            if def_pat.search(out) and (rel_path in out or file_base in out):
                method_def_visible = True
                file_returned = True

    if method_def_visible:
        status = "METHOD_DEF_VISIBLE"
    elif method_name_visible:
        status = "METHOD_NAME_VISIBLE"
    elif file_returned:
        status = "TRUNCATED_OR_FAILED_UNKNOWN" if had_trunc_or_err else "FILE_RETURNED_METHOD_NOT_SHOWN"
    elif file_cmd_mentions > 0:
        status = "TRUNCATED_OR_FAILED_UNKNOWN" if had_trunc_or_err else "FILE_MENTIONED_ONLY"
    else:
        status = "NOT_SEEN"

    return {
        "status": status,
        "cmd_mentions": file_cmd_mentions,
        "def_hits": int(method_def_visible),
    }


def _load_stage0_maps(stage0_root: Path) -> tuple[dict[tuple[str, str], set[str]], dict[str, list[str]]]:
    facts_by_key: dict[tuple[str, str], set[str]] = defaultdict(set)
    facts_f = stage0_root / "facts.jsonl"
    if facts_f.is_file():
        for ln in facts_f.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            d = json.loads(ln)
            facts_by_key[(d["task_id"], d["test_id"])].add(d["category"])

    disp_by_tid: dict[str, list[str]] = {}
    vis_f = stage0_root / "visible-evidence.jsonl"
    if vis_f.is_file():
        for ln in vis_f.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            d = json.loads(ln)
            disp_by_tid[d["task_id"]] = list(d.get("displayed_candidate_ids") or [])
    return facts_by_key, disp_by_tid


def build_native_model_review(
    *,
    model_profile: str,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    stage0_root: Path = DEFAULT_STAGE0_ROOT,
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    neg_data_root: Path = DEFAULT_NEG_DATA_ROOT,
    output_dir: Path = DEFAULT_ANALYSIS_DIR,
) -> dict[str, Any]:
    """Build per-method `TP/FP/FN/NEG_FP` review table with true output visibility & Stage-0 cross-tab."""
    m_root = stage1_root / model_profile
    seals_f = m_root / "native-train-seals.jsonl"
    if not seals_f.is_file():
        raise FileNotFoundError(f"Missing sealed P0 file: {seals_f}")

    seals = [json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw_lbl = read_json(pos_data_root / "host-only/HOST-ten-repo-labels.json")
    pos_labels = raw_lbl.get("labels", raw_lbl)
    pos_manifest = read_json(pos_data_root / "split-manifest.json")
    neg_manifest = read_json(neg_data_root / "split-manifest.json") if (neg_data_root / "split-manifest.json").is_file() else {"records": []}
    meta_by_tid = {r["task_id"]: r for r in (*pos_manifest["records"], *neg_manifest["records"])}

    facts_by_key, disp_by_tid = _load_stage0_maps(stage0_root)

    # Map task_id -> agent.jsonl path from plan.json
    agent_log_by_key: dict[tuple[str, str], Path] = {}
    for split_kind, sub in (("train_pos157", "train157__A_stage1"), ("train_neg40", "train_neg40__A_stage1")):
        pf = m_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                agent_log_by_key[(split_kind, tgt["task_id"])] = Path(tgt["task_dir"]) / "output/agent.jsonl"

    rows: list[list[Any]] = []
    fn_vis_counts: Counter[str] = Counter()
    fp_vis_counts: Counter[str] = Counter()
    tp_vis_counts: Counter[str] = Counter()
    stage0_cross: dict[str, Counter[str]] = defaultdict(Counter)
    same_file_fp_fn_prs: list[dict[str, Any]] = []
    fn_split_groups: Counter[str] = Counter()
    neg_fp_records: list[dict[str, Any]] = []

    for rec in seals:
        tid = rec["task_id"]
        dset = rec["dataset"]
        preds = set(rec["canonical_p0"])
        pred_files = {p.split("::", 1)[0] for p in preds if "::" in p}
        lv = pos_labels.get(tid, []) if dset == "train_pos157" else []
        golds = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
        gold_files = {g.split("::", 1)[0] for g in golds if "::" in g}
        m_info = meta_by_tid.get(tid) or {}
        repo = m_info.get("repo", "")
        route = m_info.get("stage1_route", "")

        log_p = agent_log_by_key.get((dset, tid))
        cmd_events = _load_command_events(log_p) if (log_p and log_p.is_file()) else None

        tps = sorted(preds & golds)
        fps = sorted(preds - golds)
        fns = sorted(golds - preds)

        if dset == "train_pos157":
            # Same-file FP + FN co-occurrence tracking (`reverse-review-plan.md` Section 1)
            fp_files = {x.split("::", 1)[0] for x in fps if "::" in x}
            fn_files = {x.split("::", 1)[0] for x in fns if "::" in x}
            overlap_files = sorted(fp_files & fn_files)
            if overlap_files:
                same_file_fp_fn_prs.append({
                    "task_id": tid,
                    "repo": repo,
                    "overlap_files": overlap_files,
                    "fp_in_overlap": sum(1 for x in fps if x.split("::", 1)[0] in overlap_files),
                    "fn_in_overlap": sum(1 for x in fns if x.split("::", 1)[0] in overlap_files),
                    "tp_in_overlap": sum(1 for x in tps if x.split("::", 1)[0] in overlap_files),
                })

        disp_set = set(disp_by_tid.get(tid) or [])
        union_methods = [(m, "TP") for m in tps] + [
            (m, "NEG_FP" if dset == "train_neg40" else "FP") for m in fps
        ] + [(m, "FN") for m in fns]

        for mid, outcome in union_methods:
            rel_f = mid.split("::", 1)[0] if "::" in mid else ""
            vis = evaluate_method_visibility(cmd_events, mid)
            cats = sorted(facts_by_key.get((tid, mid)) or ())
            in_disp = mid in disp_set
            has_facts = bool(cats)
            if in_disp:
                s0_bucket = "in_first_screen_D"
            elif has_facts:
                s0_bucket = "has_facts_not_in_D"
            else:
                s0_bucket = "no_static_facts"

            stage0_cross[outcome][s0_bucket] += 1
            if outcome == "FN":
                fn_vis_counts[vis["status"]] += 1
                if len(preds) == 0:
                    fn_grp = "empty_p0"
                elif rel_f not in pred_files:
                    fn_grp = "nonempty_other_file"
                else:
                    fn_grp = "same_file_partial_miss"
                fn_split_groups[fn_grp] += 1
            elif outcome == "FP":
                fp_vis_counts[vis["status"]] += 1
                fn_grp = "same_file_as_gold" if rel_f in gold_files else "other_file_fp"
            elif outcome == "TP":
                tp_vis_counts[vis["status"]] += 1
                fn_grp = "matched_tp"
            else:
                fn_grp = m_info.get("negative_subtype", "negative_fp")
                neg_fp_records.append({
                    "task_id": tid,
                    "repo": repo,
                    "test_id": mid,
                    "visibility": vis["status"],
                    "negative_subtype": fn_grp,
                    "title": m_info.get("title", ""),
                })

            rows.append([
                tid,
                dset,
                repo,
                route,
                outcome,
                fn_grp,
                mid,
                vis["status"],
                vis["cmd_mentions"],
                int(in_disp),
                ",".join(cats),
                s0_bucket,
                len(tps),
                len(fps),
                len(fns),
            ])

    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"native-method-review-{model_profile}.csv"
    headers = [
        "task_id", "dataset", "repo", "stage1_route", "outcome", "context_subgroup",
        "test_id", "agent_output_visibility", "cmd_file_mentions",
        "in_stage0_first_screen_D", "stage0_fact_categories", "stage0_bucket",
        "task_tp", "task_fp", "task_fn",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(headers)
        w.writerows(rows)

    summary = {
        "schema": "v51-native-method-review-summary-v1",
        "generated_at": now_utc(),
        "model_profile": model_profile,
        "csv_path": str(csv_path),
        "total_method_rows": len(rows),
        "fn_context_subgroups": dict(fn_split_groups),
        "fn_output_visibility": dict(fn_vis_counts),
        "fp_output_visibility": dict(fp_vis_counts),
        "tp_output_visibility": dict(tp_vis_counts),
        "stage0_cross_tab_by_outcome": {k: dict(v) for k, v in stage0_cross.items()},
        "same_file_fp_fn_cooccurrence": {
            "pr_count": len(same_file_fp_fn_prs),
            "total_fp_in_overlap": sum(x["fp_in_overlap"] for x in same_file_fp_fn_prs),
            "total_fn_in_overlap": sum(x["fn_in_overlap"] for x in same_file_fp_fn_prs),
            "prs": same_file_fp_fn_prs,
        },
        "train_neg40_fp_records": neg_fp_records,
    }
    sum_path = output_dir / f"native-review-summary-{model_profile}.json"
    write_json(sum_path, summary)
    return summary


def build_tri_model_disagreement(
    *,
    models: tuple[str, ...] = ("deepseek-flash", "glm-5-3-flash", "glm-5-4"),
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    output_dir: Path = DEFAULT_ANALYSIS_DIR,
) -> dict[str, Any]:
    """Compare sealed Stage-1 P0 predictions across models to surface high-signal disagreements."""
    avail_models = [m for m in models if (stage1_root / m / "native-train-seals.jsonl").is_file()]
    if len(avail_models) < 2:
        raise RuntimeError(f"Need at least 2 sealed models for disagreement table; found {avail_models}")

    raw_lbl = read_json(pos_data_root / "host-only/HOST-ten-repo-labels.json")
    pos_labels = raw_lbl.get("labels", raw_lbl)
    preds_by_model: dict[str, dict[str, set[str]]] = {}
    dset_by_tid: dict[str, str] = {}
    for m in avail_models:
        preds_by_model[m] = {}
        for ln in (stage1_root / m / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            preds_by_model[m][r["task_id"]] = set(r["canonical_p0"])
            dset_by_tid[r["task_id"]] = r["dataset"]

    disagreement_rows: list[list[Any]] = []
    disagree_tasks: set[str] = set()
    for tid in sorted(dset_by_tid):
        dset = dset_by_tid[tid]
        lv = pos_labels.get(tid, []) if dset == "train_pos157" else []
        golds = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
        all_mids = set(golds)
        for m in avail_models:
            all_mids |= preds_by_model[m].get(tid, set())
        for mid in sorted(all_mids):
            outcomes = []
            for m in avail_models:
                in_p = mid in preds_by_model[m].get(tid, set())
                in_g = mid in golds
                if in_p and in_g:
                    outcomes.append("TP")
                elif in_p and not in_g:
                    outcomes.append("NEG_FP" if dset == "train_neg40" else "FP")
                elif (not in_p) and in_g:
                    outcomes.append("FN")
                else:
                    outcomes.append("TN")
            if len(set(outcomes)) > 1:
                disagree_tasks.add(tid)
                disagreement_rows.append([tid, dset, mid, *outcomes])

    out_csv = output_dir / "tri-model-disagreement.csv"
    with out_csv.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["task_id", "dataset", "test_id", *avail_models])
        w.writerows(disagreement_rows)

    return {
        "models_compared": avail_models,
        "disagreement_method_rows": len(disagreement_rows),
        "disagreement_task_count": len(disagree_tasks),
        "csv_path": str(out_csv),
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 Native Stage-1 per-method visibility review CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_m = sub.add_parser("build-model-review", help="Build per-method visibility & Stage-0 cross-tab for one sealed model")
    p_m.add_argument("--model-profile", required=True)
    p_m.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    p_m.add_argument("--stage0-root", type=Path, default=DEFAULT_STAGE0_ROOT)
    p_m.add_argument("--output-dir", type=Path, default=DEFAULT_ANALYSIS_DIR)

    p_t = sub.add_parser("build-tri-model-diff", help="Build cross-model disagreement table across sealed Stage-1 models")
    p_t.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    p_t.add_argument("--output-dir", type=Path, default=DEFAULT_ANALYSIS_DIR)

    args = parser.parse_args()
    if args.cmd == "build-model-review":
        res = build_native_model_review(
            model_profile=args.model_profile,
            stage1_root=args.stage1_root,
            stage0_root=args.stage0_root,
            output_dir=args.output_dir,
        )
        print(json.dumps({k: v for k, v in res.items() if k not in ("same_file_fp_fn_cooccurrence", "train_neg40_fp_records")}, indent=2, ensure_ascii=False))
        print("same_file_fp_fn_pr_count:", res["same_file_fp_fn_cooccurrence"]["pr_count"],
              "fp_in_overlap:", res["same_file_fp_fn_cooccurrence"]["total_fp_in_overlap"],
              "fn_in_overlap:", res["same_file_fp_fn_cooccurrence"]["total_fn_in_overlap"])
        print("train_neg40_fp_count:", len(res["train_neg40_fp_records"]))
        return 0
    if args.cmd == "build-tri-model-diff":
        res = build_tri_model_disagreement(stage1_root=args.stage1_root, output_dir=args.output_dir)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
