"""v5.1.5 T9c: Single-factor question-selection policy ablation (`Q0 / Q1 / Q2 / Q3`) & equal-budget replacement.

Strict invariants:
1. Built directly on frozen T9b.2 (`v515-constraint-renderer-v3`) with ZERO live model calls.
2. `Q0 / Q1 / Q2 / Q3` share BYTE-FOR-BYTE IDENTICAL `R / L / S / S+Repo` bytes and sealed `P0`
   on every single `(model, task_id, k)`; ONLY `CS` changes!
   - `Q0`: frozen T9b.2 baseline (rotation, `max_questions=2`, upstream `max_directives=8`)
   - `Q1`: same rotation, `max_questions=4` (separately counting count-cap vs byte-budget omission)
   - `Q2`: `max_questions=2`, public clue relevance + evidence completeness + candidate diversity + P0-in/out balance
   - `Q3`: `Q2` ordering + `max_questions=2`, removing ONLY the upstream `max_directives=8` cap (`max_directives=None`)
3. Also runs `k=6/12` robustness on `Q0` and equal-budget replacement (`full 8 KiB S` vs `reserved 5 KiB S`).
4. Public outputs (`question-funnel.csv`, `prompt-migration.csv`, `equal-budget-replacement.csv`,
   `prompt-manifest-{policy}.jsonl`, `arms-text-{policy}.jsonl`, `t9c-ablation-summary.json`) NEVER read host labels.
5. Host-only output (`question-policy-ablation.csv`) reports both `all_tasks` and fixed `c2_b40_subset`.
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
from .v51_t9b_render import _render_task_base_relations_worker

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_TOTAL_MAX_BYTES,
    build_testing_heuristics,
    render_five_arm_evidence_blocks,
)

POLICY_SPECS: tuple[tuple[str, str, int, int | None], ...] = (
    ("Q0", "q0_rotate_2", 2, 8),
    ("Q1", "q1_rotate_4", 4, 8),
    ("Q2", "q2_public_balanced_2", 2, 8),
    ("Q3", "q3_public_balanced_2_uncapped", 2, None),
)


def _f1(pred: set[str], gold: set[str]) -> float:
    if not gold:
        return 1.0 if not pred else 0.0
    if not pred:
        return 0.0
    inter = len(pred & gold)
    if inter == 0:
        return 0.0
    return (2.0 * inter) / (len(pred) + len(gold))


def _load_public_cand_scores(public_features_jsonl: Path | None) -> dict[tuple[str, str, str], float]:
    """Load strictly public task-clue relevance scores per `(model, task_id, test_id)` from `public-features.jsonl`."""
    scores: dict[tuple[str, str, str], float] = {}
    if public_features_jsonl is None or not public_features_jsonl.is_file():
        return scores
    for ln in public_features_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        m = str(r.get("model_profile") or r.get("model") or "")
        tid = str(r.get("task_id") or "")
        test_id = str(r.get("test_id") or "")
        if not (m and tid and test_id):
            continue
        # Strictly public clue-match score (no labels, no repo names, no task IDs!)
        s = (
            float(r.get("symbol_clue_hits") or 0.0) * 2.0
            + float(r.get("direct_symbol_hits") or 0.0) * 1.5
            + float(r.get("path_overlap_ratio") or 0.0) * 1.0
            + float(r.get("token_jaccard") or 0.0) * 1.0
        )
        scores[(m, tid, test_id)] = s
    return scores


def run_t9c_question_policy_ablation(
    *,
    selected_candidates_jsonl: Path,
    t9a_comparisons_jsonl: Path,
    t9a_heuristics_jsonl: Path,
    fact_refs_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    public_output_dir: Path,
    public_features_jsonl: Path | None = None,
    source_index_cache_dir: Path | None = None,
    host_output_dir: Path | None = None,
    train_labels_path: Path | None = None,
    t7c_oof_csv: Path | None = None,
    ranker: str = "B0",
    primary_k: int = 8,
    robustness_ks: tuple[int, ...] = (6, 12),
    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
    base_s_max_bytes: int = DEFAULT_BASE_S_MAX_BYTES,
    workers: int = 1,
) -> dict[str, Any]:
    """Run T9c single-factor question-selection ablation (`Q0/Q1/Q2/Q3`) + `k=6/12` robustness + equal-budget S check."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    all_ks = tuple(sorted({primary_k, *robustness_ks}))
    sel_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in all_ks and int(r["max_bytes"]) == total_max_bytes:
                sel_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    cmp_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_comparisons_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in all_ks:
                cmp_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    heur_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_heuristics_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in all_ks:
                heur_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    refs_by_id: dict[str, dict[str, Any]] = {}
    for ln in fact_refs_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            refs_by_id[str(r["ref_id"])] = r

    pub_scores_map = _load_public_cand_scores(public_features_jsonl)

    # Load stage1 seals and extract base `S` typed relations in parallel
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
            disp_by_k = {
                kv: list(sel_by_mtk[(m, tid, kv)]["displayed_candidate_ids"])
                for kv in all_ks
                if (m, tid, kv) in sel_by_mtk
            }
            if disp_by_k:
                jobs.append((
                    m, tid, tgt_meta_by_tid[tid], list(seal.get("canonical_p0") or []), disp_by_k,
                    str(source_index_cache_dir) if source_index_cache_dir is not None else "",
                ))

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            base_rel_results = list(pool.map(_render_task_base_relations_worker, jobs))
    else:
        base_rel_results = [_render_task_base_relations_worker(j) for j in jobs]

    base_rels_by_mtk: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for m, tid, rbk in base_rel_results:
        for kv, rels in rbk.items():
            base_rels_by_mtk[(m, tid, kv)] = rels

    # Render policies: Q0/Q1/Q2/Q3 on primary_k, plus Q0 on robustness_ks
    results_by_pol_mtk: dict[tuple[str, str, str, int], Any] = {}
    upstream_dir_cnt_by_pol_mtk: dict[tuple[str, str, str, int], int] = {}
    shared_prefix_errors = 0
    total_audit_errors = 0

    for (m, tid, kv) in sorted(sel_by_mtk.keys()):
        sel = sel_by_mtk[(m, tid, kv)]
        cmp_b = cmp_by_mtk[(m, tid, kv)]
        heur_b_capped = heur_by_mtk[(m, tid, kv)]
        base_rels = base_rels_by_mtk.get((m, tid, kv)) or []
        disp_ids = list(sel["displayed_candidate_ids"])
        p0_set = set((seals_by_m[m].get(tid) or {}).get("canonical_p0") or [])
        p0_idx = {i for i, cid in enumerate(disp_ids, start=1) if cid in p0_set}
        c_scores = {
            i: pub_scores_map.get((m, tid, cid), 1.0 / max(1, i))
            for i, cid in enumerate(disp_ids, start=1)
        }

        active_specs = POLICY_SPECS if kv == primary_k else (POLICY_SPECS[0],)
        heur_b_uncapped: dict[str, Any] | None = None
        ref_arm_sha: dict[str, str] | None = None

        for pol_label, pol_id, max_q, max_d in active_specs:
            if max_d is None:
                if heur_b_uncapped is None:
                    heur_b_uncapped = build_testing_heuristics(
                        comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id, max_directives=None
                    )
                heur_use = heur_b_uncapped
            else:
                heur_use = heur_b_capped

            res = render_five_arm_evidence_blocks(
                model=m,
                task_id=tid,
                ranker=ranker,
                k=kv,
                locations=list(sel["locations"]),
                base_relations=base_rels,
                comparison_bundle=cmp_b,
                heuristics_bundle=heur_use,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=total_max_bytes,
                base_s_max_bytes=base_s_max_bytes,
                max_questions=max_q,
                question_policy=pol_id,
                public_cand_scores=c_scores,
                p0_candidate_indices=p0_idx,
            )
            total_audit_errors += len(res.audit_errors)
            results_by_pol_mtk[(pol_label, m, tid, kv)] = res
            upstream_dir_cnt_by_pol_mtk[(pol_label, m, tid, kv)] = len(heur_use.get("directives") or [])

            # Enforce strict byte-for-byte identity of R/L/S/S+Repo across Q0/Q1/Q2/Q3!
            if ref_arm_sha is None:
                ref_arm_sha = {a: res.arm_sha256[a] for a in ("R", "L", "S", "S+Repo")}
            else:
                for a in ("R", "L", "S", "S+Repo"):
                    if res.arm_sha256[a] != ref_arm_sha[a]:
                        shared_prefix_errors += 1

    # Write per-policy manifests & arms-text for primary_k (Q0..Q3)
    manifest_shas: dict[str, str] = {}
    for pol_label, _, _, _ in POLICY_SPECS:
        m_path = public_output_dir / f"prompt-manifest-{pol_label.lower()}.jsonl"
        t_path = public_output_dir / f"arms-text-{pol_label.lower()}.jsonl"
        with m_path.open("w", encoding="utf-8") as fm, t_path.open("w", encoding="utf-8") as ft:
            for (m, tid, kv) in sorted(sel_by_mtk.keys()):
                if kv != primary_k:
                    continue
                sel = sel_by_mtk[(m, tid, kv)]
                res = results_by_pol_mtk[(pol_label, m, tid, kv)]
                fm.write(json.dumps({
                    "renderer_version": CONSTRAINT_RENDERER_VERSION,
                    "policy": pol_label,
                    "question_policy": res.question_policy,
                    "model": m,
                    "task_id": tid,
                    "ranker": ranker,
                    "k": kv,
                    "max_bytes": total_max_bytes,
                    "base_s_max_bytes": base_s_max_bytes,
                    "base_sha": sel["base_sha"],
                    "locations_sha256": res.locations_sha256,
                    "base_relations_sha256": res.base_relations_sha256,
                    "displayed_candidate_ids": list(sel["displayed_candidate_ids"]),
                    "arm_bytes": res.arm_bytes,
                    "arm_sha256": res.arm_sha256,
                    "section_offsets": res.section_offsets,
                    "rendered_repo_facts": res.rendered_repo_facts,
                    "rendered_cs_questions": res.rendered_cs_questions,
                    "available_cs_questions_count": res.available_cs_questions_count,
                    "omitted_cs_by_count_cap": res.omitted_cs_by_count_cap,
                    "omitted_cs_by_budget": res.omitted_cs_by_budget,
                    "audit_errors": res.audit_errors,
                }, ensure_ascii=False) + "\n")
                ft.write(json.dumps({
                    "policy": pol_label,
                    "model": m,
                    "task_id": tid,
                    "ranker": ranker,
                    "k": kv,
                    "locations_sha256": res.locations_sha256,
                    "arm_texts": res.arm_texts,
                }, ensure_ascii=False) + "\n")
        manifest_shas[pol_label] = sha256_file(m_path)

    # 1. Public `question-funnel.csv`
    funnel_rows: list[dict[str, Any]] = []
    for kv in all_ks:
        pols = [p[0] for p in POLICY_SPECS] if kv == primary_k else ["Q0"]
        for m in models:
            for pol_label in pols:
                tids = sorted(tid for (mm, tid, kk) in sel_by_mtk if mm == m and kk == kv)
                up_dirs = avail_q = rend_q = om_cap = om_bud = cs_tasks = gt2_avail = 0
                cs_bytes_sum = cs_bytes_max = late_q = 0
                for tid in tids:
                    res = results_by_pol_mtk[(pol_label, m, tid, kv)]
                    up_dirs += upstream_dir_cnt_by_pol_mtk[(pol_label, m, tid, kv)]
                    avail_q += res.available_cs_questions_count
                    rend_q += len(res.rendered_cs_questions)
                    om_cap += res.omitted_cs_by_count_cap
                    om_bud += res.omitted_cs_by_budget
                    d_b = res.arm_bytes["S+Repo+CS"] - res.arm_bytes["S+Repo"]
                    cs_bytes_sum += d_b
                    cs_bytes_max = max(cs_bytes_max, d_b)
                    if d_b > 0:
                        cs_tasks += 1
                    if res.available_cs_questions_count > 2:
                        gt2_avail += 1
                    for q in res.rendered_cs_questions:
                        if any(int(c) >= 5 for c in q["candidate_indices"]):
                            late_q += 1
                funnel_rows.append({
                    "model": m,
                    "ranker": ranker,
                    "k": kv,
                    "policy": pol_label,
                    "tasks": len(tids),
                    "upstream_directives": up_dirs,
                    "available_questions": avail_q,
                    "rendered_questions": rend_q,
                    "omitted_by_count_cap": om_cap,
                    "omitted_by_budget": om_bud,
                    "tasks_with_cs_delta": cs_tasks,
                    "tasks_with_gt2_available": gt2_avail,
                    "late_cand_ge5_questions": late_q,
                    "mean_cs_delta_bytes": round(cs_bytes_sum / max(1, len(tids)), 2),
                    "max_cs_delta_bytes": cs_bytes_max,
                })

    funnel_csv = public_output_dir / "question-funnel.csv"
    with funnel_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(funnel_rows[0].keys()))
        w.writeheader()
        w.writerows(funnel_rows)

    # 2. Public `prompt-migration.csv` (Q1/Q2/Q3 vs Q0 and Q3 vs Q2 on primary_k)
    mig_rows: list[dict[str, Any]] = []
    for (m, tid, kv) in sorted(sel_by_mtk.keys()):
        if kv != primary_k:
            continue
        r0 = results_by_pol_mtk[("Q0", m, tid, kv)]
        r2 = results_by_pol_mtk[("Q2", m, tid, kv)]
        for base_pol, cmp_pol, rb, rc in (
            ("Q0", "Q1", r0, results_by_pol_mtk[("Q1", m, tid, kv)]),
            ("Q0", "Q2", r0, r2),
            ("Q0", "Q3", r0, results_by_pol_mtk[("Q3", m, tid, kv)]),
            ("Q2", "Q3", r2, results_by_pol_mtk[("Q3", m, tid, kv)]),
        ):
            b_dids = [q["directive_id"] for q in rb.rendered_cs_questions]
            c_dids = [q["directive_id"] for q in rc.rendered_cs_questions]
            if b_dids == c_dids and rb.arm_sha256["S+Repo+CS"] == rc.arm_sha256["S+Repo+CS"]:
                continue
            b_cands = sorted({c for q in rb.rendered_cs_questions for c in q["candidate_indices"]})
            c_cands = sorted({c for q in rc.rendered_cs_questions for c in q["candidate_indices"]})
            mig_rows.append({
                "model": m,
                "task_id": tid,
                "k": kv,
                "base_policy": base_pol,
                "target_policy": cmp_pol,
                "base_q_count": len(rb.rendered_cs_questions),
                "target_q_count": len(rc.rendered_cs_questions),
                "cs_bytes_delta": (rc.arm_bytes["S+Repo+CS"] - rc.arm_bytes["S+Repo"]) - (rb.arm_bytes["S+Repo+CS"] - rb.arm_bytes["S+Repo"]),
                "base_candidates": ",".join(str(x) for x in b_cands),
                "target_candidates": ",".join(str(x) for x in c_cands),
                "added_late_cand_ge5": any(c >= 5 and c not in b_cands for c in c_cands),
            })

    mig_csv = public_output_dir / "prompt-migration.csv"
    with mig_csv.open("w", encoding="utf-8", newline="") as fh:
        fieldnames = ["model", "task_id", "k", "base_policy", "target_policy", "base_q_count", "target_q_count", "cs_bytes_delta", "base_candidates", "target_candidates", "added_late_cand_ge5"]
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(mig_rows)

    # 3. Equal-budget replacement comparison: `full 8 KiB S` (`base_s_max_bytes=8192`) vs `reserved 5 KiB S` (`base_s_max_bytes=5120`)
    eq_rows: list[dict[str, Any]] = []
    for m in models:
        tids = sorted(tid for (mm, tid, kk) in sel_by_mtk if mm == m and kk == primary_k)
        evicted_rels_total = tasks_with_evicted_rels = 0
        full_s_bytes_sum = res_s_bytes_sum = repo_facts_sum = cs_q_sum = 0
        for tid in tids:
            sel = sel_by_mtk[(m, tid, primary_k)]
            cmp_b = cmp_by_mtk[(m, tid, primary_k)]
            heur_b = heur_by_mtk[(m, tid, primary_k)]
            base_rels = base_rels_by_mtk.get((m, tid, primary_k)) or []
            r_res = results_by_pol_mtk[("Q0", m, tid, primary_k)]
            r_full = render_five_arm_evidence_blocks(
                model=m, task_id=tid, ranker=ranker, k=primary_k,
                locations=list(sel["locations"]), base_relations=base_rels,
                comparison_bundle=cmp_b, heuristics_bundle=heur_b, fact_refs_by_id=refs_by_id,
                total_max_bytes=total_max_bytes, base_s_max_bytes=total_max_bytes, max_questions=2,
            )
            full_s_bytes_sum += r_full.arm_bytes["S"]
            res_s_bytes_sum += r_res.arm_bytes["S"]
            repo_facts_sum += len(r_res.rendered_repo_facts)
            cs_q_sum += len(r_res.rendered_cs_questions)
            if r_full.arm_bytes["S"] > r_res.arm_bytes["S"]:
                tasks_with_evicted_rels += 1
                # Count evicted relations by parsing JSON blocks
                full_j = json.loads(r_full.arm_texts["S"].split("```json\n", 1)[1].rsplit("\n```", 1)[0])
                res_j = json.loads(r_res.arm_texts["S"].split("```json\n", 1)[1].rsplit("\n```", 1)[0])
                evicted_rels_total += len(full_j.get("relations") or []) - len(res_j.get("relations") or [])
        eq_rows.append({
            "model": m,
            "ranker": ranker,
            "k": primary_k,
            "tasks": len(tids),
            "tasks_with_evicted_base_relations": tasks_with_evicted_rels,
            "evicted_base_relations_total": evicted_rels_total,
            "mean_full_8k_s_bytes": round(full_s_bytes_sum / max(1, len(tids)), 2),
            "mean_reserved_5k_s_bytes": round(res_s_bytes_sum / max(1, len(tids)), 2),
            "mean_headroom_freed_bytes": round((full_s_bytes_sum - res_s_bytes_sum) / max(1, len(tids)), 2),
            "gained_repo_facts_total": repo_facts_sum,
            "gained_cs_questions_total": cs_q_sum,
        })

    eq_csv = public_output_dir / "equal-budget-replacement.csv"
    with eq_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(eq_rows[0].keys()))
        w.writeheader()
        w.writerows(eq_rows)

    # 4. Host-only `question-policy-ablation.csv`
    ablation_rows: list[dict[str, Any]] = []
    if host_output_dir is not None and train_labels_path is not None:
        raw_lbl = read_json(train_labels_path)
        all_labels = raw_lbl.get("labels", raw_lbl)
        c2_trig_by_mt: dict[tuple[str, str], bool] = {}
        if t7c_oof_csv is not None and t7c_oof_csv.is_file():
            with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    if row["group"] == "C2" and int(row["k"]) == primary_k and row["budget"] == "b40":
                        c2_trig_by_mt[(row["model"], row["task_id"])] = (row["triggered"] == "True")

        for kv in all_ks:
            pols = [p[0] for p in POLICY_SPECS] if kv == primary_k else ["Q0"]
            slices = ("all_tasks", "c2_b40_subset") if kv == primary_k else ("all_tasks",)
            for m in models:
                # Fixed positive-task denominator per model (all sealed pos tasks in train_pos157)
                tids_all = sorted(tid for (mm, tid, kk) in sel_by_mtk if mm == m and kk == kv)
                pos_denom = sum(
                    1 for tid in tids_all
                    if splits_by_m[m].get(tid) == "train_pos157"
                    and bool((all_labels.get(tid) or {}).get("gold_testcases") if isinstance(all_labels.get(tid), dict) else all_labels.get(tid))
                )
                for sl_name in slices:
                    for pol_label in pols:
                        tasks_in_slice = 0
                        cs_delta_tasks = 0
                        gt2_avail = 0
                        rend_qs = om_cap = om_bud = late_qs = 0
                        cs_bytes_sum = 0
                        fn_c = fp_c = tp_c = distr_c = 0
                        fn_prs: set[str] = set()
                        fp_prs: set[str] = set()
                        exact_delta = neg_empty_delta = 0
                        f1_gain_sum = 0.0

                        for tid in tids_all:
                            if sl_name == "c2_b40_subset" and not c2_trig_by_mt.get((m, tid), False):
                                continue
                            tasks_in_slice += 1
                            sel = sel_by_mtk[(m, tid, kv)]
                            res = results_by_pol_mtk[(pol_label, m, tid, kv)]
                            disp_ids = list(sel["displayed_candidate_ids"])
                            idx_to_id = {i: cid for i, cid in enumerate(disp_ids, start=1)}
                            p0_set = set((seals_by_m[m].get(tid) or {}).get("canonical_p0") or [])

                            d_b = res.arm_bytes["S+Repo+CS"] - res.arm_bytes["S+Repo"]
                            cs_bytes_sum += d_b
                            has_delta = d_b > 0
                            cs_delta_tasks += int(has_delta)
                            gt2_avail += int(res.available_cs_questions_count > 2)
                            rend_qs += len(res.rendered_cs_questions)
                            om_cap += res.omitted_cs_by_count_cap
                            om_bud += res.omitted_cs_by_budget
                            q_cands = {idx_to_id[c] for q in res.rendered_cs_questions for c in q["candidate_indices"] if c in idx_to_id}
                            late_qs += sum(1 for q in res.rendered_cs_questions if any(int(c) >= 5 for c in q["candidate_indices"]))

                            sname = splits_by_m[m].get(tid, "")
                            if sname == "train_neg40":
                                if len(p0_set) == 0 and has_delta:
                                    neg_empty_delta += 1
                                continue
                            lv = all_labels.get(tid)
                            g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                            if not g_set:
                                continue
                            if p0_set == g_set and has_delta:
                                exact_delta += 1

                            fn_hit = (g_set - p0_set) & q_cands
                            fp_hit = (p0_set - g_set) & q_cands
                            tp_hit = (p0_set & g_set) & q_cands
                            d_hit = q_cands - (p0_set | g_set)
                            fn_c += len(fn_hit)
                            fp_c += len(fp_hit)
                            tp_c += len(tp_hit)
                            distr_c += len(d_hit)
                            if fn_hit:
                                fn_prs.add(tid)
                            if fp_hit:
                                fp_prs.add(tid)
                            if fn_hit or fp_hit:
                                pred_ideal = (p0_set | fn_hit) - fp_hit
                                f1_gain_sum += _f1(pred_ideal, g_set) - _f1(p0_set, g_set)

                        ablation_rows.append({
                            "model": m,
                            "ranker": ranker,
                            "k": kv,
                            "slice": sl_name,
                            "policy": pol_label,
                            "tasks_in_slice": tasks_in_slice,
                            "tasks_with_cs_delta": cs_delta_tasks,
                            "tasks_with_gt2_available": gt2_avail,
                            "rendered_questions": rend_qs,
                            "omitted_by_count_cap": om_cap,
                            "omitted_by_budget": om_bud,
                            "late_cand_ge5_questions": late_qs,
                            "mean_cs_delta_bytes": round(cs_bytes_sum / max(1, tasks_in_slice), 2),
                            "cs_fn_covered": fn_c,
                            "cs_fn_prs": len(fn_prs),
                            "cs_fp_covered": fp_c,
                            "cs_fp_prs": len(fp_prs),
                            "cs_tp_covered": tp_c,
                            "cs_distractors_covered": distr_c,
                            "exact_match_with_cs_delta": exact_delta,
                            "neg40_empty_with_cs_delta": neg_empty_delta,
                            "pos_denom": pos_denom,
                            "theoretical_macro_f1_gain_pp": round(100.0 * f1_gain_sum / max(1, pos_denom), 4),
                        })

        abl_csv = host_output_dir / "question-policy-ablation.csv"
        with abl_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(ablation_rows[0].keys()))
            w.writeheader()
            w.writerows(ablation_rows)

    summary = {
        "schema": "v515-t9c-ablation-summary-v1",
        "renderer_version": CONSTRAINT_RENDERER_VERSION,
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "primary_k": primary_k,
        "robustness_ks": list(robustness_ks),
        "total_audit_errors": total_audit_errors,
        "shared_prefix_errors": shared_prefix_errors,
        "manifest_sha256_by_policy": manifest_shas,
        "question_funnel_sha256": sha256_file(funnel_csv),
        "prompt_migration_sha256": sha256_file(mig_csv),
        "equal_budget_replacement_sha256": sha256_file(eq_csv),
        "host_ablation_rows": len(ablation_rows),
        "passed": total_audit_errors == 0 and shared_prefix_errors == 0,
    }
    write_json(public_output_dir / "t9c-ablation-summary.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T9c single-factor question-selection policy ablation")
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--t9a-comparisons", type=Path, required=True)
    parser.add_argument("--t9a-heuristics", type=Path, required=True)
    parser.add_argument("--fact-refs", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--public-features", type=Path, default=None)
    parser.add_argument("--source-index-cache", type=Path, default=None)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--t7c-oof-csv", type=Path, default=None)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    res = run_t9c_question_policy_ablation(
        selected_candidates_jsonl=args.selected_candidates,
        t9a_comparisons_jsonl=args.t9a_comparisons,
        t9a_heuristics_jsonl=args.t9a_heuristics,
        fact_refs_jsonl=args.fact_refs,
        stage1_root=args.stage1_root,
        models=args.models,
        public_output_dir=args.public_output_dir,
        public_features_jsonl=args.public_features,
        source_index_cache_dir=args.source_index_cache,
        host_output_dir=args.host_output_dir,
        train_labels_path=args.train_labels,
        t7c_oof_csv=args.t7c_oof_csv,
        workers=max(1, int(args.workers)),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
