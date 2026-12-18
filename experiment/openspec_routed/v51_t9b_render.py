"""v5.1.5 T9b: Five-arm (`R / L / S / S+Repo / S+Repo+CS`) offline prompt renderer & delivery manifest builder.

Strict invariants:
1. Consumes ONLY T9a.2 verified v2 public artifacts (`t9a-comparisons.jsonl`, `t9a-heuristics.jsonl`),
   T8 `fact-refs.jsonl`, T6b `selected-candidates.jsonl`, and read-only base workspaces.
2. Renders ALL 1,179 sealed task configs across `B0` `8 KiB` `k in (6, 8, 12)` without C2 pre-filtering!
3. Guarantees exact shared byte-prefixes:
   - `L / S / S+Repo / S+Repo+CS` share IDENTICAL `locations_sha256`.
   - `S / S+Repo / S+Repo+CS` share IDENTICAL base `relations` block.
   - `S+Repo` and `S+Repo+CS` share IDENTICAL `Repo` block.
   - Every arm <= `8,192` UTF-8 bytes; zero audit errors.
4. Outputs:
   - Public: `prompt-manifest.jsonl`, `prompt-diff.csv`, `t9b-render-summary.json` (plus optional full arm texts in `arms-text.jsonl` for T9d byte-offset audit!).
   - Host-only: `coverage-after-render.csv` (pre-pack vs post-render vs C2-gated FN/FP/TP & distractors!).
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
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    FIVE_ARMS,
    build_or_load_source_index,
    extract_task_evidence,
    render_five_arm_evidence_blocks,
    render_location_pair,
)


def _render_task_base_relations_worker(args_tuple: tuple[Any, ...]) -> tuple[str, str, dict[int, list[dict[str, Any]]]]:
    """Extract base `S` typed relations per `k in (6, 8, 12)` for one sealed `(model, task_id)`."""
    model, tid, tgt_meta, p0, disp_by_k, cache_dir_str = args_tuple
    tdir = Path(tgt_meta["task_dir"])
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)

    rels_by_k: dict[int, list[dict[str, Any]]] = {}
    for k_val, disp_ids in disp_by_k.items():
        lpair = render_location_pair(
            index=idx,
            bundle=bundle,
            canonical_p0=p0,
            max_groups=max(k_val, len(disp_ids)),
            max_bytes=DEFAULT_TOTAL_MAX_BYTES,
            ordered_candidate_ids=disp_ids,
        )
        rels_by_k[int(k_val)] = list(lpair.relations)
    return model, tid, rels_by_k


def _build_question_migration_v3(
    *,
    previous_manifest_jsonl: Path,
    new_manifest_by_key: dict[tuple[str, str, str, int], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Bidirectional 1-to-1 question migration between `previous_manifest_jsonl` and new manifest.

    Guarantees exact accounting invariants:
      - `old_total == matched + removed`
      - `new_total == matched + added`
    Separately flags: `reordered`, `clause_changed`, `f_labels_changed`, `refs_changed`,
    `body_changed`, `fact_bytes_changed`.
    """
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)
    old_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    for ln in previous_manifest_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            m = json.loads(ln)
            old_by_key[(str(m["model"]), str(m["task_id"]), str(m["ranker"]), int(m["k"]))] = m

    def _fact_bytes(man: dict[str, Any], f_labels: list[str]) -> bytes:
        f_map = {str(e["f_label"]): str(e.get("rendered_line") or "") for e in (man.get("rendered_repo_facts") or [])}
        return "\n".join(f_map.get(fl, "") for fl in f_labels).encode("utf-8")

    all_keys = sorted(set(old_by_key.keys()) | set(new_manifest_by_key.keys()))
    for key in all_keys:
        old_m = old_by_key.get(key) or {}
        new_m = new_manifest_by_key.get(key) or {}
        old_qs = list(old_m.get("rendered_cs_questions") or [])
        new_qs = list(new_m.get("rendered_cs_questions") or [])
        counts["old_total"] += len(old_qs)
        counts["new_total"] += len(new_qs)

        used_new: set[int] = set()
        matched_pairs: list[tuple[int, int]] = []
        used_old: set[int] = set()

        # Pass 1: exact (candidate_indices, clause_id) 1-to-1 match
        for oi, oq in enumerate(old_qs):
            oc = tuple(int(x) for x in oq["candidate_indices"])
            ocl = str(oq["clause_id"])
            for ni, nq in enumerate(new_qs):
                if ni in used_new:
                    continue
                nc = tuple(int(x) for x in nq["candidate_indices"])
                if nc == oc and str(nq["clause_id"]) == ocl:
                    used_old.add(oi)
                    used_new.add(ni)
                    matched_pairs.append((oi, ni))
                    break

        # Pass 2: same candidate_indices + compatible clause rewrite 1-to-1 match
        for oi, oq in enumerate(old_qs):
            if oi in used_old:
                continue
            oc = tuple(int(x) for x in oq["candidate_indices"])
            ocl = str(oq["clause_id"])
            for ni, nq in enumerate(new_qs):
                if ni in used_new:
                    continue
                nc = tuple(int(x) for x in nq["candidate_indices"])
                ncl = str(nq["clause_id"])
                compat = (
                    ocl == "CLAUSE_CHECK_MULTI_CASE_COVERAGE"
                    and ncl in ("CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE", "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE")
                )
                if nc == oc and compat:
                    used_old.add(oi)
                    used_new.add(ni)
                    matched_pairs.append((oi, ni))
                    break

        for oi, ni in matched_pairs:
            oq, nq = old_qs[oi], new_qs[ni]
            old_fls = list(oq.get("f_labels") or [])
            new_fls = list(nq.get("f_labels") or [])
            old_refs = list(oq.get("necessary_ref_ids") or oq.get("ref_ids") or [])
            new_refs = list(nq.get("necessary_ref_ids") or nq.get("ref_ids") or [])
            reordered = str(oq.get("q_label") or "") != str(nq.get("q_label") or "")
            clause_changed = str(oq["clause_id"]) != str(nq["clause_id"])
            f_labels_changed = old_fls != new_fls
            refs_changed = old_refs != new_refs
            body_changed = str(oq.get("body") or "") != str(nq.get("body") or "")
            fact_bytes_changed = _fact_bytes(old_m, old_fls) != _fact_bytes(new_m, new_fls)

            counts["matched"] += 1
            counts["reordered"] += int(reordered)
            counts["clause_changed"] += int(clause_changed)
            counts["f_labels_changed"] += int(f_labels_changed)
            counts["refs_changed"] += int(refs_changed)
            counts["body_changed"] += int(body_changed)
            counts["fact_bytes_changed"] += int(fact_bytes_changed)

            rows.append({
                "model": key[0],
                "task_id": key[1],
                "ranker": key[2],
                "k": key[3],
                "status": "matched",
                "old_q_label": str(oq.get("q_label") or ""),
                "new_q_label": str(nq.get("q_label") or ""),
                "candidate_indices": ",".join(str(x) for x in oq["candidate_indices"]),
                "old_clause_id": str(oq["clause_id"]),
                "new_clause_id": str(nq["clause_id"]),
                "old_f_labels": ",".join(old_fls),
                "new_f_labels": ",".join(new_fls),
                "reordered": reordered,
                "clause_changed": clause_changed,
                "f_labels_changed": f_labels_changed,
                "refs_changed": refs_changed,
                "body_changed": body_changed,
                "fact_bytes_changed": fact_bytes_changed,
            })

        for oi, oq in enumerate(old_qs):
            if oi in used_old:
                continue
            counts["removed"] += 1
            rows.append({
                "model": key[0],
                "task_id": key[1],
                "ranker": key[2],
                "k": key[3],
                "status": "removed",
                "old_q_label": str(oq.get("q_label") or ""),
                "new_q_label": "",
                "candidate_indices": ",".join(str(x) for x in oq["candidate_indices"]),
                "old_clause_id": str(oq["clause_id"]),
                "new_clause_id": "",
                "old_f_labels": ",".join(oq.get("f_labels") or []),
                "new_f_labels": "",
                "reordered": False,
                "clause_changed": False,
                "f_labels_changed": False,
                "refs_changed": False,
                "body_changed": False,
                "fact_bytes_changed": False,
            })

        for ni, nq in enumerate(new_qs):
            if ni in used_new:
                continue
            counts["added"] += 1
            rows.append({
                "model": key[0],
                "task_id": key[1],
                "ranker": key[2],
                "k": key[3],
                "status": "added",
                "old_q_label": "",
                "new_q_label": str(nq.get("q_label") or ""),
                "candidate_indices": ",".join(str(x) for x in nq["candidate_indices"]),
                "old_clause_id": "",
                "new_clause_id": str(nq["clause_id"]),
                "old_f_labels": "",
                "new_f_labels": ",".join(nq.get("f_labels") or []),
                "reordered": False,
                "clause_changed": False,
                "f_labels_changed": False,
                "refs_changed": False,
                "body_changed": False,
                "fact_bytes_changed": False,
            })

    assert counts["old_total"] == counts["matched"] + counts["removed"], "old_total != matched + removed"
    assert counts["new_total"] == counts["matched"] + counts["added"], "new_total != matched + added"
    return rows, dict(counts)


def _resolve_previous_span_review(
    *,
    previous_span_review_csv: Path,
    migration_rows: list[dict[str, Any]],
    span_audit_by_mtkq: dict[tuple[str, str, int, str], dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Mark every row of `v515-t9b1-span-review.csv` as `fixed`, `rewritten`, or `omitted`."""
    mig_by_old_key: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    for mr in migration_rows:
        if mr["status"] in ("matched", "removed") and mr["old_q_label"]:
            mig_by_old_key[(str(mr["model"]), str(mr["task_id"]), int(mr["k"]), str(mr["old_q_label"]))] = mr

    out_rows: list[dict[str, Any]] = []
    counts: dict[str, int] = defaultdict(int)
    with previous_span_review_csv.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            m, tid, kv, oql = row["model"], row["task_id"], int(row["k"]), row["q_label"]
            mr = mig_by_old_key.get((m, tid, kv, oql))
            if mr is None or mr["status"] == "removed":
                resolution = "omitted"
                new_ql = ""
                new_fls = ""
                new_passed = True
            else:
                new_ql = str(mr["new_q_label"])
                new_fls = str(mr["new_f_labels"])
                aud = span_audit_by_mtkq.get((m, tid, kv, new_ql)) or {}
                new_passed = bool(aud.get("passed", False))
                if not new_passed:
                    resolution = "still_failing"
                elif mr["clause_changed"] or mr["body_changed"]:
                    resolution = "rewritten"
                else:
                    resolution = "fixed"
            counts[resolution] += 1
            out_rows.append({
                "model": m,
                "task_id": tid,
                "k": kv,
                "old_q_label": oql,
                "old_clause_id": row["clause_id"],
                "old_f_labels": row["f_labels"],
                "new_q_label": new_ql,
                "new_f_labels": new_fls,
                "resolution": resolution,
                "new_visible_span_audit_passed": new_passed,
            })
    return out_rows, dict(counts)


def run_t9b_five_arm_render(
    *,
    selected_candidates_jsonl: Path,
    t9a_comparisons_jsonl: Path,
    t9a_heuristics_jsonl: Path,
    fact_refs_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    public_output_dir: Path,
    source_index_cache_dir: Path | None = None,
    previous_manifest_jsonl: Path | None = None,
    previous_span_review_csv: Path | None = None,
    host_output_dir: Path | None = None,
    train_labels_path: Path | None = None,
    t7c_oof_csv: Path | None = None,
    ranker: str = "B0",
    widths_k: tuple[int, ...] = (6, 8, 12),
    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
    base_s_max_bytes: int = DEFAULT_BASE_S_MAX_BYTES,
    max_questions: int = DEFAULT_MAX_QUESTIONS,
    workers: int = 1,
) -> dict[str, Any]:
    """Render all 5 arms (`R / L / S / S+Repo / S+Repo+CS`) across `B0 k=6/8/12` and write manifest + diff + host coverage."""
    public_output_dir.mkdir(parents=True, exist_ok=True)
    if host_output_dir is not None:
        host_output_dir.mkdir(parents=True, exist_ok=True)

    # Load selected-candidates (8 KiB)
    sel_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        if str(r["ranker"]) == ranker and int(r["k"]) in widths_k and int(r["max_bytes"]) == total_max_bytes:
            sel_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    # Load T9a.2 v2 comparisons & heuristics
    cmp_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_comparisons_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in widths_k:
                cmp_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    heur_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_heuristics_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in widths_k:
                heur_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    refs_by_id: dict[str, dict[str, Any]] = {}
    for ln in fact_refs_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            refs_by_id[str(r["ref_id"])] = r

    # Extract base `S` typed relations in parallel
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
                for kv in widths_k
                if (m, tid, kv) in sel_by_mtk
            }
            if not disp_by_k:
                continue
            jobs.append((
                m,
                tid,
                tgt_meta_by_tid[tid],
                list(seal.get("canonical_p0") or []),
                disp_by_k,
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

    manifest_path = public_output_dir / "prompt-manifest.jsonl"
    arms_text_path = public_output_dir / "arms-text.jsonl"
    diff_rows: list[dict[str, Any]] = []
    span_audit_rows: list[dict[str, Any]] = []
    span_audit_by_mtkq: dict[tuple[str, str, int, str], dict[str, Any]] = {}
    rendered_by_mk: dict[tuple[str, int], list[tuple[dict[str, Any], dict[str, Any], dict[str, Any], Any]]] = defaultdict(list)
    new_manifest_by_key: dict[tuple[str, str, str, int], dict[str, Any]] = {}
    total_audit_errors = 0
    total_missing_necessary_span_errors = 0
    total_wrong_side_pairing_errors = 0
    total_oob_candidate_errors = 0
    total_cross_file_path_missing_errors = 0
    stats_by_mk: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))

    with manifest_path.open("w", encoding="utf-8") as fm, arms_text_path.open("w", encoding="utf-8") as ft:
        for (m, tid, kv) in sorted(sel_by_mtk.keys()):
            sel = sel_by_mtk[(m, tid, kv)]
            cmp_b = cmp_by_mtk[(m, tid, kv)]
            heur_b = heur_by_mtk[(m, tid, kv)]
            base_rels = base_rels_by_mtk.get((m, tid, kv)) or []

            res = render_five_arm_evidence_blocks(
                model=m,
                task_id=tid,
                ranker=ranker,
                k=kv,
                locations=list(sel["locations"]),
                base_relations=base_rels,
                comparison_bundle=cmp_b,
                heuristics_bundle=heur_b,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=total_max_bytes,
                base_s_max_bytes=base_s_max_bytes,
                max_questions=max_questions,
            )
            if res.locations_sha256 != sel["locations_sha256"]:
                res.audit_errors.append("locations_sha256_mismatch_with_t6b")
            total_audit_errors += len(res.audit_errors)
            vis_a = res.visible_span_audit or {}
            total_missing_necessary_span_errors += int(vis_a.get("missing_necessary_span_errors") or 0)
            total_wrong_side_pairing_errors += int(vis_a.get("wrong_side_pairing_errors") or 0)
            total_oob_candidate_errors += int(vis_a.get("oob_candidate_errors") or 0)
            total_cross_file_path_missing_errors += int(vis_a.get("cross_file_path_missing_errors") or 0)
            for pqa in vis_a.get("per_question_audit") or []:
                srow = {"model": m, "task_id": tid, "ranker": ranker, "k": kv, **pqa}
                span_audit_rows.append(srow)
                span_audit_by_mtkq[(m, tid, kv, str(pqa["q_label"]))] = srow

            man_rec = {
                "renderer_version": CONSTRAINT_RENDERER_VERSION,
                "model": m,
                "task_id": tid,
                "ranker": ranker,
                "k": kv,
                "max_bytes": total_max_bytes,
                "base_s_max_bytes": base_s_max_bytes,
                "base_sha": sel["base_sha"],
                "tree_sha256": sel["tree_sha256"],
                "task_md_sha256": sel["task_md_sha256"],
                "p0_sha256": sel["p0_sha256"],
                "locations_sha256": res.locations_sha256,
                "base_relations_sha256": res.base_relations_sha256,
                "displayed_candidate_ids": list(sel["displayed_candidate_ids"]),
                "arm_bytes": res.arm_bytes,
                "arm_sha256": res.arm_sha256,
                "section_offsets": res.section_offsets,
                "rendered_repo_facts": res.rendered_repo_facts,
                "rendered_cs_questions": res.rendered_cs_questions,
                "available_cs_questions_count": res.available_cs_questions_count,
                "omitted_repo_facts_count": res.omitted_repo_facts_count,
                "omitted_cs_questions_count": res.omitted_cs_questions_count,
                "omitted_question_reasons": res.omitted_question_reasons,
                "repo_fallback_reason": res.repo_fallback_reason,
                "cs_fallback_reason": res.cs_fallback_reason,
                "audit_errors": res.audit_errors,
            }
            fm.write(json.dumps(man_rec, ensure_ascii=False) + "\n")
            new_manifest_by_key[(m, tid, ranker, kv)] = man_rec
            ft.write(json.dumps({
                "model": m,
                "task_id": tid,
                "ranker": ranker,
                "k": kv,
                "locations_sha256": res.locations_sha256,
                "arm_texts": res.arm_texts,
            }, ensure_ascii=False) + "\n")

            diff_rows.append({
                "model": m,
                "task_id": tid,
                "ranker": ranker,
                "k": kv,
                "r_bytes": res.arm_bytes["R"],
                "l_bytes": res.arm_bytes["L"],
                "s_bytes": res.arm_bytes["S"],
                "s_repo_bytes": res.arm_bytes["S+Repo"],
                "s_repo_cs_bytes": res.arm_bytes["S+Repo+CS"],
                "repo_delta_bytes": res.arm_bytes["S+Repo"] - res.arm_bytes["S"],
                "cs_delta_bytes": res.arm_bytes["S+Repo+CS"] - res.arm_bytes["S+Repo"],
                "repo_facts_rendered": len(res.rendered_repo_facts),
                "repo_facts_omitted": res.omitted_repo_facts_count,
                "cs_questions_rendered": len(res.rendered_cs_questions),
                "cs_questions_available": res.available_cs_questions_count,
                "cs_questions_omitted": res.omitted_cs_questions_count,
                "repo_fallback_reason": res.repo_fallback_reason or "",
                "cs_fallback_reason": res.cs_fallback_reason or "",
                "audit_error_count": len(res.audit_errors),
            })

            sk = f"{m}::{ranker}::k{kv}"
            st = stats_by_mk[sk]
            st["tasks"] += 1
            st["audit_errors"] += len(res.audit_errors)
            st["tasks_with_repo_delta"] += int(res.arm_bytes["S+Repo"] > res.arm_bytes["S"])
            st["tasks_with_cs_delta"] += int(res.arm_bytes["S+Repo+CS"] > res.arm_bytes["S+Repo"])
            st["repo_natural_fallback"] += int(res.repo_fallback_reason == "natural_fallback")
            st["repo_budget_fallback"] += int(res.repo_fallback_reason == "budget_fallback")
            st["cs_natural_fallback"] += int(res.cs_fallback_reason == "natural_fallback")
            st["cs_budget_fallback"] += int(res.cs_fallback_reason == "budget_fallback")
            rendered_by_mk[(m, kv)].append((sel, cmp_b, heur_b, res))

    diff_csv = public_output_dir / "prompt-diff.csv"
    if diff_rows:
        with diff_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(diff_rows[0].keys()))
            w.writeheader()
            w.writerows(diff_rows)

    span_audit_csv = public_output_dir / "span-audit.csv"
    if span_audit_rows:
        with span_audit_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(span_audit_rows[0].keys()))
            w.writeheader()
            w.writerows(span_audit_rows)

    q_mig_counts: dict[str, int] = {}
    mig_rows: list[dict[str, Any]] = []
    old_span_res_counts: dict[str, int] = {}
    if previous_manifest_jsonl is not None and previous_manifest_jsonl.is_file():
        mig_rows, q_mig_counts = _build_question_migration_v3(
            previous_manifest_jsonl=previous_manifest_jsonl,
            new_manifest_by_key=new_manifest_by_key,
        )
        mig_csv = public_output_dir / "question-migration-v3.csv"
        if mig_rows:
            with mig_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(mig_rows[0].keys()))
                w.writeheader()
                w.writerows(mig_rows)

        if previous_span_review_csv is not None and previous_span_review_csv.is_file():
            res_rows, old_span_res_counts = _resolve_previous_span_review(
                previous_span_review_csv=previous_span_review_csv,
                migration_rows=mig_rows,
                span_audit_by_mtkq=span_audit_by_mtkq,
            )
            res_csv = public_output_dir / "old-span-review-resolution.csv"
            if res_rows:
                with res_csv.open("w", encoding="utf-8", newline="") as fh:
                    w = csv.DictWriter(fh, fieldnames=list(res_rows[0].keys()))
                    w.writeheader()
                    w.writerows(res_rows)

    # Strict ref-subset & type-consistency verification across ALL rendered questions
    q_ref_outside_f_errors = 0
    q_wrong_type_errors = 0
    for man_rec in new_manifest_by_key.values():
        f_by_label = {e["f_label"]: e for e in man_rec["rendered_repo_facts"]}
        for q in man_rec["rendered_cs_questions"]:
            req_tpls = set(q.get("required_fact_templates") or ())
            f_refs_union: set[str] = set()
            for fl in q.get("f_labels") or []:
                fe = f_by_label.get(fl)
                if fe is None or (req_tpls and fe["template_id"] not in req_tpls):
                    q_wrong_type_errors += 1
                else:
                    f_refs_union.update(fe.get("displayed_ref_ids") or fe.get("ref_ids") or [])
            if not set(q.get("necessary_ref_ids") or q.get("ref_ids") or []).issubset(f_refs_union):
                q_ref_outside_f_errors += 1

    pub_summary = {
        "schema": "v515-t9b-render-summary-v3",
        "renderer_version": CONSTRAINT_RENDERER_VERSION,
        "rendered_at": now_utc(),
        "live_model_calls_made": 0,
        "prompt_manifest_sha256": sha256_file(manifest_path),
        "arms_text_sha256": sha256_file(arms_text_path),
        "prompt_diff_sha256": sha256_file(diff_csv),
        "span_audit_sha256": sha256_file(span_audit_csv) if span_audit_csv.is_file() else "",
        "total_rendered_configs": len(diff_rows),
        "total_rendered_questions": len(span_audit_rows),
        "total_audit_errors": total_audit_errors,
        "q_ref_outside_f_errors": q_ref_outside_f_errors,
        "q_wrong_type_errors": q_wrong_type_errors,
        "visible_missing_necessary_span_errors": total_missing_necessary_span_errors,
        "visible_wrong_side_pairing_errors": total_wrong_side_pairing_errors,
        "visible_oob_candidate_errors": total_oob_candidate_errors,
        "visible_cross_file_path_missing_errors": total_cross_file_path_missing_errors,
        "question_migration_counts": q_mig_counts,
        "old_span_review_resolution_counts": old_span_res_counts,
        "stats_by_config": {k: dict(v) for k, v in sorted(stats_by_mk.items())},
        "passed": (
            total_audit_errors == 0
            and q_ref_outside_f_errors == 0
            and q_wrong_type_errors == 0
            and total_missing_necessary_span_errors == 0
            and total_wrong_side_pairing_errors == 0
            and total_oob_candidate_errors == 0
            and total_cross_file_path_missing_errors == 0
            and len(diff_rows) > 0
        ),
    }
    write_json(public_output_dir / "t9b-render-summary.json", pub_summary)

    # Host-only coverage-after-render.csv (pre-pack vs post-render vs C2-gated)
    cov_rows: list[dict[str, Any]] = []
    if host_output_dir is not None and train_labels_path is not None:
        raw_lbl = read_json(train_labels_path)
        all_labels = raw_lbl.get("labels", raw_lbl)
        c2_trig_by_mt: dict[tuple[str, str], bool] = {}
        if t7c_oof_csv is not None and t7c_oof_csv.is_file():
            with t7c_oof_csv.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    if row["group"] == "C2" and int(row["k"]) == 8 and row["budget"] == "b40":
                        c2_trig_by_mt[(row["model"], row["task_id"])] = (row["triggered"] == "True")

        old_qs_by_mtk: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
        if previous_manifest_jsonl is not None and previous_manifest_jsonl.is_file():
            for ln in previous_manifest_jsonl.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    om = json.loads(ln)
                    old_qs_by_mtk[(str(om["model"]), str(om["task_id"]), int(om["k"]))] = list(om.get("rendered_cs_questions") or [])

        stage_list = ["pre_pack_all", "post_render_all", "post_render_c2_gated"]
        if old_qs_by_mtk:
            stage_list = ["before_fix_post_render_all", "before_fix_post_render_c2_gated", *stage_list]

        for (m, kv), items in sorted(rendered_by_mk.items()):
            for stage_name in stage_list:
                if stage_name in ("post_render_c2_gated", "before_fix_post_render_c2_gated") and kv != 8:
                    continue
                fn_c = fp_c = tp_c = distr_c = 0
                fn_prs: set[str] = set()
                pos_cnt = neg_empty_delta = exact_delta = 0

                for sel, cmp_b, heur_b, res in items:
                    tid = str(sel["task_id"])
                    sname = splits_by_m[m].get(tid, "")
                    if stage_name in ("post_render_c2_gated", "before_fix_post_render_c2_gated") and not c2_trig_by_mt.get((m, tid), False):
                        continue
                    disp_ids = list(sel["displayed_candidate_ids"])
                    idx_to_id = {i: cid for i, cid in enumerate(disp_ids, start=1)}
                    p0_set = set((seals_by_m[m].get(tid) or {}).get("canonical_p0") or [])

                    if stage_name == "pre_pack_all":
                        q_cands = {idx_to_id[c] for d in (heur_b.get("directives") or []) for c in d["candidate_indices"] if c in idx_to_id}
                        has_delta = len(heur_b.get("directives") or []) > 0
                    elif stage_name.startswith("before_fix_"):
                        oqs = old_qs_by_mtk.get((m, tid, kv)) or []
                        q_cands = {idx_to_id[c] for q in oqs for c in q["candidate_indices"] if c in idx_to_id}
                        has_delta = len(oqs) > 0
                    else:
                        q_cands = {idx_to_id[c] for q in res.rendered_cs_questions for c in q["candidate_indices"] if c in idx_to_id}
                        has_delta = len(res.rendered_cs_questions) > 0

                    if sname == "train_neg40":
                        if len(p0_set) == 0 and has_delta:
                            neg_empty_delta += 1
                        continue
                    lv = all_labels.get(tid)
                    g_set = set(lv["gold_testcases"] if isinstance(lv, dict) else (lv or []))
                    if not g_set:
                        continue
                    pos_cnt += 1
                    if p0_set == g_set and has_delta:
                        exact_delta += 1

                    fn_hit = (g_set - p0_set) & q_cands
                    fp_hit = (p0_set - g_set) & q_cands
                    tp_hit = (p0_set & g_set) & q_cands
                    d_hit = q_cands - (p0_set | g_set)
                    fn_c += len(fn_hit)
                    if fn_hit:
                        fn_prs.add(tid)
                    fp_c += len(fp_hit)
                    tp_c += len(tp_hit)
                    distr_c += len(d_hit)

                cov_rows.append({
                    "model": m,
                    "ranker": ranker,
                    "k": kv,
                    "stage": stage_name,
                    "pos_tasks_in_slice": pos_cnt,
                    "cs_fn_covered": fn_c,
                    "cs_fn_prs": len(fn_prs),
                    "cs_fp_covered": fp_c,
                    "cs_tp_covered": tp_c,
                    "cs_distractors_covered": distr_c,
                    "exact_match_with_cs_delta": exact_delta,
                    "neg40_empty_with_cs_delta": neg_empty_delta,
                })

        cov_csv = host_output_dir / "coverage-after-render.csv"
        if cov_rows:
            with cov_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(cov_rows[0].keys()))
                w.writeheader()
                w.writerows(cov_rows)

    return {
        "schema": "v515-t9b-summary-v1",
        "live_model_calls_made": 0,
        "public_summary": pub_summary,
        "host_coverage_rows": len(cov_rows),
        "passed": pub_summary["passed"],
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T9b five-arm prompt renderer")
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--t9a-comparisons", type=Path, required=True)
    parser.add_argument("--t9a-heuristics", type=Path, required=True)
    parser.add_argument("--fact-refs", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--public-output-dir", type=Path, required=True)
    parser.add_argument("--source-index-cache", type=Path, default=None)
    parser.add_argument("--previous-manifest", type=Path, default=None)
    parser.add_argument("--previous-span-review-csv", type=Path, default=None)
    parser.add_argument("--host-output-dir", type=Path, default=None)
    parser.add_argument("--train-labels", type=Path, default=None)
    parser.add_argument("--t7c-oof-csv", type=Path, default=None)
    parser.add_argument("--widths-k", nargs="+", type=int, default=[6, 8, 12])
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    res = run_t9b_five_arm_render(
        selected_candidates_jsonl=args.selected_candidates,
        t9a_comparisons_jsonl=args.t9a_comparisons,
        t9a_heuristics_jsonl=args.t9a_heuristics,
        fact_refs_jsonl=args.fact_refs,
        stage1_root=args.stage1_root,
        models=args.models,
        public_output_dir=args.public_output_dir,
        source_index_cache_dir=args.source_index_cache,
        previous_manifest_jsonl=args.previous_manifest,
        previous_span_review_csv=args.previous_span_review_csv,
        host_output_dir=args.host_output_dir,
        train_labels_path=args.train_labels,
        t7c_oof_csv=args.t7c_oof_csv,
        widths_k=tuple(args.widths_k),
        workers=max(1, int(args.workers)),
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
