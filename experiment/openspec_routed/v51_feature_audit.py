"""Host-only Gate 1 (P7.2) minimum discrimination auditor for v5.1.5 features.

Connects `public-features.jsonl` (zero-oracle public D-layer features) with host-only
training labels and sealed P0 to evaluate within-PR discrimination on two pools:
1. Unselected pool (`D - P0`): FN vs same-file (or same-PR API-matched) unselected non-target.
2. Selected pool (`D & P0`): FP vs same-file (or same-PR) TP.

Preserves separate assessments for ranking/gating utility vs Prompt contrast utility
(a feature with weak directional ranking gain may still have high symmetric contrast
value for Agent prompts and is NOT discarded).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import hashlib
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json

# Auditable deterministic binary predicates derived strictly from `public-features.jsonl`
FEATURE_PREDICATES: list[tuple[str, str, Any]] = [
    # B0 baseline
    ("B0", "ep_symbol_call", lambda r: bool(r["ep_symbol_call"])),
    ("B0", "ep_explicit_file", lambda r: bool(r["ep_explicit_file"])),
    ("B0", "ep_module_stem", lambda r: bool(r["ep_module_stem"])),
    ("B0", "ep_symbol_name", lambda r: bool(r["ep_symbol_name"])),
    ("B0", "ep_kwarg", lambda r: bool(r["ep_kwarg"])),
    ("B0", "ep_literal", lambda r: bool(r["ep_literal"])),
    ("B0", "ep_env_guard", lambda r: bool(r["ep_env_guard"])),
    ("B0", "ep_exception", lambda r: bool(r["ep_exception"])),
    ("B0", "ep_bm25_lexical", lambda r: bool(r["ep_bm25_lexical"])),
    ("B0", "cat_count_ge_2", lambda r: int(r["cat_count"]) >= 2),
    ("B0", "has_flowing_boundary", lambda r: bool(r["has_flowing_boundary"])),
    ("B0", "has_mock_interception", lambda r: bool(r["has_mock_interception"])),
    ("B0", "p0_same_file", lambda r: bool(r["p0_same_file"])),
    ("B0", "p0_callee_overlap_gt_0", lambda r: float(r["p0_callee_overlap_ratio"]) > 0.0),
    ("B0", "qualname_clue_jaccard_gt_0", lambda r: float(r["qualname_clue_jaccard"]) > 0.0),
    # Pack A: test organization & behavior ownership (deterministic AST)
    ("A", "a_exact_prod_binding", lambda r: r["a_target_call_match"] == "exact_prod_binding"),
    ("A", "a_direct_or_helper_call", lambda r: r["a_target_call_match"] in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded")),
    ("A", "a_lexical_only", lambda r: r["a_target_call_match"] == "lexical_only"),
    ("A", "a_parametrize_table", lambda r: None if r["a_case_table_owner"] == "unknown" else (r["a_case_table_owner"] == "parametrize_table")),
    ("A", "a_multi_case_table_or_loop", lambda r: None if r["a_case_table_owner"] == "unknown" else (r["a_case_table_owner"] in ("parametrize_table", "explicit_case_list", "input_loop"))),
    ("A", "a_repeated_assertions", lambda r: None if r["a_case_table_owner"] == "unknown" else (r["a_case_table_owner"] == "repeated_assertions")),
    ("A", "a_case_rows_ge_3", lambda r: None if r["a_case_rows_known"] is None else (int(r["a_case_rows_known"]) >= 3)),
    ("A", "a_same_axis_sibling_ge_1", lambda r: int(r["a_same_axis_sibling_count"]) >= 1),
    ("A", "a_local_assertion", lambda r: bool(r["a_local_assertion"])),
    ("A", "a_shared_check_only", lambda r: bool(r["a_shared_check_only"])),
    ("A", "a_method_owns_input", lambda r: bool(r["a_method_owns_input"])),
    ("A", "a_has_membership_assert", lambda r: bool(r["a_has_membership_assert"])),
    ("A", "a_has_exact_count_assert", lambda r: bool(r["a_has_exact_count_assert"])),
    ("A", "a_has_equality_assert", lambda r: bool(r["a_has_equality_assert"])),
    ("A", "a_has_type_assert", lambda r: bool(r["a_has_type_assert"])),
    ("A", "a_p0_uncovered_callee", lambda r: bool(r["a_p0_uncovered_callee"])),
    ("A", "a_p0_uncovered_assert_dim", lambda r: bool(r["a_p0_uncovered_assert_dim"])),
    ("A", "a_p0_uncovered_axis", lambda r: bool(r["a_p0_uncovered_axis"])),
    # Pack B: argument binding, warnings, and local execution guards (deterministic AST)
    ("B", "b_has_omitted_default", lambda r: bool(r["b_has_omitted_default"])),
    ("B", "b_has_omitted_task_kwarg", lambda r: bool(r["b_has_omitted_task_kwarg"])),
    ("B", "b_has_explicit_task_kwarg", lambda r: bool(r["b_has_explicit_task_kwarg"])),
    ("B", "b_multi_callsite_mix", lambda r: bool(r["b_multi_callsite_mix"])),
    ("B", "b_receiver_resolved", lambda r: None if r["b_receiver_resolution"] == "none" else (r["b_receiver_resolution"] == "resolved")),
    ("B", "b_warning_capture_any", lambda r: r["b_warning_capture_mode"] != "none"),
    ("B", "b_guard_applies_any", lambda r: r["b_guard_applies"] != "none"),
    ("B", "b_fixture_scope_resolved", lambda r: r["b_fixture_scope_match"] == "resolved_local_or_conftest"),
    ("B", "b_pass_body_with_guard", lambda r: bool(r["b_pass_body_with_guard"])),
    ("B_NLP", "b_nlp_default_and_omitted", lambda r: bool(r["b_nlp_clue_default_mention"]) and bool(r["b_has_omitted_default"])),
    ("B_NLP", "b_nlp_deprec_and_warning_cap", lambda r: bool(r["b_nlp_clue_deprecation_warning"]) and (r["b_warning_capture_mode"] != "none")),
    ("B_NLP", "b_nlp_guard_and_local_guard", lambda r: bool(r["b_nlp_clue_guard_or_skip"]) and (r["b_guard_applies"] != "none")),
]


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def _pair_bucket(v_target: bool | None, v_ctrl: bool | None) -> str:
    if v_target is None or v_ctrl is None:
        return "unknown"
    if v_target and not v_ctrl:
        return "target_only"
    if not v_target and v_ctrl:
        return "control_only"
    if v_target and v_ctrl:
        return "both"
    return "neither"


def run_feature_audit(
    *,
    public_features_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    train_labels_path: Path,
    output_dir: Path,
) -> dict[str, Any]:
    """Run P7.2 host-only minimum discrimination audit on `public-features.jsonl`."""
    output_dir.mkdir(parents=True, exist_ok=True)
    raw_lbl = read_json(train_labels_path)
    all_labels = raw_lbl.get("labels", raw_lbl)

    # Load public features grouped by (model, task_id)
    feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    total_rows_loaded = 0
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        feats_by_mt[(r["model_profile"], r["task_id"])].append(r)
        total_rows_loaded += 1

    audit_rows: list[dict[str, Any]] = []
    confusion_samples: list[dict[str, Any]] = []
    model_pool_stats: dict[str, Any] = {}

    for model in models:
        m_s1 = stage1_root / model
        seals_f = m_s1 / "native-train-seals.jsonl"
        seals_by_tid = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
        }

        whitelist_split: dict[str, str] = {}
        for sub, split_name in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    whitelist_split[tgt["task_id"]] = split_name

        # Build within-PR comparison pairs for Unselected (FN vs non-target) and Selected (FP vs TP)
        unselected_pairs_by_tid: dict[str, list[tuple[dict[str, Any], dict[str, Any], str]]] = {}
        selected_pairs_by_tid: dict[str, list[tuple[dict[str, Any], dict[str, Any], str]]] = {}
        all_pos_d_rows: list[dict[str, Any]] = []
        neg40_d_rows: list[dict[str, Any]] = []
        fn_rows_all: list[dict[str, Any]] = []
        fp_rows_all: list[dict[str, Any]] = []

        for tid, split_name in sorted(whitelist_split.items()):
            seal = seals_by_tid.get(tid)
            if not seal or seal.get("sealed") is not True:
                continue
            rows = feats_by_mt.get((model, tid)) or []
            if split_name == "train_neg40":
                neg40_d_rows.extend(rows)
                continue

            if tid not in all_labels:
                raise KeyError(f"Missing Train-157 label for {tid}")
            lv = all_labels[tid]
            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
            if not g_set:
                # Zero-target Train-157 (#8067) kept separate
                continue

            p0_set = set(seal.get("canonical_p0") or [])
            all_pos_d_rows.extend(rows)

            fn_cands = [r for r in rows if (r["test_id"] in g_set and r["test_id"] not in p0_set)]
            non_target_cands = [r for r in rows if (r["test_id"] not in g_set and r["test_id"] not in p0_set)]
            fp_cands = [r for r in rows if (r["test_id"] in p0_set and r["test_id"] not in g_set)]
            tp_cands = [r for r in rows if (r["test_id"] in p0_set and r["test_id"] in g_set)]

            fn_rows_all.extend(fn_cands)
            fp_rows_all.extend(fp_cands)

            # Unselected pool pairs: match FN with same-file non-target first, else API-matched same-PR non-target
            u_pairs: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            for fn_r in fn_cands:
                fn_file = fn_r["test_id"].split("::", 1)[0]
                same_file_ctrls = [c for c in non_target_cands if c["test_id"].split("::", 1)[0] == fn_file]
                if same_file_ctrls:
                    for c in same_file_ctrls[:12]:
                        u_pairs.append((fn_r, c, "same_file"))
                else:
                    api_ctrls = [
                        c for c in non_target_cands
                        if c["ep_symbol_call"] or c["a_target_call_match"] != "none"
                    ]
                    for c in api_ctrls[:12]:
                        u_pairs.append((fn_r, c, "same_pr_api"))
            if u_pairs:
                unselected_pairs_by_tid[tid] = u_pairs

            # Selected pool pairs: match FP with same-file TP first, else any TP in same PR
            s_pairs: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            for fp_r in fp_cands:
                fp_file = fp_r["test_id"].split("::", 1)[0]
                same_file_tps = [t for t in tp_cands if t["test_id"].split("::", 1)[0] == fp_file]
                chosen_tps = same_file_tps if same_file_tps else tp_cands
                scope_lbl = "same_file" if same_file_tps else "same_pr"
                for t in chosen_tps[:12]:
                    s_pairs.append((fp_r, t, scope_lbl))
            if s_pairs:
                selected_pairs_by_tid[tid] = s_pairs

        model_pool_stats[model] = {
            "pos_d_rows": len(all_pos_d_rows),
            "neg40_d_rows": len(neg40_d_rows),
            "fn_in_d": len(fn_rows_all),
            "fp_in_d": len(fp_rows_all),
            "unselected_comparable_prs": len(unselected_pairs_by_tid),
            "unselected_total_pairs": sum(len(v) for v in unselected_pairs_by_tid.values()),
            "selected_comparable_prs": len(selected_pairs_by_tid),
            "selected_total_pairs": sum(len(v) for v in selected_pairs_by_tid.values()),
        }

        # Evaluate every predicate across both pools
        for pack, fname, pred_fn in FEATURE_PREDICATES:
            # Resolvable rate on all positive D rows
            vals_pos = [pred_fn(r) for r in all_pos_d_rows]
            resolvable_rate = (
                sum(1 for v in vals_pos if v is not None) / len(vals_pos)
                if vals_pos else 0.0
            )
            vals_neg = [pred_fn(r) for r in neg40_d_rows]
            neg40_fire_rate = (
                sum(1 for v in vals_neg if v is True) / len(vals_neg)
                if vals_neg else 0.0
            )

            # Distinct PRs & repos where feature fires on FN (or FP)
            fn_fire_prs = {r["task_id"] for r in fn_rows_all if pred_fn(r) is True}
            fp_fire_prs = {r["task_id"] for r in fp_rows_all if pred_fn(r) is True}
            fn_fire_repos = {_task_repo(t) for t in fn_fire_prs}
            fp_fire_repos = {_task_repo(t) for t in fp_fire_prs}

            def _macro_pair_stats(pairs_map: dict[str, list[tuple[dict[str, Any], dict[str, Any], str]]]) -> dict[str, float]:
                if not pairs_map:
                    return {"target_only": 0.0, "control_only": 0.0, "both": 0.0, "neither": 0.0, "unknown": 0.0}
                acc = defaultdict(float)
                for _tid, plist in pairs_map.items():
                    n_p = len(plist)
                    local = defaultdict(int)
                    for r_t, r_c, _sc in plist:
                        local[_pair_bucket(pred_fn(r_t), pred_fn(r_c))] += 1
                    for k in ("target_only", "control_only", "both", "neither", "unknown"):
                        acc[k] += local[k] / n_p
                n_pr = len(pairs_map)
                return {k: acc[k] / n_pr for k in ("target_only", "control_only", "both", "neither", "unknown")}

            u_stats = _macro_pair_stats(unselected_pairs_by_tid)
            s_stats = _macro_pair_stats(selected_pairs_by_tid)

            u_net = u_stats["target_only"] - u_stats["control_only"]
            s_net = s_stats["target_only"] - s_stats["control_only"]
            u_contrast_total = u_stats["target_only"] + u_stats["control_only"]
            s_contrast_total = s_stats["target_only"] + s_stats["control_only"]

            # Separate ranking utility tag vs prompt contrast potential (never discard prompt-useful features!)
            if u_net >= 0.05 and len(fn_fire_repos) >= 2:
                rank_tag = "add_positive"
            elif s_net >= 0.05 and len(fp_fire_repos) >= 2:
                rank_tag = "review_positive"
            elif u_net <= -0.05 and len(fn_fire_repos) >= 2:
                rank_tag = "add_negative_filter"
            else:
                rank_tag = "weak_directional"

            prompt_tag = (
                "high_contrast"
                if (u_contrast_total >= 0.15 or s_contrast_total >= 0.15) and (len(fn_fire_repos | fp_fire_repos) >= 2)
                else "low_contrast"
            )

            audit_rows.append({
                "model": model,
                "pack": pack,
                "feature": fname,
                "resolvable_rate": round(resolvable_rate, 4),
                "neg40_fire_rate": round(neg40_fire_rate, 4),
                "fn_support_prs": len(fn_fire_prs),
                "fn_support_repos": len(fn_fire_repos),
                "fp_support_prs": len(fp_fire_prs),
                "fp_support_repos": len(fp_fire_repos),
                "unselected_comparable_prs": len(unselected_pairs_by_tid),
                "u_fn_only": round(u_stats["target_only"], 4),
                "u_ctrl_only": round(u_stats["control_only"], 4),
                "u_both": round(u_stats["both"], 4),
                "u_neither": round(u_stats["neither"], 4),
                "u_unknown": round(u_stats["unknown"], 4),
                "u_net_advantage": round(u_net, 4),
                "selected_comparable_prs": len(selected_pairs_by_tid),
                "s_fp_only": round(s_stats["target_only"], 4),
                "s_tp_only": round(s_stats["control_only"], 4),
                "s_both": round(s_stats["both"], 4),
                "s_neither": round(s_stats["neither"], 4),
                "s_unknown": round(s_stats["unknown"], 4),
                "s_net_advantage": round(s_net, 4),
                "ranking_signal_tag": rank_tag,
                "prompt_contrast_potential": prompt_tag,
            })

            # Fixed-hash deterministic sampling of up to 3 support + 3 counterexample pairs per Pack A/B feature
            if pack in ("A", "B"):
                candidates_pos: list[tuple[str, dict[str, Any]]] = []
                candidates_neg: list[tuple[str, dict[str, Any]]] = []
                for tid_k, plist in unselected_pairs_by_tid.items():
                    for r_t, r_c, sc in plist:
                        bkt = _pair_bucket(pred_fn(r_t), pred_fn(r_c))
                        if bkt in ("target_only", "control_only"):
                            h = hashlib.sha256(f"{model}|{fname}|{tid_k}|{r_t['test_id']}|{r_c['test_id']}".encode("utf-8")).hexdigest()
                            rec = {
                                "model": model,
                                "pack": pack,
                                "feature": fname,
                                "pool": "unselected_FN_vs_ctrl",
                                "match_scope": sc,
                                "outcome": bkt,
                                "task_id": tid_k,
                                "target_test_id": r_t["test_id"],
                                "target_deep_rank": r_t["raw_deep_rank"],
                                "control_test_id": r_c["test_id"],
                                "control_deep_rank": r_c["raw_deep_rank"],
                                "sample_hash": h[:12],
                            }
                            if bkt == "target_only":
                                candidates_pos.append((h, rec))
                            else:
                                candidates_neg.append((h, rec))
                candidates_pos.sort(key=lambda x: x[0])
                candidates_neg.sort(key=lambda x: x[0])
                confusion_samples.extend(x[1] for x in candidates_pos[:3])
                confusion_samples.extend(x[1] for x in candidates_neg[:3])

    def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
        if not rows:
            path.write_text("", encoding="utf-8")
            return
        with path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)

    audit_csv = output_dir / "feature-audit.csv"
    conf_csv = output_dir / "confusion-pairs.csv"
    _write_csv(audit_csv, audit_rows)
    _write_csv(conf_csv, confusion_samples)

    summary = {
        "schema": "v515-gate1-feature-audit-v1",
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "public_features_sha256": sha256_file(public_features_jsonl),
        "total_public_rows": total_rows_loaded,
        "feature_predicates_audited": len(FEATURE_PREDICATES),
        "models": model_pool_stats,
        "feature_audit_csv": str(audit_csv),
        "confusion_pairs_csv": str(conf_csv),
    }
    write_json(output_dir / "gate1-summary.json", summary)

    # Render concise Gate 1 markdown report
    md = _render_gate1_report(summary, audit_rows, models)
    (output_dir / "gate1-report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    return summary


def _render_gate1_report(summary: dict[str, Any], audit_rows: list[dict[str, Any]], models: list[str]) -> list[str]:
    lines = [
        "# v5.1.5 闸门 1（P6.1 + P7.0–P7.2）特征判别力审计报告",
        "",
        f"- 审计时间：`{summary['audited_at']}`",
        f"- 公开特征表 SHA-256：`{summary['public_features_sha256']}`（总行 `{summary['total_public_rows']}`，额外模型调用 `0`）",
        "- 原则：排序收益不显著的特征若在同题中具有高对称对比率（`high_contrast`），保留其 Prompt 对比用途，不在闸门 1/2 提前淘汰。",
        "",
        "## 1. 样本池与可比对 PR 统计",
        "",
        "| 模型 | 正例 D 候选 | 负例-40 D 候选 | D 中 FN | D 中 FP | 未选池可比 PR（对数） | 已选池可比 PR（对数） |",
        "|---|---:|---:|---:|---:|---|---|",
    ]
    for m in models:
        st = summary["models"][m]
        lines.append(
            f"| `{m}` | {st['pos_d_rows']} | {st['neg40_d_rows']} | {st['fn_in_d']} | {st['fp_in_d']} | "
            f"{st['unselected_comparable_prs']} ({st['unselected_total_pairs']}) | "
            f"{st['selected_comparable_prs']} ({st['selected_total_pairs']}) |"
        )

    for m in models:
        m_rows = [r for r in audit_rows if r["model"] == m]
        lines.extend([
            "",
            f"## 2. `{m}` 特征判别力排名（按未选池净优势 `u_net_advantage` 降序）",
            "",
            "| 特征包 | 特征名 | 可解析率 | Neg-40 触发率 | FN 支持 PR/仓 | 未选池 FN独有 / 对照独有 / 净优势 | 已选池 FP独有 / TP独有 / 净优势 | 排序标签 | Prompt 对比价值 |",
            "|---|---|---:|---:|---|---|---|---|---|",
        ])
        for r in sorted(m_rows, key=lambda x: (-x["u_net_advantage"], x["pack"], x["feature"])):
            lines.append(
                f"| `{r['pack']}` | `{r['feature']}` | {r['resolvable_rate']:.1%} | {r['neg40_fire_rate']:.1%} | "
                f"{r['fn_support_prs']}/{r['fn_support_repos']} | "
                f"{r['u_fn_only']:.3f} / {r['u_ctrl_only']:.3f} / {r['u_net_advantage']:+.3f} | "
                f"{r['s_fp_only']:.3f} / {r['s_tp_only']:.3f} / {r['s_net_advantage']:+.3f} | "
                f"`{r['ranking_signal_tag']}` | `{r['prompt_contrast_potential']}` |"
            )

    return lines


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 Gate 1 (P7.2) host-only feature discrimination auditor")
    parser.add_argument("--public-features", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--train-labels", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    res = run_feature_audit(
        public_features_jsonl=args.public_features,
        stage1_root=args.stage1_root,
        models=args.models,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
