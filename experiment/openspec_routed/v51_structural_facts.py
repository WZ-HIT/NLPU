"""v5.1.5 T8a/T8b structural facts exporter and host-only split auditor.

Strict separation:
1. Public export (`export_structural_facts`):
   - Reads ONLY frozen `public-features.jsonl` (candidate `test_id` list) + read-only `base` workspaces.
   - Writes pure-public `structural-facts.jsonl` and `fact-refs.jsonl` (zero labels, zero scores).
   - Never alters original `public-features.jsonl` or B0/B3 ranking inputs.
2. Host-only split audit (`run_structural_facts_split_audit`):
   - T8a: Re-evaluates `a_case_rows_known >= 3` split by `a_case_table_owner` on `public-features.jsonl`.
   - T8b: Evaluates the new multi-source AST facts in `structural-facts.jsonl`.
   - Outputs `feature-audit-split.csv` and `feature-audit-split.md` (host-only).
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
from .v51_feature_audit import _pair_bucket, _task_repo

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    FACT_RULE_VERSION,
    extract_task_structural_facts,
)

# T8a: Split original `a_case_rows_known >= 3` by `a_case_table_owner` (reusing original public-features.jsonl)
T8A_SPLIT_PREDICATES: list[tuple[str, str, Any]] = [
    ("T8a_orig", "orig_case_rows_ge_3_all", lambda r: None if r["a_case_rows_known"] is None else (int(r["a_case_rows_known"]) >= 3)),
    ("T8a_split", "orig_case_rows_ge_3__parametrize_table", lambda r: None if r["a_case_rows_known"] is None else (r["a_case_table_owner"] == "parametrize_table" and int(r["a_case_rows_known"]) >= 3)),
    ("T8a_split", "orig_case_rows_ge_3__explicit_case_list", lambda r: None if r["a_case_rows_known"] is None else (r["a_case_table_owner"] == "explicit_case_list" and int(r["a_case_rows_known"]) >= 3)),
    ("T8a_split", "orig_case_rows_ge_3__repeated_assertions", lambda r: None if r["a_case_rows_known"] is None else (r["a_case_table_owner"] == "repeated_assertions" and int(r["a_case_rows_known"]) >= 3)),
    ("T8a_split", "orig_owner_input_loop_unknown_rows", lambda r: r["a_case_table_owner"] == "input_loop"),
    ("T8a_split", "orig_owner_unknown", lambda r: r["a_case_table_owner"] == "unknown"),
]

# T8b: Multi-source verifiable structural facts from `structural-facts.jsonl`
T8B_FACT_PREDICATES: list[tuple[str, str, Any]] = [
    ("T8b_F1", "sf_parametrize_any", lambda r: None if not r["ast_resolved"] else (int(r["parametrize_decorator_count"]) >= 1)),
    ("T8b_F1", "sf_parametrize_rows_ge_3", lambda r: None if (not r["ast_resolved"] or (r["parametrize_has_dynamic"] and r["parametrize_max_rows_known"] is None)) else ((r["parametrize_max_rows_known"] or 0) >= 3)),
    ("T8b_F1", "sf_parametrize_stacked", lambda r: None if not r["ast_resolved"] else bool(r["parametrize_stacked"])),
    ("T8b_F1", "sf_parametrize_dynamic", lambda r: None if not r["ast_resolved"] else bool(r["parametrize_has_dynamic"])),
    ("T8b_F1", "sf_explicit_list_any", lambda r: None if not r["ast_resolved"] else (int(r["explicit_list_count"]) >= 1)),
    ("T8b_F1", "sf_explicit_list_len_ge_3", lambda r: None if not r["ast_resolved"] else ((r["explicit_list_max_len"] or 0) >= 3)),
    ("T8b_F1", "sf_dynamic_input_loop", lambda r: None if not r["ast_resolved"] else bool(r["has_dynamic_input_loop"])),
    ("T8b_F1", "sf_independent_asserts_ge_3", lambda r: None if not r["ast_resolved"] else (int(r["assertion_count"]) >= 3)),
    ("T8b_F2", "sf_assert_membership", lambda r: None if not r["ast_resolved"] else bool(r["has_membership_assert"])),
    ("T8b_F2", "sf_assert_exact_count_verified", lambda r: None if not r["ast_resolved"] else (len(r["exact_count_checks"]) >= 1)),
    ("T8b_F2", "sf_assert_equality", lambda r: None if not r["ast_resolved"] else bool(r["has_equality_assert"])),
    ("T8b_F3", "sf_local_only_check", lambda r: None if not r["ast_resolved"] else (r["ownership_mode"] == "local_only")),
    ("T8b_F3", "sf_shared_helper_resolved", lambda r: None if not r["ast_resolved"] else (len(r["shared_helpers"]) >= 1)),
    ("T8b_F3", "sf_shared_helper_with_assert", lambda r: None if not r["ast_resolved"] else any(h["helper_has_assertion"] for h in r["shared_helpers"])),
    ("T8b_F3", "sf_shared_helper_only", lambda r: None if not r["ast_resolved"] else (r["ownership_mode"] == "shared_helper_only")),
    ("T8b_F3", "sf_callback_path_resolved", lambda r: None if not r["ast_resolved"] else (len(r["callback_paths"]) >= 1)),
]


def _extract_task_facts_worker(args_tuple: tuple[Any, ...]) -> tuple[str, str, list[dict[str, Any]], list[dict[str, Any]]]:
    model, tid, ws_path, base_sha, cand_ids = args_tuple
    f_rows, r_rows = extract_task_structural_facts(
        workspace_dir=Path(ws_path),
        model_profile=model,
        task_id=tid,
        base_sha=base_sha,
        candidate_test_ids=cand_ids,
    )
    return model, tid, f_rows, r_rows


def export_structural_facts(
    *,
    public_features_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    output_dir: Path,
    workers: int = 1,
) -> dict[str, Any]:
    """Export pure-public `structural-facts.jsonl` and `fact-refs.jsonl` from read-only `base` workspaces."""
    output_dir.mkdir(parents=True, exist_ok=True)
    cands_by_mt: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        cands_by_mt[(str(r["model_profile"]), str(r["task_id"]))].append((int(r["raw_deep_rank"]), str(r["test_id"])))

    jobs: list[tuple[Any, ...]] = []
    for m in models:
        m_s1 = stage1_root / m
        tgt_meta_by_tid: dict[str, dict[str, Any]] = {}
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    tgt_meta_by_tid[tgt["task_id"]] = tgt

        seals_f = m_s1 / "native-train-seals.jsonl"
        seals_by_tid = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        for tid in sorted(tgt_meta_by_tid.keys()):
            seal = seals_by_tid.get(tid)
            if not seal or seal.get("sealed") is not True:
                continue
            cand_pairs = sorted(cands_by_mt.get((m, tid)) or [], key=lambda x: (x[0], x[1]))
            cand_ids = [cid for _, cid in cand_pairs]
            if not cand_ids:
                continue
            tgt_meta = tgt_meta_by_tid[tid]
            ws = str(Path(tgt_meta["task_dir"]) / "workspace")
            base_sha = str(tgt_meta.get("base_sha") or "")
            jobs.append((m, tid, ws, base_sha, cand_ids))

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            results = list(pool.map(_extract_task_facts_worker, jobs))
    else:
        results = [_extract_task_facts_worker(j) for j in jobs]

    facts_path = output_dir / "structural-facts.jsonl"
    refs_path = output_dir / "fact-refs.jsonl"
    total_facts = 0
    total_refs = 0
    ast_resolved_cnt = 0
    by_model_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    with facts_path.open("w", encoding="utf-8") as ff, refs_path.open("w", encoding="utf-8") as fr:
        for m, _tid, f_rows, r_rows in results:
            for row in f_rows:
                ff.write(json.dumps(row, ensure_ascii=False) + "\n")
                total_facts += 1
                by_model_counts[m]["fact_rows"] += 1
                if row["ast_resolved"]:
                    ast_resolved_cnt += 1
                    by_model_counts[m]["ast_resolved"] += 1
            for rrow in r_rows:
                fr.write(json.dumps(rrow, ensure_ascii=False) + "\n")
                total_refs += 1
                by_model_counts[m]["ref_rows"] += 1

    summary = {
        "schema": "v515-t8-structural-facts-export-v1",
        "rule_version": FACT_RULE_VERSION,
        "exported_at": now_utc(),
        "live_model_calls_made": 0,
        "public_features_sha256": sha256_file(public_features_jsonl),
        "structural_facts_sha256": sha256_file(facts_path),
        "fact_refs_sha256": sha256_file(refs_path),
        "total_fact_rows": total_facts,
        "ast_resolved_rows": ast_resolved_cnt,
        "total_fact_refs": total_refs,
        "by_model": {m: dict(v) for m, v in by_model_counts.items()},
    }
    write_json(output_dir / "facts-export-summary.json", summary)
    return summary


def run_structural_facts_split_audit(
    *,
    public_features_jsonl: Path,
    structural_facts_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Host-only T8a + T8b within-PR discrimination split audit -> `feature-audit-split.csv` + `.md`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            feats_by_mt[(str(r["model_profile"]), str(r["task_id"]))].append(r)

    facts_by_mtt: dict[tuple[str, str, str], dict[str, Any]] = {}
    for ln in structural_facts_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            facts_by_mtt[(str(r["model_profile"]), str(r["task_id"]), str(r["test_id"]))] = r

    audit_rows: list[dict[str, Any]] = []
    bucket_counts_t8a: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    for model in models:
        m_s1 = stage1_root / model
        seals_by_tid = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        whitelist_split: dict[str, str] = {}
        for sub, split_name in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    whitelist_split[tgt["task_id"]] = split_name

        unselected_pairs: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        selected_pairs: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        all_pos_rows: list[dict[str, Any]] = []
        neg40_rows: list[dict[str, Any]] = []
        fn_rows: list[dict[str, Any]] = []
        fp_rows: list[dict[str, Any]] = []

        for tid, split_name in sorted(whitelist_split.items()):
            seal = seals_by_tid.get(tid)
            if not seal or seal.get("sealed") is not True:
                continue
            rows = feats_by_mt.get((model, tid)) or []
            for r in rows:
                if r.get("a_case_rows_known") is not None and int(r["a_case_rows_known"]) >= 3:
                    bucket_counts_t8a[model]["ge3_total"] += 1
                    bucket_counts_t8a[model][str(r.get("a_case_table_owner"))] += 1
            if split_name == "train_neg40":
                neg40_rows.extend(rows)
                continue
            lv = all_labels.get(tid)
            if lv is None:
                continue
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            if not g_set:
                continue
            p0_set = set(seal.get("canonical_p0") or [])
            all_pos_rows.extend(rows)

            fn_c = [r for r in rows if (r["test_id"] in g_set and r["test_id"] not in p0_set)]
            nt_c = [r for r in rows if (r["test_id"] not in g_set and r["test_id"] not in p0_set)]
            fp_c = [r for r in rows if (r["test_id"] in p0_set and r["test_id"] not in g_set)]
            tp_c = [r for r in rows if (r["test_id"] in p0_set and r["test_id"] in g_set)]
            fn_rows.extend(fn_c)
            fp_rows.extend(fp_c)

            u_p: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for fn_r in fn_c:
                fn_f = fn_r["test_id"].split("::", 1)[0]
                sf = [c for c in nt_c if c["test_id"].split("::", 1)[0] == fn_f]
                if sf:
                    for c in sf[:12]:
                        u_p.append((fn_r, c))
                else:
                    api = [c for c in nt_c if c["ep_symbol_call"] or c["a_target_call_match"] != "none"]
                    for c in api[:12]:
                        u_p.append((fn_r, c))
            if u_p:
                unselected_pairs[tid] = u_p

            s_p: list[tuple[dict[str, Any], dict[str, Any]]] = []
            for fp_r in fp_c:
                fp_f = fp_r["test_id"].split("::", 1)[0]
                sf = [t for t in tp_c if t["test_id"].split("::", 1)[0] == fp_f]
                chosen = sf if sf else tp_c
                for t in chosen[:12]:
                    s_p.append((fp_r, t))
            if s_p:
                selected_pairs[tid] = s_p

        def _eval_pred(source_kind: str, group_lbl: str, fname: str, pred_fn: Any) -> dict[str, Any]:
            def _val(r: dict[str, Any]) -> bool | None:
                if source_kind == "orig":
                    return pred_fn(r)
                fr = facts_by_mtt.get((model, r["task_id"], r["test_id"]))
                return None if fr is None else pred_fn(fr)

            vals_pos = [_val(r) for r in all_pos_rows]
            res_rate = sum(1 for v in vals_pos if v is not None) / max(1, len(vals_pos))
            vals_neg = [_val(r) for r in neg40_rows]
            neg_rate = sum(1 for v in vals_neg if v is True) / max(1, len(vals_neg))

            fn_prs = {r["task_id"] for r in fn_rows if _val(r) is True}
            fp_prs = {r["task_id"] for r in fp_rows if _val(r) is True}
            fn_repos = {_task_repo(t) for t in fn_prs}
            fp_repos = {_task_repo(t) for t in fp_prs}

            def _macro(pmap: dict[str, list[tuple[dict[str, Any], dict[str, Any]]]]) -> dict[str, float]:
                if not pmap:
                    return {k: 0.0 for k in ("target_only", "control_only", "both", "neither", "unknown")}
                acc = defaultdict(float)
                for _tid, plist in pmap.items():
                    n_p = len(plist)
                    loc = defaultdict(int)
                    for rt, rc in plist:
                        loc[_pair_bucket(_val(rt), _val(rc))] += 1
                    for k in ("target_only", "control_only", "both", "neither", "unknown"):
                        acc[k] += loc[k] / n_p
                n_pr = len(pmap)
                return {k: acc[k] / n_pr for k in ("target_only", "control_only", "both", "neither", "unknown")}

            u = _macro(unselected_pairs)
            s = _macro(selected_pairs)
            return {
                "model": model,
                "source_kind": source_kind,
                "group": group_lbl,
                "feature": fname,
                "resolvable_rate": round(res_rate, 4),
                "neg40_fire_rate": round(neg_rate, 4),
                "fn_support_prs": len(fn_prs),
                "fn_support_repos": len(fn_repos),
                "fp_support_prs": len(fp_prs),
                "fp_support_repos": len(fp_repos),
                "unsel_target_only": round(u["target_only"], 4),
                "unsel_control_only": round(u["control_only"], 4),
                "unsel_both": round(u["both"], 4),
                "unsel_neither": round(u["neither"], 4),
                "unsel_unknown": round(u["unknown"], 4),
                "unsel_net_adv": round(u["target_only"] - u["control_only"], 4),
                "sel_target_only": round(s["target_only"], 4),
                "sel_control_only": round(s["control_only"], 4),
                "sel_both": round(s["both"], 4),
                "sel_neither": round(s["neither"], 4),
                "sel_unknown": round(s["unknown"], 4),
                "sel_net_adv": round(s["target_only"] - s["control_only"], 4),
            }

        for grp, fname, pfn in T8A_SPLIT_PREDICATES:
            audit_rows.append(_eval_pred("orig", grp, fname, pfn))
        for grp, fname, pfn in T8B_FACT_PREDICATES:
            audit_rows.append(_eval_pred("facts", grp, fname, pfn))

    csv_path = output_dir / "feature-audit-split.csv"
    if audit_rows:
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(audit_rows[0].keys()))
            w.writeheader()
            w.writerows(audit_rows)

    md_lines = [
        "# T8a / T8b 结构事实拆分与多源同题判别审计报告（宿主只读）",
        "",
        f"- 审计时间：`{now_utc()}`",
        "- 说明：同题净优势 = `target_only - control_only`（衡量特征更常单独出现在哪一方，不解释为 F1 增益）。",
        "",
        "## 1. T8a：原表 `a_case_rows_known >= 3` 按来源分桶统计",
        "",
    ]
    for m in models:
        bc = dict(bucket_counts_t8a.get(m, {}))
        md_lines.append(
            f"- `{m}`：总计 `{bc.get('ge3_total', 0)}` 条（`repeated_assertions={bc.get('repeated_assertions', 0)}`、"
            f"`parametrize_table={bc.get('parametrize_table', 0)}`、`explicit_case_list={bc.get('explicit_case_list', 0)}`）"
        )
    md_lines.extend(["", "| 模型 | 组别 | 特征 | FN PR/仓 | 未选目标独有 | 未选对照独有 | 未选双方都有 | 未选净优势 | Neg-40 暴露率 |", "|---|---|---|---:|---:|---:|---:|---:|---:|"])
    for r in audit_rows:
        md_lines.append(
            f"| `{r['model']}` | `{r['group']}` | `{r['feature']}` | {r['fn_support_prs']}/{r['fn_support_repos']} | "
            f"{r['unsel_target_only']:.4f} | {r['unsel_control_only']:.4f} | {r['unsel_both']:.4f} | "
            f"{r['unsel_net_adv']:+.4f} | {r['neg40_fire_rate']:.4f} |"
        )
    (output_dir / "feature-audit-split.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")

    summary = {
        "schema": "v515-t8-split-audit-v1",
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "t8a_bucket_counts": {m: dict(v) for m, v in bucket_counts_t8a.items()},
        "audit_rows": len(audit_rows),
        "csv_path": str(csv_path),
    }
    write_json(output_dir / "feature-audit-split-summary.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T8a/T8b structural facts exporter and host split auditor")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    out: dict[str, Any] = {}
    out["public_export"] = export_structural_facts(
        public_features_jsonl=args.public_features,
        stage1_root=args.stage1_root,
        models=args.models,
        output_dir=args.public_output_dir,
        workers=max(1, int(args.workers)),
    )
    if args.host_output_dir is not None and args.train_labels is not None:
        out["host_split_audit"] = run_structural_facts_split_audit(
            public_features_jsonl=args.public_features,
            structural_facts_jsonl=args.public_output_dir / "structural-facts.jsonl",
            stage1_root=args.stage1_root,
            models=args.models,
            train_labels_path=args.train_labels,
            output_dir=args.host_output_dir,
        )
    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
