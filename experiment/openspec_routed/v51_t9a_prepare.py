"""v5.1.5 T9a.2: Public comparison/heuristics v2 pack builder, strict verifier, migration diff, and host coverage auditor.

Public outputs (`--public-output-dir`):
- `t9a-comparisons.jsonl`: v2 verified `SingleCandidateFacts` + semantically truthful `CandidateComparison` (B0 k=6, 8, 12)
- `t9a-heuristics.jsonl`: v2 frozen-template `HeuristicDirective`s with `blocked_by_audit_errors` vs `fallback_to_previous_layer`
- `t9a-audit.json`: zero dangling fact_ids, zero dangling/swapped ref_ids, zero OOB candidate indices, zero unsupported claims
- `comparison-migration.csv` (when `--previous-heuristics` is supplied): per-directive migration classification
  (`kept`, `rewritten`, `refs_completed`, `downgraded`, `deleted`) with exact reason.

Host-only outputs (`--host-output-dir` + `--train-labels`, NEVER enters prompts):
- `t9a-coverage-host.csv`: FN / FP / TP coverage + 3 separate alignment rates:
  `structurally_comparable_pair_rate`, `target_name_overlap_rate`, `verified_origin_pair_rate`.
- `t9a-coverage-summary.md`
"""
from __future__ import annotations

import argparse
from collections import defaultdict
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
    COMPARISON_RULE_VERSION,
    HEURISTICS_RULE_VERSION,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    validate_comparison_and_heuristics,
)


def _classify_migration(
    *,
    old_heuristics_jsonl: Path,
    new_heur_by_key: dict[tuple[str, str, str, int], dict[str, Any]],
    new_cmp_by_key: dict[tuple[str, str, str, int], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Build per-directive `comparison-migration.csv` comparing v1 directives to v2 directives."""
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)

    for ln in old_heuristics_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        old_h = json.loads(ln)
        key = (str(old_h["model"]), str(old_h["task_id"]), str(old_h["ranker"]), int(old_h["k"]))
        new_h = new_heur_by_key.get(key)
        new_c = new_cmp_by_key.get(key)
        new_dirs = list((new_h or {}).get("directives") or [])
        new_by_cands: dict[tuple[int, ...], list[dict[str, Any]]] = defaultdict(list)
        for d in new_dirs:
            new_by_cands[tuple(int(x) for x in d["candidate_indices"])].append(d)

        for od in old_h.get("directives") or []:
            old_clause = str(od["clause_id"])
            old_cands = tuple(int(x) for x in od["candidate_indices"])
            old_refs = set(od.get("ref_ids") or [])
            matches = new_by_cands.get(old_cands) or []

            action = "deleted"
            new_clause = ""
            reason = "no_longer_supported_in_v2"

            if old_clause == "CLAUSE_COMPARE_PARAMETRIZE_VS_SINGLE":
                case_m = [d for d in matches if d["template_id"] == "H_CASE_ORG_COMPARE"]
                if case_m:
                    nc = str(case_m[0]["clause_id"])
                    new_clause = nc
                    if nc == "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES":
                        action = "rewritten"
                        reason = "both_sides_static_parametrize_not_single_case"
                    elif nc == "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP":
                        action = "rewritten"
                        reason = "other_side_has_dynamic_or_explicit_list_or_loop"
                    else:
                        action = "rewritten"
                        reason = "renamed_to_unparametrized_body_without_single_case_claim"
                else:
                    action = "deleted"
                    reason = "case_org_precondition_not_met"

            elif old_clause in ("CLAUSE_COMPARE_ASSERT_STRENGTH_SAME_TARGET", "CLAUSE_COMPARE_EXACT_COUNT_SAME_TARGET"):
                orig_m = [d for d in matches if d["template_id"] == "H_ASSERT_MODE_VERIFIED_ORIGIN"]
                if orig_m:
                    action = "rewritten"
                    new_clause = str(orig_m[0]["clause_id"])
                    reason = "verified_call_origin_confirmed"
                else:
                    action = "downgraded"
                    reason = "expr_name_only_no_verified_call_origin_downgraded_to_single_side"

            elif old_clause == "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK":
                own_m = [d for d in matches if d["clause_id"] == "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK"]
                if own_m:
                    new_clause = old_clause
                    new_refs = set(own_m[0].get("ref_ids") or [])
                    if new_refs != old_refs:
                        action = "refs_completed"
                        reason = f"completed_paired_callsite_def_refs:{len(old_refs)}->{len(new_refs)}"
                    else:
                        action = "kept"
                        reason = "complete_paired_refs_verified"
                else:
                    action = "downgraded"
                    reason = "missing_paired_asserting_helper_or_callback_refs_downgraded_to_single_side"

            else:
                same_m = [d for d in matches if d["clause_id"] == old_clause]
                if same_m:
                    new_clause = old_clause
                    new_refs = set(same_m[0].get("ref_ids") or [])
                    if new_refs != old_refs:
                        action = "refs_completed"
                        reason = f"refs_updated:{len(old_refs)}->{len(new_refs)}"
                    else:
                        action = "kept"
                        reason = "unchanged_and_verified"
                else:
                    action = "deleted"
                    reason = "evicted_by_cap_or_precondition_not_met"

            counts[action] += 1
            rows.append({
                "model": key[0],
                "task_id": key[1],
                "ranker": key[2],
                "k": key[3],
                "candidate_indices": ",".join(str(x) for x in old_cands),
                "old_clause_id": old_clause,
                "new_clause_id": new_clause,
                "migration_action": action,
                "reason": reason,
            })

    return rows, dict(counts)


def run_t9a_prepare_and_audit(
    *,
    selected_candidates_jsonl: Path,
    structural_facts_jsonl: Path,
    fact_refs_jsonl: Path,
    public_output_dir: Path,
    rankers: tuple[str, ...] = ("B0",),
    widths_k: tuple[int, ...] = (6, 8, 12),
    max_bytes: int = 8_192,
    previous_heuristics_jsonl: Path | None = None,
    host_output_dir: Path | None = None,
    stage1_root: Path | None = None,
    train_labels_path: Path | None = None,
) -> dict[str, Any]:
    """Build and verify T9a.2 v2 comparisons + heuristics for T6b selected lists (k=6/8/12) × T8 structural facts."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    facts_by_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for ln in structural_facts_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            facts_by_mt[(str(r["model_profile"]), str(r["task_id"]))][str(r["test_id"])] = r

    refs_by_id: dict[str, dict[str, Any]] = {}
    for ln in fact_refs_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            refs_by_id[str(r["ref_id"])] = r

    cmp_path = public_output_dir / "t9a-comparisons.jsonl"
    heur_path = public_output_dir / "t9a-heuristics.jsonl"

    all_errors: list[dict[str, Any]] = []
    pub_stats: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    bundles_by_cfg: dict[tuple[str, str, int], list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]] = defaultdict(list)
    new_heur_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    new_cmp_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}

    with cmp_path.open("w", encoding="utf-8") as fc, heur_path.open("w", encoding="utf-8") as fh:
        for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            sel = json.loads(ln)
            rk = str(sel["ranker"])
            kv = int(sel["k"])
            mb = int(sel["max_bytes"])
            if rk not in rankers or kv not in widths_k or mb != max_bytes:
                continue
            m = str(sel["model"])
            tid = str(sel["task_id"])
            base_sha = str(sel.get("base_sha") or "")
            disp_ids = list(sel.get("displayed_candidate_ids") or [])

            cmp_b = build_task_candidate_comparisons(
                model=m,
                task_id=tid,
                base_sha=base_sha,
                displayed_candidate_ids=disp_ids,
                facts_by_test_id=facts_by_mt.get((m, tid)) or {},
                fact_refs_by_id=refs_by_id,
            )
            heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
            errs = validate_comparison_and_heuristics(
                comparison_bundle=cmp_b,
                heuristics_bundle=heur_b,
                displayed_count=len(disp_ids),
                expected_base_sha=base_sha,
                fact_refs_by_id=refs_by_id,
                expected_model=m,
                expected_task_id=tid,
                displayed_candidate_ids=disp_ids,
            )
            if errs:
                all_errors.append({"model": m, "task_id": tid, "ranker": rk, "k": kv, "errors": errs})

            cmp_out = {
                **cmp_b,
                "ranker": rk,
                "k": kv,
                "max_bytes": mb,
                "locations_sha256": sel["locations_sha256"],
            }
            heur_out = {
                **heur_b,
                "ranker": rk,
                "k": kv,
                "max_bytes": mb,
                "locations_sha256": sel["locations_sha256"],
            }
            fc.write(json.dumps(cmp_out, ensure_ascii=False) + "\n")
            fh.write(json.dumps(heur_out, ensure_ascii=False) + "\n")
            new_cmp_by_key[(m, tid, rk, kv)] = cmp_out
            new_heur_by_key[(m, tid, rk, kv)] = heur_out

            cfg_key = f"{m}::{rk}::k{kv}"
            st = pub_stats[cfg_key]
            st["tasks"] += 1
            st["validation_errors"] += len(errs)
            st["blocked_by_audit_errors"] += int(bool(heur_b.get("blocked_by_audit_errors")))
            st["tasks_with_single_facts"] += int(len(cmp_b["single_candidate_facts"]) > 0)
            st["tasks_with_pairwise"] += int(len(cmp_b["pairwise_comparisons"]) > 0)
            st["total_pairwise"] += len(cmp_b["pairwise_comparisons"])
            st["tasks_with_directives"] += int(len(heur_b["directives"]) > 0)
            st["tasks_fallback"] += int(bool(heur_b["fallback_to_previous_layer"]))
            st["total_directives"] += len(heur_b["directives"])
            for p in cmp_b["pairwise_comparisons"]:
                st[f"cmp_{p['comparison_kind']}"] += 1
                if p["comparison_kind"] == "case_organization_diff":
                    st[f"case_rel_{p['case_org_relation']}"] += 1
            for d in heur_b["directives"]:
                st[f"clause_{d['clause_id']}"] += 1

            bundles_by_cfg[(m, rk, kv)].append((sel, cmp_b, heur_b))

    migration_counts: dict[str, int] = {}
    if previous_heuristics_jsonl is not None and previous_heuristics_jsonl.is_file():
        mig_rows, migration_counts = _classify_migration(
            old_heuristics_jsonl=previous_heuristics_jsonl,
            new_heur_by_key=new_heur_by_key,
            new_cmp_by_key=new_cmp_by_key,
        )
        mig_csv = public_output_dir / "comparison-migration.csv"
        if mig_rows:
            with mig_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(mig_rows[0].keys()))
                w.writeheader()
                w.writerows(mig_rows)

    audit_doc = {
        "schema": "v515-t9a2-audit-v2",
        "comparison_rule_version": COMPARISON_RULE_VERSION,
        "heuristics_rule_version": HEURISTICS_RULE_VERSION,
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "comparisons_sha256": sha256_file(cmp_path),
        "heuristics_sha256": sha256_file(heur_path),
        "total_validation_errors": len(all_errors),
        "errors_sample": all_errors[:10],
        "migration_counts": migration_counts,
        "stats_by_config": {k: dict(v) for k, v in sorted(pub_stats.items())},
        "passed": len(all_errors) == 0,
    }
    write_json(public_output_dir / "t9a-audit.json", audit_doc)

    # Host-only coverage & 3-tier alignment audit (strictly isolated from public artifacts)
    cov_rows: list[dict[str, Any]] = []
    if host_output_dir is not None and stage1_root is not None and train_labels_path is not None:
        raw_lbl = read_json(train_labels_path)
        all_labels = raw_lbl.get("labels", raw_lbl)
        models_seen = sorted({m for m, _, _ in bundles_by_cfg})
        seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
        splits_by_m: dict[str, dict[str, str]] = {}
        for m in models_seen:
            m_s1 = stage1_root / m
            seals_by_m[m] = {
                r["task_id"]: r
                for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
            }
            sp: dict[str, str] = {}
            for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
                pf = m_s1 / sub / "plan.json"
                if pf.is_file():
                    for tgt in read_json(pf).get("targets") or []:
                        sp[tgt["task_id"]] = sname
            splits_by_m[m] = sp

        for (m, rk, kv), items in sorted(bundles_by_cfg.items()):
            fn_vis = fn_sf = fn_pair = fn_dir = 0
            fp_vis = fp_sf = fp_pair = fp_dir = 0
            tp_vis = tp_sf = tp_pair = tp_dir = 0
            pos_tasks = pos_fallback = neg_tasks = neg_fallback = 0
            total_pairs_possible = 0
            structurally_comparable_pairs = 0
            target_name_overlap_pairs = 0
            verified_origin_pairs = 0

            for sel, cmp_b, heur_b in items:
                tid = str(sel["task_id"])
                sname = splits_by_m[m].get(tid, "")
                if sname == "train_neg40":
                    neg_tasks += 1
                    neg_fallback += int(bool(heur_b["fallback_to_previous_layer"]))
                    continue
                lv = all_labels.get(tid)
                g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                if not g_set:
                    continue
                pos_tasks += 1
                pos_fallback += int(bool(heur_b["fallback_to_previous_layer"]))
                p0_set = set((seals_by_m[m].get(tid) or {}).get("canonical_p0") or [])
                disp_ids = list(sel.get("displayed_candidate_ids") or [])
                idx_to_id = {i: cid for i, cid in enumerate(disp_ids, start=1)}

                sf_ids = {idx_to_id[sf["candidate"]] for sf in cmp_b["single_candidate_facts"] if sf["candidate"] in idx_to_id}
                pair_ids = {
                    idx_to_id[c]
                    for p in cmp_b["pairwise_comparisons"]
                    for c in (p["cand_a"], p["cand_b"])
                    if c in idx_to_id
                }
                dir_ids = {
                    idx_to_id[c]
                    for d in heur_b["directives"]
                    for c in d["candidate_indices"]
                    if c in idx_to_id
                }

                # Separate 3-tier pair statistics (structural comparable, target name overlap, verified origin)
                pair_set_struct = {
                    (min(int(p["cand_a"]), int(p["cand_b"])), max(int(p["cand_a"]), int(p["cand_b"])))
                    for p in cmp_b["pairwise_comparisons"]
                }
                pair_set_origin = {
                    (min(int(p["cand_a"]), int(p["cand_b"])), max(int(p["cand_a"]), int(p["cand_b"])))
                    for p in cmp_b["pairwise_comparisons"]
                    if p.get("target_alignment_basis") == "verified_call_origin"
                }
                sfs = cmp_b["single_candidate_facts"]
                for i in range(len(sfs)):
                    ci = int(sfs[i]["candidate"])
                    ti = set(sfs[i].get("assert_direct_targets") or [])
                    for j in range(i + 1, len(sfs)):
                        cj = int(sfs[j]["candidate"])
                        total_pairs_possible += 1
                        pk = (min(ci, cj), max(ci, cj))
                        if pk in pair_set_struct:
                            structurally_comparable_pairs += 1
                        if ti & set(sfs[j].get("assert_direct_targets") or []):
                            target_name_overlap_pairs += 1
                        if pk in pair_set_origin:
                            verified_origin_pairs += 1

                disp_set = set(disp_ids)
                fn_s = (g_set - p0_set) & disp_set
                fp_s = (p0_set - g_set) & disp_set
                tp_s = (p0_set & g_set) & disp_set

                fn_vis += len(fn_s)
                fn_sf += len(fn_s & sf_ids)
                fn_pair += len(fn_s & pair_ids)
                fn_dir += len(fn_s & dir_ids)

                fp_vis += len(fp_s)
                fp_sf += len(fp_s & sf_ids)
                fp_pair += len(fp_s & pair_ids)
                fp_dir += len(fp_s & dir_ids)

                tp_vis += len(tp_s)
                tp_sf += len(tp_s & sf_ids)
                tp_pair += len(tp_s & pair_ids)
                tp_dir += len(tp_s & dir_ids)

            cov_rows.append({
                "model": m,
                "ranker": rk,
                "k": kv,
                "max_bytes": max_bytes,
                "pos_tasks": pos_tasks,
                "pos_fallback_rate": round(pos_fallback / max(1, pos_tasks), 4),
                "neg40_tasks": neg_tasks,
                "neg40_fallback_rate": round(neg_fallback / max(1, neg_tasks), 4),
                "fn_visible": fn_vis,
                "fn_with_single_fact": fn_sf,
                "fn_with_pairwise": fn_pair,
                "fn_with_directive": fn_dir,
                "fp_visible": fp_vis,
                "fp_with_single_fact": fp_sf,
                "fp_with_pairwise": fp_pair,
                "fp_with_directive": fp_dir,
                "tp_visible": tp_vis,
                "tp_with_single_fact": tp_sf,
                "tp_with_pairwise": tp_pair,
                "tp_with_directive": tp_dir,
                "structurally_comparable_pair_rate": round(structurally_comparable_pairs / max(1, total_pairs_possible), 4),
                "target_name_overlap_rate": round(target_name_overlap_pairs / max(1, total_pairs_possible), 4),
                "verified_origin_pair_rate": round(verified_origin_pairs / max(1, total_pairs_possible), 4),
            })

        cov_csv = host_output_dir / "t9a-coverage-host.csv"
        if cov_rows:
            with cov_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(cov_rows[0].keys()))
                w.writeheader()
                w.writerows(cov_rows)

        md = [
            "# T9a.2 语义修正后的结构事实与条件指令覆盖报告（宿主只读）",
            "",
            f"- 审计时间：`{now_utc()}`",
            f"- 公开包规则版本：`{COMPARISON_RULE_VERSION}` / `{HEURISTICS_RULE_VERSION}`",
            f"- 公开包校验错误数：`{len(all_errors)}`",
            f"- 迁移统计（相对 v1）：`{migration_counts}`",
            "",
            "| 模型 | 排序器 | k | FN(可见/单侧/配对/指令) | FP(可见/单侧/配对/指令) | TP(可见/单侧/配对/指令) | 结构可比对率 | 目标名称重合率 | 已验来源对率 | Pos回退率 | Neg40回退率 |",
            "|---|---|---:|---|---|---|---|---:|---:|---:|---:|---:|",
        ]
        for r in cov_rows:
            md.append(
                f"| `{r['model']}` | `{r['ranker']}` | {r['k']} | "
                f"{r['fn_visible']}/{r['fn_with_single_fact']}/{r['fn_with_pairwise']}/{r['fn_with_directive']} | "
                f"{r['fp_visible']}/{r['fp_with_single_fact']}/{r['fp_with_pairwise']}/{r['fp_with_directive']} | "
                f"{r['tp_visible']}/{r['tp_with_single_fact']}/{r['tp_with_pairwise']}/{r['tp_with_directive']} | "
                f"{r['structurally_comparable_pair_rate']:.1%} | {r['target_name_overlap_rate']:.1%} | "
                f"{r['verified_origin_pair_rate']:.1%} | {r['pos_fallback_rate']:.1%} | {r['neg40_fallback_rate']:.1%} |"
            )
        (host_output_dir / "t9a-coverage-summary.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    return {
        "schema": "v515-t9a2-prepare-summary-v2",
        "live_model_calls_made": 0,
        "audit": audit_doc,
        "host_coverage_rows": len(cov_rows),
        "passed": audit_doc["passed"],
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T9a.2 v2 comparison & heuristics pack builder + verifier + migration")
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--structural-facts", type=Path, required=True)
    parser.add_argument("--fact-refs", type=Path, required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--previous-heuristics", type=Path, default=None)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--stage1-root", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--rankers", nargs="+", default=["B0"])
    parser.add_argument("--widths-k", nargs="+", type=int, default=[6, 8, 12])
    args = parser.parse_args()

    res = run_t9a_prepare_and_audit(
        selected_candidates_jsonl=args.selected_candidates,
        structural_facts_jsonl=args.structural_facts,
        fact_refs_jsonl=args.fact_refs,
        public_output_dir=args.public_output_dir,
        rankers=tuple(args.rankers),
        widths_k=tuple(args.widths_k),
        previous_heuristics_jsonl=args.previous_heuristics,
        host_output_dir=args.host_output_dir,
        stage1_root=args.stage1_root,
        train_labels_path=args.train_labels,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
