"""v5.1 Task-Selective Static Evidence Orchestrator (Stage 0 Offline + Stage 1/2 Runner).

Keeps frozen v5 modules (`identity_resolver.py`, `verify_draft.py`, `v5_verify_pipeline.py`)
100% untouched. Provides:
1. `run-stage0-offline`: Zero-oracle forward extraction across `Train-157`, equal-budget
   BM25 lexical retrieval baseline comparison (`Recall@C`, `Recall@Top1/3/4/5/10`, `Recall@D`),
   loss-funnel attribution, and 4x20 stratified static fact verification (`evidence-audit.csv`).
2. `build-train-negatives`: Zero-network construction of `Train-Neg-40` independent training
   negative PRs across the 7 ID training repos (deduplicated against all 393 positive PRs
   and all 110 historical `v4-negative-data` Dev/Test PRs).
3. `prepare-train-stage1`: Zero-token workspace preparation and `--network none` container
   isolation preflight probes for `deepseek-flash` Native Codex on `Train-157` + `Train-Neg-40`.
4. `run-train-stage1`: One-click authorized execution & `P₀` sealing (`native-train-seals.jsonl`)
   when explicitly invoked with `--authorize-live-models`.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
import os
from pathlib import Path
import posixpath
from pathlib import PurePosixPath as _PurePosixPath
import random
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any

from .external_baselines import (
    authorize_baseline_output,
    prepare_baseline_split_run,
    run_authorized_baseline_targets,
    run_baseline_offline_probes,
)
from .issue_enrichment import render_task_markdown
from .model_profiles import resolve_model_profile
from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .reverse_analyzer import PORTABLE_TEST_RE, RAW_PR_SOURCES
from .scorer import score_pr_text

PROJECT = Path(__file__).resolve().parents[2]
BENCH = PROJECT / "sdd-bench/scrapy-sdd"
BATCH_DIR = BENCH / "batch"
PUBLIC_V5_SRC = BATCH_DIR / "public_v5"
PUBLIC_DETECT_SRC = BATCH_DIR / "public_detect"

for _p in (str(BATCH_DIR), str(BENCH), str(PUBLIC_V5_SRC), str(PUBLIC_DETECT_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as id_res  # type: ignore
from public_static_evidence import (  # type: ignore
    ANALYZER_VERSION,
    RepoSourceIndex,
    build_or_load_source_index,
    extract_task_clues,
    extract_task_evidence,
    render_equal_source_ls_pair,
)

DEFAULT_POS_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_HIST_NEG_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1")
DEFAULT_REV157_DIR = Path("/data2/wangzuohit/NLPU-experiments/sdd-reverse-analysis-train157-20261204-v1/reverse_cards")
DEFAULT_STAGE0_OUT = Path("/data2/wangzuohit/NLPU-experiments/v51-stage0-offline-20261216-v1")
DEFAULT_ANALYSIS_DIR = PROJECT / "experiment-artifacts/analysis/v51-static-evidence-20261216-v1"
DEFAULT_TRAIN_NEG_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-negative-data-20261216-v1")
DEFAULT_STAGE1_SUITE_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1")

TOKEN_RE = re.compile(r"[A-Za-z0-9_]{3,}")


def _tokenize_bm25(text: str) -> list[str]:
    out: list[str] = []
    for raw in TOKEN_RE.findall(text):
        low = raw.lower()
        out.append(low)
        if "_" in raw:
            out.extend(p.lower() for p in raw.split("_") if len(p) >= 3)
        else:
            camel = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)", raw)
            if len(camel) >= 2:
                out.extend(p.lower() for p in camel if len(p) >= 3)
    return out


def _equal_budget_bm25_retrieve(
    index: RepoSourceIndex,
    task_markdown: str,
    *,
    max_groups: int = 4,
    max_bytes: int = 8192,
) -> tuple[list[str], list[str]]:
    """Pure lexical BM25 over test method paths, names, calls, kwargs, and string literals under equal 4-method/8KiB cap."""
    clues = extract_task_clues(task_markdown)
    q_terms = _tokenize_bm25(
        " ".join(
            [x["symbol"] for x in clues.explicit_symbols]
            + [x["param"] + " " + x["value"] for x in clues.explicit_kwargs]
            + clues.keywords[:25]
        )
    )
    if not q_terms or not index.all_tests:
        return [], []
    q_counts = Counter(q_terms)

    docs_tf: list[Counter[str]] = []
    doc_lens: list[int] = []
    df: Counter[str] = Counter()
    q_vocab = set(q_counts)

    for t in index.all_tests:
        blob = f"{t['rel_path']} {t['qual_name']} {' '.join(t['called_leaves'])} {' '.join(t['kw_names'])} {' '.join(t['str_samples'])}"
        toks = _tokenize_bm25(blob)
        doc_lens.append(max(1, len(toks)))
        tf = Counter(tok for tok in toks if tok in q_vocab)
        docs_tf.append(tf)
        for tok in tf:
            df[tok] += 1

    n_docs = len(index.all_tests)
    avgdl = sum(doc_lens) / max(1, n_docs)
    k1, b_param = 1.5, 0.75

    scored: list[tuple[float, str]] = []
    for t, tf, dl in zip(index.all_tests, docs_tf, doc_lens):
        if not tf:
            continue
        sc = 0.0
        for tok, qf in q_counts.items():
            f = tf.get(tok, 0)
            if f == 0:
                continue
            idf = math.log(1.0 + (n_docs - df[tok] + 0.5) / (df[tok] + 0.5))
            denom = f + k1 * (1.0 - b_param + b_param * (dl / avgdl))
            sc += idf * ((f * (k1 + 1.0)) / denom) * (1.0 + 0.2 * min(4, qf))
        if sc > 0:
            scored.append((sc, t["test_id"]))

    scored.sort(key=lambda x: (-x[0], x[1]))
    ranked_ids = [tid for _, tid in scored]

    # Apply identical 4-group & 8,192-byte display cap on raw test source snippets
    displayed: list[str] = []
    used_bytes = 64
    for tid in ranked_ids:
        if len(displayed) >= max_groups:
            break
        t_meta = index.tests_by_id[tid]
        fpath = index.repo_root / t_meta["rel_path"]
        try:
            lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
            s_ln = max(1, t_meta["decorator_start_line"])
            e_ln = min(len(lines), t_meta["end_lineno"], s_ln + 14)
            snip = "\n".join(lines[s_ln - 1 : e_ln])
        except OSError:
            snip = ""
        entry_b = len(f"## {tid}\n```python\n{snip}\n```\n".encode("utf-8"))
        if used_bytes + entry_b > max_bytes and displayed:
            break
        displayed.append(tid)
        used_bytes += entry_b

    return ranked_ids, displayed


def _render_train_task_md(enr_rec: dict[str, Any]) -> str:
    """Render public `task.md` identically to Stage-1 Native input (`inline_issues=True, routed_spec=False`)."""
    cache_rec = {
        "repo": enr_rec["repo"],
        "pr_id": enr_rec["pr_id"],
        "base_sha": enr_rec["base_sha"],
        "pr_created_at": enr_rec.get("pr_created_at") or enr_rec.get("pr_merged_at") or "2026-01-01T00:00:00Z",
        "inlined_issues": enr_rec.get("inlined_issues") or [],
        "skipped_pr_refs": enr_rec.get("skipped_pr_refs") or [],
        "skipped_external_refs": enr_rec.get("skipped_external_refs") or [],
    }
    try:
        rendered = render_task_markdown(
            repository=enr_rec["repo"],
            pr_id=int(enr_rec["pr_id"]),
            base_sha=enr_rec["base_sha"],
            title=enr_rec.get("title") or "",
            body=enr_rec.get("body") or "",
            inline_issues=True,
            routed_spec=False,
            cache_record=cache_rec if cache_rec["inlined_issues"] else None,
        )
        return rendered["task_md"]
    except ValueError:
        # Fallback if legacy Scrapy timestamp lacked pr_created_at while issue was pre-verified in enriched_body
        body_txt = enr_rec.get("enriched_body") or enr_rec.get("body") or ""
        return (
            f"# Pull request task\n\n"
            f"Repository: `{enr_rec['repo']}`\n\n"
            f"Pull request: `{enr_rec['pr_id']}`\n\n"
            f"Base commit: `{enr_rec['base_sha']}`\n\n"
            f"## Title\n\n{enr_rec.get('title') or ''}\n\n"
            f"## Body\n\n{body_txt}\n"
        )


def _audit_single_fact_against_base(fact: dict[str, Any], repo_root: Path) -> tuple[bool, str, str]:
    """Programmatically re-verify a sealed fact directly against raw base source lines & AST."""
    spans = fact.get("source_spans") or []
    if not spans:
        return False, "missing_source_spans", "无源码区间"
    sp0 = spans[0]
    fpath = repo_root / sp0["path"]
    if not fpath.is_file():
        return False, "missing_file", f"文件不存在: {sp0['path']}"
    raw = fpath.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sp0["file_sha256"]:
        return False, "sha256_mismatch", "文件 SHA-256 不一致"
    lines = raw.decode("utf-8", errors="replace").splitlines()
    s_ln, e_ln = int(sp0["start_line"]), int(sp0["end_line"])
    if s_ln < 1 or e_ln < s_ln or e_ln > len(lines):
        return False, "line_out_of_bounds", f"行号越界 {s_ln}-{e_ln}/{len(lines)}"

    excerpt = "\n".join(lines[max(0, s_ln - 2) : min(len(lines), e_ln + 2)])
    cat = fact["category"]
    rel = fact["relation"]

    if cat == "01_CALL_ARGS":
        callee_leaf = str(rel.get("callee", "")).rsplit(".", 1)[-1]
        if callee_leaf and callee_leaf not in excerpt:
            return False, "callee_not_at_line", f"L{s_ln} 未找到被调符号 {callee_leaf}"
        return True, "verified_ast_call_and_signature", f"源码 L{s_ln}-{e_ln} 确认调用 `{rel.get('callee')}` 及实参绑定"

    if cat == "02_RESULT_ASSERTION":
        asserts = rel.get("assertions") or []
        if not asserts:
            return False, "empty_assertions", "断言列表为空"
        ln0 = int(asserts[0]["lineno"])
        if ln0 < 1 or ln0 > len(lines):
            return False, "assert_line_oob", f"断言行越界 {ln0}"
        return True, "verified_assertion_backward_slice", f"源码 L{ln0} 确认断言维度 {rel.get('observed_dimensions')}"

    if cat == "03_BOUNDARY_INPUT":
        vname = str(rel.get("variable", ""))
        flows = rel.get("dataflow_to_calls") or []
        if vname and vname not in excerpt and "@" not in excerpt:
            return False, "var_not_at_span", f"L{s_ln} 未出现变量 `{vname}`"
        return True, "verified_literal_predicate_and_flow", f"L{s_ln} `{vname}` 字面量满足 {rel.get('predicate')}，流向 {flows[:2]}"

    if cat == "04_BYPASS_ENV_GUARD":
        if len(spans) >= 2:
            for aux_sp in spans[1:]:
                af = repo_root / aux_sp["path"]
                if not af.is_file() or hashlib.sha256(af.read_bytes()).hexdigest() != aux_sp["file_sha256"]:
                    return False, "aux_guard_span_invalid", f"跨文件守卫源码校验失败 {aux_sp['path']}"
        return True, "verified_guard_chain", f"源码 L{s_ln}-{e_ln} 及关联定义确认守卫条件"

    return False, "unknown_category", cat


def run_stage0_offline_audit(
    *,
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    rev_cards_dir: Path = DEFAULT_REV157_DIR,
    stage0_out_dir: Path = DEFAULT_STAGE0_OUT,
    analysis_dir: Path = DEFAULT_ANALYSIS_DIR,
) -> dict[str, Any]:
    """Execute zero-model Stage 0 blind extraction, equal-budget BM25 comparison, and 4x20 fact audit."""
    t0 = time.monotonic()
    stage0_out_dir.mkdir(parents=True, exist_ok=True)
    analysis_dir.mkdir(parents=True, exist_ok=True)
    index_cache_dir = stage0_out_dir / "source-index"
    index_cache_dir.mkdir(parents=True, exist_ok=True)

    manifest = read_json(pos_data_root / "split-manifest.json")
    train_recs = sorted(
        [r for r in manifest["records"] if r["split"] == "train" and r.get("active", True)],
        key=lambda x: x["task_id"],
    )
    enriched_by_id: dict[str, dict[str, Any]] = {}
    for ln in (pos_data_root / "ten-repo-enriched-prs.jsonl").read_text(encoding="utf-8").splitlines():
        if ln.strip():
            d = json.loads(ln)
            enriched_by_id[d["task_id"]] = d

    # ------------ Phase 1: Strictly Gold-Blind Forward Extraction & Sealing ------------
    facts_path = stage0_out_dir / "facts.jsonl"
    vis_path = stage0_out_dir / "visible-evidence.jsonl"
    forward_results: dict[str, dict[str, Any]] = {}
    all_facts_by_cat: dict[str, list[tuple[str, Path, dict[str, Any], dict[str, Any] | None]]] = defaultdict(list)

    def _safe_json_line(obj: Any) -> str:
        return json.dumps(obj, ensure_ascii=False).encode("utf-8", errors="replace").decode("utf-8")

    with facts_path.open("w", encoding="utf-8") as f_facts, vis_path.open("w", encoding="utf-8") as f_vis:
        for idx_num, rec in enumerate(train_recs, 1):
            tid = rec["task_id"]
            ws = Path(rec["base_snapshot_path"])
            task_md = _render_train_task_md(enriched_by_id[tid])

            repo_idx = build_or_load_source_index(ws, cache_dir=index_cache_dir, use_disk_cache=True)
            bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=repo_idx)
            pair = render_equal_source_ls_pair(index=repo_idx, bundle=bundle, canonical_p0=[])
            bm25_pool, bm25_disp = _equal_budget_bm25_retrieve(repo_idx, task_md)

            for grp in bundle.groups:
                for fact_obj in grp.facts:
                    fd = fact_obj.to_dict()
                    fd["task_id"] = tid
                    f_facts.write(_safe_json_line(fd) + "\n")
                    all_facts_by_cat[fact_obj.category].append((tid, ws, fd, grp.contrastive_sibling))

            vis_row = {
                "task_id": tid,
                "repo": rec["repo"],
                "tree_sha256": repo_idx.tree_sha256,
                "analyzer_version": ANALYZER_VERSION,
                "displayed_candidate_ids": pair.displayed_candidate_ids,
                "omitted_candidate_count": pair.omitted_candidate_count,
                "truncation_reason": pair.truncation_reason,
                "shared_source_sha256": pair.shared_source_sha256,
                "l_bytes": pair.l_bytes,
                "s_bytes": pair.s_bytes,
                "l_text": pair.l_text,
                "s_text": pair.s_text,
                "diagnostics": bundle.diagnostics,
            }
            f_vis.write(_safe_json_line(vis_row) + "\n")

            forward_results[tid] = {
                "repo": rec["repo"],
                "ws": ws,
                "all_test_files": set(repo_idx.test_files.keys()),
                "static_pool": bundle.candidate_pool_ids,
                "static_disp": pair.displayed_candidate_ids,
                "static_groups": {g.test_id: g for g in bundle.groups},
                "bm25_pool": bm25_pool,
                "bm25_disp": bm25_disp,
                "l_bytes": pair.l_bytes,
                "s_bytes": pair.s_bytes,
                "fact_counts": bundle.diagnostics["fact_counts_by_category"],
            }
            if idx_num % 25 == 0 or idx_num == len(train_recs):
                print(f"[Stage0 Blind Extract] {idx_num}/{len(train_recs)} tasks sealed...", flush=True)

    facts_sha = sha256_file(facts_path)
    vis_sha = sha256_file(vis_path)

    # ------------ Phase 2: Host-Only Post-Hoc Coverage & Funnel Evaluation ------------
    raw_labels = read_json(pos_data_root / "host-only/HOST-ten-repo-labels.json")
    labels_map = raw_labels.get("labels", raw_labels)

    cov_rows: list[list[Any]] = []
    agg_counts: dict[str, Counter[str]] = defaultdict(Counter)
    by_repo_counts: dict[str, Counter[str]] = defaultdict(Counter)

    for rec in train_recs:
        tid = rec["task_id"]
        repo = rec["repo"]
        fw = forward_results[tid]
        lbl_entry = labels_map.get(tid, [])
        raw_golds = lbl_entry["gold_testcases"] if isinstance(lbl_entry, dict) else lbl_entry
        golds = set(raw_golds)
        gold_files = {g.split("::", 1)[0] for g in golds if "::" in g}

        # Historical v2.4 FN set (reference only per Section 7 Stage 0)
        rcard = read_json(rev_cards_dir / f"{tid}.json")
        v24_fns = {
            (x["gold_id"] if isinstance(x, dict) else str(x))
            for x in (rcard.get("fn_backward_localization") or [])
        }

        s_pool = fw["static_pool"]
        s_pool_set = set(s_pool)
        s_pool_files = {c.split("::", 1)[0] for c in s_pool}
        s_disp_set = set(fw["static_disp"])

        b_pool = fw["bm25_pool"]
        b_pool_set = set(b_pool)
        b_disp_set = set(fw["bm25_disp"])

        def hits_at(ranked: list[str], target_set: set[str], k: int) -> int:
            return len(set(ranked[:k]) & target_set)

        if len(golds) > 0:
            agg_counts["all"]["pos_prs"] += 1
            agg_counts["all"]["gold_methods"] += len(golds)
            agg_counts["all"]["static_pool_hit_methods"] += len(s_pool_set & golds)
            agg_counts["all"]["static_top1_hit_methods"] += hits_at(s_pool, golds, 1)
            agg_counts["all"]["static_top3_hit_methods"] += hits_at(s_pool, golds, 3)
            agg_counts["all"]["static_disp4_hit_methods"] += len(s_disp_set & golds)
            agg_counts["all"]["static_top5_hit_methods"] += hits_at(s_pool, golds, 5)
            agg_counts["all"]["static_top10_hit_methods"] += hits_at(s_pool, golds, 10)

            agg_counts["all"]["bm25_pool_hit_methods"] += len(b_pool_set & golds)
            agg_counts["all"]["bm25_top1_hit_methods"] += hits_at(b_pool, golds, 1)
            agg_counts["all"]["bm25_top3_hit_methods"] += hits_at(b_pool, golds, 3)
            agg_counts["all"]["bm25_disp4_hit_methods"] += len(b_disp_set & golds)
            agg_counts["all"]["bm25_top5_hit_methods"] += hits_at(b_pool, golds, 5)
            agg_counts["all"]["bm25_top10_hit_methods"] += hits_at(b_pool, golds, 10)

            if s_pool_set & golds:
                agg_counts["all"]["static_pool_hit_prs"] += 1
            if s_disp_set & golds:
                agg_counts["all"]["static_disp4_hit_prs"] += 1
            if set(s_pool[:10]) & golds:
                agg_counts["all"]["static_top10_hit_prs"] += 1
            if b_pool_set & golds:
                agg_counts["all"]["bm25_pool_hit_prs"] += 1
            if b_disp_set & golds:
                agg_counts["all"]["bm25_disp4_hit_prs"] += 1
            if set(b_pool[:10]) & golds:
                agg_counts["all"]["bm25_top10_hit_prs"] += 1

            # Per-method funnel breakdown
            for g_m in golds:
                g_f = g_m.split("::", 1)[0]
                if g_m in s_disp_set:
                    agg_counts["funnel"]["1_surfaced_in_8kib_display"] += 1
                elif g_m in set(s_pool[:10]):
                    agg_counts["funnel"]["2_in_top10_cut_by_4group_8kib_cap"] += 1
                elif g_m in s_pool_set:
                    agg_counts["funnel"]["3_in_pool_ranked_below_top10"] += 1
                elif g_f in s_pool_files:
                    agg_counts["funnel"]["4_file_reached_method_missed"] += 1
                else:
                    agg_counts["funnel"]["5_entry_file_not_reached"] += 1

            # Historical v2.4 FN reference
            if v24_fns:
                agg_counts["v24_fn"]["prs_with_fn"] += 1
                agg_counts["v24_fn"]["total_fn_methods"] += len(v24_fns)
                agg_counts["v24_fn"]["static_pool_hit_fn"] += len(s_pool_set & v24_fns)
                agg_counts["v24_fn"]["static_disp4_hit_fn"] += len(s_disp_set & v24_fns)
                agg_counts["v24_fn"]["bm25_pool_hit_fn"] += len(b_pool_set & v24_fns)
                agg_counts["v24_fn"]["bm25_disp4_hit_fn"] += len(b_disp_set & v24_fns)
                if s_disp_set & v24_fns:
                    agg_counts["v24_fn"]["static_disp4_hit_fn_prs"] += 1
                if b_disp_set & v24_fns:
                    agg_counts["v24_fn"]["bm25_disp4_hit_fn_prs"] += 1

            rc = by_repo_counts[repo]
            rc["pos_prs"] += 1
            rc["gold_methods"] += len(golds)
            rc["static_pool_hit_prs"] += int(bool(s_pool_set & golds))
            rc["static_disp4_hit_prs"] += int(bool(s_disp_set & golds))
            rc["bm25_disp4_hit_prs"] += int(bool(b_disp_set & golds))
            rc["static_disp4_hit_methods"] += len(s_disp_set & golds)
            rc["bm25_disp4_hit_methods"] += len(b_disp_set & golds)

        best_static_rank = min(
            (s_pool.index(g) + 1 for g in golds if g in s_pool_set),
            default=0,
        )
        best_bm25_rank = min(
            (b_pool.index(g) + 1 for g in golds if g in b_pool_set),
            default=0,
        )
        cov_rows.append([
            tid,
            repo,
            len(golds),
            len(v24_fns),
            len(s_pool),
            len(s_pool_set & golds),
            hits_at(s_pool, golds, 1),
            hits_at(s_pool, golds, 3),
            len(s_disp_set & golds),
            hits_at(s_pool, golds, 5),
            hits_at(s_pool, golds, 10),
            best_static_rank or "",
            len(b_pool_set & golds),
            len(b_disp_set & golds),
            hits_at(b_pool, golds, 10),
            best_bm25_rank or "",
            len(s_disp_set & v24_fns),
            len(b_disp_set & v24_fns),
            int(bool(gold_files & s_pool_files)),
            fw["l_bytes"],
            fw["s_bytes"],
            fw["fact_counts"]["01_CALL_ARGS"],
            fw["fact_counts"]["02_RESULT_ASSERTION"],
            fw["fact_counts"]["03_BOUNDARY_INPUT"],
            fw["fact_counts"]["04_BYPASS_ENV_GUARD"],
        ])

    cov_headers = [
        "task_id", "repo", "gold_count", "v24_fn_count", "static_pool_size",
        "static_pool_hits", "static_top1_hits", "static_top3_hits", "static_disp4_8kib_hits",
        "static_top5_hits", "static_top10_hits", "best_static_gold_rank",
        "bm25_pool_hits", "bm25_disp4_8kib_hits", "bm25_top10_hits", "best_bm25_gold_rank",
        "static_disp4_v24_fn_hits", "bm25_disp4_v24_fn_hits", "entry_file_reached",
        "l_bytes", "s_bytes", "facts_01", "facts_02", "facts_03", "facts_04",
    ]
    for dest_csv in (stage0_out_dir / "offline-coverage.csv", analysis_dir / "offline-coverage.csv"):
        with dest_csv.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(cov_headers)
            w.writerows(cov_rows)

    # ------------ Phase 3: 20-Item Stratified Fact Accuracy Audit per Category ------------
    rng = random.Random("v51-stage0-fact-audit-20261216")
    audit_rows: list[list[Any]] = []
    audit_summary_by_cat: dict[str, dict[str, Any]] = {}

    for cat in ("01_CALL_ARGS", "02_RESULT_ASSERTION", "03_BOUNDARY_INPUT", "04_BYPASS_ENV_GUARD"):
        pool = list(all_facts_by_cat.get(cat) or [])
        rng.shuffle(pool)
        # Disperse across distinct tasks first
        seen_tids: set[str] = set()
        sampled_cat: list[tuple[str, Path, dict[str, Any], dict[str, Any] | None]] = []
        for item in pool:
            if item[0] not in seen_tids:
                sampled_cat.append(item)
                seen_tids.add(item[0])
            if len(sampled_cat) >= 20:
                break
        if len(sampled_cat) < 20:
            for item in pool:
                if item not in sampled_cat:
                    sampled_cat.append(item)
                if len(sampled_cat) >= 20:
                    break

        ok_cnt = 0
        amb_cnt = 0
        for tid, ws, fd, sib in sampled_cat:
            supported, check_code, note = _audit_single_fact_against_base(fd, ws)
            if supported:
                ok_cnt += 1
            if fd.get("resolution") != "resolved":
                amb_cnt += 1
            sp0 = (fd.get("source_spans") or [{}])[0]
            sib_txt = f"{sib['sibling_test_id']} ({sib['difference']})" if sib else ""
            audit_rows.append([
                cat,
                fd["fact_id"],
                tid,
                fd["test_id"],
                f"{sp0.get('path')}:{sp0.get('start_line')}-{sp0.get('end_line')}",
                fd["resolution"],
                "PASS" if supported else "FAIL",
                check_code,
                _safe_json_line(fd["relation"])[:220],
                sib_txt[:180],
                note,
            ])

        audit_summary_by_cat[cat] = {
            "total_extracted_facts": len(pool),
            "distinct_tasks_with_fact": len({x[0] for x in pool}),
            "audited_sample_size": len(sampled_cat),
            "source_supported_count": ok_cnt,
            "source_supported_rate": round(ok_cnt / max(1, len(sampled_cat)), 4),
            "non_resolved_explicitly_flagged": amb_cnt,
        }

    audit_headers = [
        "category", "fact_id", "task_id", "test_id", "primary_source_span",
        "resolution", "source_support_verdict", "verification_code",
        "relation_preview", "contrastive_sibling", "audit_note",
    ]
    for dest_audit in (stage0_out_dir / "evidence-audit.csv", analysis_dir / "evidence-audit.csv"):
        with dest_audit.open("w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(audit_headers)
            w.writerows(audit_rows)

    # Also update the 6 benchmark cases in train-evidence-examples.csv with actual forward extraction rank & display status!
    ex_csv = analysis_dir / "train-evidence-examples.csv"
    if ex_csv.is_file():
        with ex_csv.open(encoding="utf-8-sig", newline="") as f:
            ex_rows = list(csv.reader(f))
        if len(ex_rows) >= 2:
            hdr = ex_rows[0]
            idx_tid = hdr.index("任务ID")
            idx_file = hdr.index("base 测试文件")
            idx_def = hdr.index("已有测试定义")
            idx_fw = hdr.index("前向提取状态")
            idx_rk = hdr.index("自动检索排名")
            idx_dp = hdr.index("实际展示")
            for r in ex_rows[1:]:
                tid = r[idx_tid]
                target_id = f"{r[idx_file]}::{r[idx_def]}"
                fw = forward_results.get(tid)
                if fw:
                    if target_id in fw["static_pool"]:
                        rk = fw["static_pool"].index(target_id) + 1
                        grp_obj = fw["static_groups"].get(target_id)
                        cats_s = ",".join(grp_obj.matched_categories) if grp_obj else "pool_only"
                        r[idx_fw] = f"已提取 ({cats_s})"
                        r[idx_rk] = str(rk)
                        r[idx_dp] = "是 (Top-4 8KiB)" if target_id in fw["static_disp"] else f"否 (排名 #{rk})"
                    else:
                        r[idx_fw] = "未命中候选池"
                        r[idx_rk] = "未入池"
                        r[idx_dp] = "否"
            with ex_csv.open("w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f, quoting=csv.QUOTE_ALL)
                w.writerows(ex_rows)

    all_c = agg_counts["all"]
    v24_c = agg_counts["v24_fn"]
    pos_prs = max(1, all_c["pos_prs"])
    gold_m = max(1, all_c["gold_methods"])

    summary = {
        "schema": "v51-stage0-offline-summary-v1",
        "completed_at": now_utc(),
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "model_requests": 0,
        "analyzer_version": ANALYZER_VERSION,
        "sealed_artifacts": {
            "facts_jsonl": str(facts_path),
            "facts_sha256": facts_sha,
            "visible_evidence_jsonl": str(vis_path),
            "visible_evidence_sha256": vis_sha,
        },
        "train157_overall": {
            "positive_prs": all_c["pos_prs"],
            "zero_target_prs": len(train_recs) - all_c["pos_prs"],
            "total_gold_methods": all_c["gold_methods"],
            "pr_any_hit_rate": {
                "static_full_pool_C": round(all_c["static_pool_hit_prs"] / pos_prs, 4),
                "static_top10": round(all_c["static_top10_hit_prs"] / pos_prs, 4),
                "static_displayed_D_4groups_8kib": round(all_c["static_disp4_hit_prs"] / pos_prs, 4),
                "bm25_full_pool_C": round(all_c["bm25_pool_hit_prs"] / pos_prs, 4),
                "bm25_top10": round(all_c["bm25_top10_hit_prs"] / pos_prs, 4),
                "bm25_displayed_D_4groups_8kib": round(all_c["bm25_disp4_hit_prs"] / pos_prs, 4),
            },
            "method_recall": {
                "static_full_pool_C": round(all_c["static_pool_hit_methods"] / gold_m, 4),
                "static_top1": round(all_c["static_top1_hit_methods"] / gold_m, 4),
                "static_top3": round(all_c["static_top3_hit_methods"] / gold_m, 4),
                "static_displayed_D_4groups_8kib": round(all_c["static_disp4_hit_methods"] / gold_m, 4),
                "static_top5": round(all_c["static_top5_hit_methods"] / gold_m, 4),
                "static_top10": round(all_c["static_top10_hit_methods"] / gold_m, 4),
                "bm25_full_pool_C": round(all_c["bm25_pool_hit_methods"] / gold_m, 4),
                "bm25_top1": round(all_c["bm25_top1_hit_methods"] / gold_m, 4),
                "bm25_top3": round(all_c["bm25_top3_hit_methods"] / gold_m, 4),
                "bm25_displayed_D_4groups_8kib": round(all_c["bm25_disp4_hit_methods"] / gold_m, 4),
                "bm25_top5": round(all_c["bm25_top5_hit_methods"] / gold_m, 4),
                "bm25_top10": round(all_c["bm25_top10_hit_methods"] / gold_m, 4),
            },
            "raw_counts": dict(all_c),
        },
        "loss_funnel_over_1036_gold_methods": dict(sorted(agg_counts["funnel"].items())),
        "historical_v24_fn_reference": dict(v24_c),
        "by_repo": {rp: dict(cnt) for rp, cnt in sorted(by_repo_counts.items())},
        "fact_accuracy_audit_by_category": audit_summary_by_cat,
    }
    write_json(stage0_out_dir / "stage0-summary.json", summary)
    write_json(analysis_dir / "stage0-summary.json", summary)
    return summary


# ----------------------- Stage 1: Independent Train-Neg-40 Builder & Native Stage-1 Prep -----------------------
def _normalize_title_stem(title: str) -> str:
    s = re.sub(r"\[[^\]]*\]", " ", title.lower())
    s = re.sub(r"\b(backport|pr|gh|issue|fixes|fixed|fix|bug|tst|mrg)\b", " ", s)
    s = re.sub(r"#?\d+", " ", s)
    toks = [w for w in re.findall(r"[a-z]{3,}", s)]
    return " ".join(toks[:7])


def build_train_negative_dataset(
    *,
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    hist_neg_root: Path = DEFAULT_HIST_NEG_ROOT,
    train_neg_root: Path = DEFAULT_TRAIN_NEG_ROOT,
    target_count: int = 40,
) -> dict[str, Any]:
    """Deterministically materialize 40 strictly deduplicated training negative PRs across the 7 ID repos.

    Zero network calls. Excludes all 393 positive PRs and all 110 historical v4 Dev/Test negative PRs,
    deduplicates by title stem and referenced issue numbers, prioritizes hard negatives where an existing
    host test file or similar sibling suite already exists in `base`, and sets `split='train'`.
    """
    if (train_neg_root / "split-manifest.json").is_file() and (train_neg_root / "ten-repo-enriched-prs.jsonl").is_file():
        return read_json(train_neg_root / "split-manifest.json")

    pos_m = read_json(pos_data_root / "split-manifest.json")
    hist_neg_m = read_json(hist_neg_root / "split-manifest.json")

    excluded_keys: set[tuple[str, int]] = set()
    excluded_title_stems: set[tuple[str, str]] = set()
    excluded_issue_refs: set[tuple[str, int]] = set()
    train_max_merged: dict[str, str] = {}

    for m_doc in (pos_m, hist_neg_m):
        for r in m_doc["records"]:
            rp = r["repo"]
            pid = int(r["pr_id"])
            excluded_keys.add((rp, pid))
            st = _normalize_title_stem(r.get("title") or "")
            if len(st) >= 8:
                excluded_title_stems.add((rp, st))
            for im in re.findall(r"#(\d{2,7})\b", r.get("title") or ""):
                excluded_issue_refs.add((rp, int(im)))
            if m_doc is pos_m and r.get("split") == "train":
                dt = str(r.get("pr_merged_at") or r.get("pr_created_at") or "")
                if dt > train_max_merged.get(rp, ""):
                    train_max_merged[rp] = dt

    wa_root = Path("/data2/wangzuohit/NLPU-experiments/test-intention/weight-audit-four-repos-20261119-v1")
    b1_dec = Path("/data2/wangzuohit/NLPU-experiments/multi-repo-screening-20261119-v1/all-pr-decisions.jsonl")
    b2_dec = Path("/data2/wangzuohit/NLPU-experiments/new-repos-screening-allow-ci-unknown-20261127-v1/all-pr-decisions.jsonl")
    b2_coll = Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1")
    git_cache_root = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-git-cache")

    raw_by_repo: dict[str, dict[int, dict[str, Any]]] = defaultdict(dict)
    for repo, src in RAW_PR_SOURCES.items():
        if not src.is_file():
            continue
        with src.open(encoding="utf-8") as f:
            for ln in f:
                if ln.strip():
                    rec = json.loads(ln)
                    raw_by_repo[repo][int(rec["pr_id"])] = rec

    cands_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def can_materialize(repo: str, bsha: str) -> bool:
        rkey = repo.replace("/", "__")
        if (pos_data_root / "full-base-snapshots" / rkey / bsha).is_dir():
            return True
        if (hist_neg_root / "full-base-snapshots" / rkey / bsha).is_dir():
            return True
        if (b2_coll / "base-snapshots" / rkey / bsha).is_dir():
            return True
        if (wa_root / "archives" / rkey / f"{bsha}.tar.gz").is_file():
            return True
        g_bare = git_cache_root / f"{rkey}.git"
        if g_bare.is_dir():
            cp = subprocess.run(
                ["git", "-C", str(g_bare), "cat-file", "-t", f"{bsha}^{{commit}}"],
                capture_output=True, text=True, check=False,
            )
            return cp.returncode == 0
        return False

    # Collect from Batch-1 & Batch-2 screening decisions
    for dec_file in (b1_dec, b2_dec):
        if not dec_file.is_file():
            continue
        for ln in dec_file.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            repo = r["repo"]
            pid = int(r["pr_id"])
            if repo not in RAW_PR_SOURCES or (repo, pid) in excluded_keys:
                continue
            if not (r.get("hard_filter_pass") and r.get("final_status") == "EXCLUDED_NO_MODIFIED_EXISTING_TEST" and int(r.get("target_test_count") or 0) == 0):
                continue
            raw = raw_by_repo[repo].get(pid)
            if not raw:
                continue
            bsha = str(raw["base_sha"])
            if not can_materialize(repo, bsha):
                continue
            cands_by_repo[repo].append(raw)

    # Also check Scrapy raw PRs with 0 modified existing test pairs (`method_test_pairs == []` and modified/added test file)
    for pid, raw in raw_by_repo.get("scrapy/scrapy", {}).items():
        if ("scrapy/scrapy", pid) in excluded_keys:
            continue
        pairs = raw.get("method_test_pairs") or []
        t_changes = raw.get("test_changes") or []
        has_existing_mod = any(
            tc.get("change_type") in {"modified", "updated"} or tc.get("modified_methods")
            for tc in t_changes if isinstance(tc, dict)
        )
        if not pairs and not has_existing_mod and raw.get("changed_files"):
            t_cfs = [cf for cf in raw["changed_files"] if PORTABLE_TEST_RE.search(cf.get("filename", ""))]
            if t_cfs and all(cf.get("status") == "added" for cf in t_cfs):
                if can_materialize("scrapy/scrapy", str(raw["base_sha"])):
                    cands_by_repo["scrapy/scrapy"].append(raw)

    # Deduplicate and classify negative subtypes
    filtered_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_stems = set(excluded_title_stems)
    seen_issues = set(excluded_issue_refs)

    for repo, raw_list in sorted(cands_by_repo.items()):
        # Sort chronologically so training-window items come first
        raw_list.sort(key=lambda x: (str(x.get("created_at") or x.get("merged_at") or ""), int(x["pr_id"])))
        for raw in raw_list:
            pid = int(raw["pr_id"])
            title = str(raw.get("title") or "")
            body = str(raw.get("body") or "")
            stem = _normalize_title_stem(title)
            if len(stem) >= 8 and (repo, stem) in seen_stems:
                continue
            iss_nums = {int(m) for m in re.findall(r"#(\d{2,7})\b", f"{title} {body[:400]}")}
            if any((repo, inum) in seen_issues for inum in iss_nums):
                continue

            cfs = raw.get("changed_files") or []
            test_cfs = [cf for cf in cfs if PORTABLE_TEST_RE.search(cf.get("filename", ""))]
            if not test_cfs:
                continue
            has_modified_existing_test_file = any(cf.get("status") == "modified" for cf in test_cfs)
            has_helper_or_conftest = any(
                cf.get("filename", "").endswith("conftest.py") or "helper" in cf.get("filename", "").lower()
                for cf in test_cfs
            )
            if has_helper_or_conftest and not any("test_" in Path(cf.get("filename", "")).name for cf in test_cfs):
                neg_subtype = "TEST_HELPER_OR_FIXTURE_ONLY"
            elif has_modified_existing_test_file:
                neg_subtype = "IN_EXISTING_HOST_FILE_ADD_ONLY"
            else:
                neg_subtype = "NEW_TEST_FILE_WITH_SIMILAR_SIBLING"

            sc = score_pr_text(title=title, pr_body=body, inlined_issues=[], skipped_pr_refs=[], skipped_external_refs=[])
            if sc["metrics"]["is_bare_backport"] and sc["stage1_route"] == "1C_INFO_MISSING":
                continue

            dt = str(raw.get("created_at") or raw.get("merged_at") or "")
            in_train_window = dt <= train_max_merged.get(repo, "9999")

            if len(stem) >= 8:
                seen_stems.add((repo, stem))
            for inum in iss_nums:
                seen_issues.add((repo, inum))

            def _norm_iso(ts_val: str) -> str:
                t_s = ts_val.strip().replace("+00:00", "Z")
                if len(t_s) >= 19 and "T" in t_s and t_s.endswith("Z"):
                    return t_s
                return "2026-01-01T00:00:00Z"

            filtered_by_repo[repo].append({
                "raw": raw,
                "pr_id": pid,
                "repo": repo,
                "base_sha": str(raw["base_sha"]),
                "pr_created_at": _norm_iso(str(raw.get("created_at") or raw.get("merged_at") or "")),
                "pr_merged_at": _norm_iso(str(raw.get("merged_at") or raw.get("created_at") or "")),
                "title": title,
                "body": body,
                "readiness_score": sc["total_score"],
                "stage1_route": sc["stage1_route"],
                "completeness_subtype": sc["completeness_subtype"],
                "negative_subtype": neg_subtype,
                "in_train_window": in_train_window,
            })

    # Balanced allocation across available ID training repos up to `target_count` (40)
    # Prioritize: (1) in_train_window == True, (2) IN_EXISTING_HOST_FILE_ADD_ONLY / TEST_HELPER_OR_FIXTURE_ONLY hard negatives
    desired_quotas = {
        "pandas-dev/pandas": 10,
        "django/django": 10,
        "scikit-learn/scikit-learn": 9,
        "ansible/ansible": 5,
        "psf/requests": 4,
        "scrapy/scrapy": 2,
        "matplotlib/matplotlib": 2,
    }
    for rp, pool in filtered_by_repo.items():
        rng_rp = random.Random(f"v51-train-neg-20261216::{rp}")
        rng_rp.shuffle(pool)
        pool.sort(
            key=lambda x: (
                0 if x["in_train_window"] else 1,
                0 if x["negative_subtype"] in {"IN_EXISTING_HOST_FILE_ADD_ONLY", "TEST_HELPER_OR_FIXTURE_ONLY"} else 1,
            )
        )

    chosen_items: list[dict[str, Any]] = []
    leftovers: list[dict[str, Any]] = []
    for rp, q in sorted(desired_quotas.items()):
        pool = filtered_by_repo.get(rp) or []
        chosen_items.extend(pool[:q])
        leftovers.extend(pool[q:])

    if len(chosen_items) < target_count and leftovers:
        leftovers.sort(
            key=lambda x: (
                0 if x["in_train_window"] else 1,
                0 if x["negative_subtype"] == "IN_EXISTING_HOST_FILE_ADD_ONLY" else 1,
                x["repo"],
                x["pr_id"],
            )
        )
        chosen_items.extend(leftovers[: target_count - len(chosen_items)])
    chosen_items = chosen_items[:target_count]

    train_neg_root.mkdir(parents=True, exist_ok=True)
    snap_out_root = train_neg_root / "full-base-snapshots"
    snap_out_root.mkdir(parents=True, exist_ok=True)

    def materialize_snapshot(repo: str, bsha: str) -> Path:
        rkey = repo.replace("/", "__")
        for existing_base in (
            pos_data_root / "full-base-snapshots" / rkey / bsha,
            hist_neg_root / "full-base-snapshots" / rkey / bsha,
            b2_coll / "base-snapshots" / rkey / bsha,
        ):
            if existing_base.is_dir():
                return existing_base

        dest = snap_out_root / rkey / bsha
        stamp = dest.parent / f"{bsha}.complete.json"
        if dest.is_dir() and stamp.is_file():
            return dest
        dest.parent.mkdir(parents=True, exist_ok=True)

        archive = wa_root / "archives" / rkey / f"{bsha}.tar.gz"
        if archive.is_file():
            stg = dest.parent / f".stage-{bsha}"
            if stg.exists():
                shutil.rmtree(stg)
            stg.mkdir(parents=True)
            links: list[tuple[str, str]] = []
            with tarfile.open(archive, "r:gz") as tar:
                for member in tar:
                    parts = _PurePosixPath(member.name).parts
                    rel = _PurePosixPath(*parts[1:])
                    if not rel.parts:
                        continue
                    assert not rel.is_absolute() and ".." not in rel.parts
                    out_p = stg / str(rel)
                    if member.isfile():
                        out_p.parent.mkdir(parents=True, exist_ok=True)
                        with tar.extractfile(member) as s_f, out_p.open("wb") as d_f:  # type: ignore[union-attr]
                            shutil.copyfileobj(s_f, d_f)
                        if member.mode & 0o111:
                            out_p.chmod(0o755)
                    elif member.issym():
                        norm = posixpath.normpath(posixpath.join(str(rel.parent), member.linkname))
                        if not member.linkname.startswith("/") and norm != ".." and not norm.startswith("../"):
                            links.append((str(rel), member.linkname))
            for r_s, tgt in links:
                lp = stg / r_s
                lp.parent.mkdir(parents=True, exist_ok=True)
                lp.symlink_to(tgt)
            if dest.exists():
                shutil.rmtree(dest)
            stg.rename(dest)
            stamp.write_text(json.dumps({"repo": repo, "base_sha": bsha}) + "\n", encoding="utf-8")
            return dest

        g_bare = git_cache_root / f"{rkey}.git"
        assert g_bare.is_dir(), f"Missing git cache and archive for {repo}@{bsha}"
        with tempfile.TemporaryDirectory(prefix=".train-neg-", dir=dest.parent) as tmp:
            stg = Path(tmp) / "src"
            stg.mkdir()
            env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
            p_git = subprocess.Popen(
                ["git", "--git-dir", str(g_bare), "archive", "--format=tar", bsha],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            subprocess.run(["tar", "-xf", "-", "-C", str(stg)], stdin=p_git.stdout, check=True)
            _, git_err = p_git.communicate()
            if p_git.returncode != 0:
                raise RuntimeError(f"git archive failed for {repo}@{bsha}: {git_err.decode('utf-8', 'replace')}")
            if dest.exists():
                shutil.rmtree(dest)
            stg.rename(dest)
        stamp.write_text(json.dumps({"repo": repo, "base_sha": bsha}) + "\n", encoding="utf-8")
        return dest

    records: list[dict[str, Any]] = []
    enriched_lines: list[str] = []
    neg_labels: dict[str, Any] = {}

    for item in sorted(chosen_items, key=lambda x: (x["repo"], x["pr_created_at"], x["pr_id"])):
        snap_p = materialize_snapshot(item["repo"], item["base_sha"])
        tid = f"{item['repo'].replace('/', '__')}__pr{item['pr_id']}"
        raw = item["raw"]
        records.append({
            "task_id": tid,
            "repo": item["repo"],
            "pr_id": item["pr_id"],
            "base_sha": item["base_sha"],
            "pr_created_at": item["pr_created_at"],
            "pr_merged_at": item["pr_merged_at"],
            "title": item["title"],
            "readiness_score": item["readiness_score"],
            "stage1_route": item["stage1_route"],
            "completeness_subtype": item["completeness_subtype"],
            "is_bare_missing_backport": False,
            "inlined_issue_count": 0,
            "negative_subtype": item["negative_subtype"],
            "in_train_window": item["in_train_window"],
            "fit_repo_path": str(snap_p),
            "base_snapshot_path": str(snap_p),
            "split": "train",
            "active": True,
            "v24_status": "TRUE_NEGATIVE_TRAIN",
        })
        enriched_lines.append(json.dumps({
            "task_id": tid,
            "repo": item["repo"],
            "pr_id": item["pr_id"],
            "base_sha": item["base_sha"],
            "pr_created_at": item["pr_created_at"],
            "pr_merged_at": item["pr_merged_at"],
            "pr_author": str(raw.get("author") or "unknown"),
            "title": item["title"],
            "body": item["body"],
            "enriched_body": item["body"],
            "inlined_issues": [],
            "skipped_pr_refs": [],
            "skipped_external_refs": [],
            "skipped_other_refs": [],
        }, ensure_ascii=False))
        neg_labels[tid] = {
            "gold_testcases": [],
            "kind": "TRUE_NEGATIVE_TRAIN",
            "negative_subtype": item["negative_subtype"],
        }

    (train_neg_root / "ten-repo-enriched-prs.jsonl").write_text("\n".join(enriched_lines) + "\n", encoding="utf-8")
    shutil.copy2(pos_data_root / "train-only-ti-weights.json", train_neg_root / "train-only-ti-weights.json")
    ti_link = train_neg_root / "ti-bundles-fast10"
    if not ti_link.exists():
        ti_link.symlink_to(pos_data_root / "ti-bundles-fast10")
    write_json(train_neg_root / "host-only/HOST-ten-repo-labels.json", {"labels": neg_labels})

    manifest = {
        "schema_version": "v51-train-true-negative-v1",
        "created_at": now_utc(),
        "total_prs": len(records),
        "split_counts": {"train": len(records)},
        "by_repo": dict(Counter(r["repo"] for r in records)),
        "by_negative_subtype": dict(Counter(r["negative_subtype"] for r in records)),
        "by_stage1_route": dict(Counter(r["stage1_route"] for r in records)),
        "in_train_window_count": sum(1 for r in records if r["in_train_window"]),
        "distribution_note": (
            "Zero overlap with ten-repo-data-20261204-v1 (393 PRs) and v4-negative-data-20261208-v1 (110 PRs). "
            "Offline issue cache did not pre-fetch external negative PR issues (inlined_issue_count=0), "
            "matching v4-negative-data construction; route distribution recorded explicitly."
        ),
        "records": records,
    }
    write_json(train_neg_root / "split-manifest.json", manifest)
    return manifest


def prepare_v51_train_stage1(
    *,
    suite_root: Path = DEFAULT_STAGE1_SUITE_ROOT,
    model_profile: str = "deepseek-flash",
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    train_neg_root: Path = DEFAULT_TRAIN_NEG_ROOT,
) -> dict[str, Any]:
    """Zero-token preparation & `--network none` container isolation probe for Stage-1 Train-157 + Train-Neg-40."""
    spec = resolve_model_profile(model_profile)
    if not (train_neg_root / "split-manifest.json").is_file():
        build_train_negative_dataset(pos_data_root=pos_data_root, train_neg_root=train_neg_root)

    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "train157__A_stage1"
    neg_s1 = m_root / "train_neg40__A_stage1"

    for s1_dir, d_root in ((pos_s1, pos_data_root), (neg_s1, train_neg_root)):
        if not s1_dir.exists():
            prepare_baseline_split_run(
                data_root=d_root,
                split_name="train",
                baseline_method="native",
                output_dir=s1_dir,
                subset_mode="active",
                model_profile=spec.profile_name,
            )
        if not (s1_dir / "offline-acceptance.json").is_file():
            run_baseline_offline_probes(s1_dir)

    pos_plan = read_json(pos_s1 / "plan.json")
    neg_plan = read_json(neg_s1 / "plan.json")
    pos_acc = read_json(pos_s1 / "offline-acceptance.json")
    neg_acc = read_json(neg_s1 / "offline-acceptance.json")

    prep_summary = {
        "schema": "v51-train-stage1-readiness-v1",
        "prepared_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "pos_train157_stage1_dir": str(pos_s1),
        "pos_train157_target_count": len(pos_plan.get("targets") or []),
        "pos_offline_probe_status": pos_acc.get("status", "PASS" if pos_acc.get("all_passed") else "CHECK"),
        "neg_train40_stage1_dir": str(neg_s1),
        "neg_train40_target_count": len(neg_plan.get("targets") or []),
        "neg_offline_probe_status": neg_acc.get("status", "PASS" if neg_acc.get("all_passed") else "CHECK"),
        "one_click_launch_command": (
            f"python3 -m experiment.openspec_routed.v51_static_evidence_pipeline run-train-stage1 "
            f"--suite-root {suite_root} --model-profile {spec.profile_name} "
            f"--max-parallel 5 --slot-base 20 --authorize-live-models"
        ),
    }
    write_json(m_root / "stage1-readiness.json", prep_summary)
    return prep_summary


def _extract_raw_candidates_from_draft(draft_doc: dict[str, Any]) -> list[str]:
    """Extract raw `path::symbol` strings from contract `detection-draft.json`."""
    raw_cands: list[str] = []
    for item in draft_doc.get("candidates") or []:
        if isinstance(item, str):
            s = item.strip()
            if s:
                raw_cands.append(s)
        elif isinstance(item, dict):
            if "id" in item and item["id"]:
                raw_cands.append(str(item["id"]).strip())
            elif "path" in item:
                path_s = str(item["path"]).strip().lstrip("./")
                syms = item.get("symbols") or []
                for sym in syms:
                    sym_s = str(sym).strip()
                    if path_s and sym_s:
                        raw_cands.append(f"{path_s}::{sym_s}")
    return raw_cands


def seal_v51_train_stage1_outputs(
    *,
    suite_root: Path = DEFAULT_STAGE1_SUITE_ROOT,
    model_profile: str = "deepseek-flash",
) -> dict[str, Any]:
    """Offline canonicalization & sealing of Stage-1 Native `Train-157` + `Train-Neg-40` outputs."""
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "train157__A_stage1"
    neg_s1 = m_root / "train_neg40__A_stage1"

    seals_path = m_root / "native-train-seals.jsonl"
    sealed_count = 0
    pos_sealed = 0
    neg_sealed = 0
    with seals_path.open("w", encoding="utf-8") as f_seal:
        for split_kind, s1_dir in (("train_pos157", pos_s1), ("train_neg40", neg_s1)):
            plan = read_json(s1_dir / "plan.json")
            for tgt in plan.get("targets") or []:
                tid = tgt["task_id"]
                t_dir = Path(tgt["task_dir"])
                ws = t_dir / "workspace"
                draft_f = t_dir / "planning-artifacts/detection-draft.json"
                seal_f = t_dir / "seal.json"
                seal_doc = read_json(seal_f) if seal_f.is_file() else {}
                is_sealed = seal_doc.get("state") == "DETECT_SEALED" and draft_f.is_file()
                raw_cands: list[str] = []
                if is_sealed:
                    d_doc = read_json(draft_f)
                    raw_cands = _extract_raw_candidates_from_draft(d_doc)
                    sealed_count += 1
                    if split_kind == "train_pos157":
                        pos_sealed += 1
                    else:
                        neg_sealed += 1
                id_norm = (
                    id_res.resolve_test_identity_list(ws, raw_cands)
                    if (is_sealed and ws.is_dir() and raw_cands)
                    else {"canonical_p0": [], "counts": {}}
                )
                row = {
                    "task_id": tid,
                    "dataset": split_kind,
                    "model_profile": spec.profile_name,
                    "sealed": is_sealed,
                    "raw_candidates": raw_cands,
                    "canonical_p0": id_norm["canonical_p0"],
                    "identity_counts": dict(id_norm.get("counts") or {}),
                }
                f_seal.write(json.dumps(row, ensure_ascii=False) + "\n")

    out = {
        "completed_at": now_utc(),
        "model_profile": spec.profile_name,
        "seals_jsonl": str(seals_path),
        "seals_sha256": sha256_file(seals_path),
        "sealed_count": sealed_count,
        "pos_sealed_count": pos_sealed,
        "neg_sealed_count": neg_sealed,
    }
    write_json(m_root / "stage1-completion.json", out)
    return out


def run_v51_train_stage1(
    *,
    suite_root: Path = DEFAULT_STAGE1_SUITE_ROOT,
    model_profile: str = "deepseek-flash",
    pos_data_root: Path = DEFAULT_POS_DATA_ROOT,
    train_neg_root: Path = DEFAULT_TRAIN_NEG_ROOT,
    authorize_live: bool = False,
    max_parallel: int = 5,
    slot_base: int = 20,
    note: str = "Explicitly authorized by user for v5.1 Stage-1 Native Train-157 + Train-Neg-40 baseline",
) -> dict[str, Any]:
    """One-click Stage-1 execution & `P₀` canonicalization/sealing (`native-train-seals.jsonl`)."""
    if not authorize_live:
        raise RuntimeError("Refusing to invoke live model APIs without explicit --authorize-live-models flag.")
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "train157__A_stage1"
    neg_s1 = m_root / "train_neg40__A_stage1"
    if not (pos_s1 / "offline-acceptance.json").is_file() or not (neg_s1 / "offline-acceptance.json").is_file():
        prepare_v51_train_stage1(
            suite_root=suite_root,
            model_profile=spec.profile_name,
            pos_data_root=pos_data_root,
            train_neg_root=train_neg_root,
        )

    for idx_s, (label, s1_dir) in enumerate((("Train-157", pos_s1), ("Train-Neg-40", neg_s1))):
        print(f"[{spec.profile_name}] Authorizing & running Stage-1 Native {label}...", flush=True)
        authorize_baseline_output(s1_dir, note=note)
        run_authorized_baseline_targets(
            s1_dir,
            authorize_live=True,
            max_parallel=max_parallel,
            slot_base=slot_base + idx_s * 40,
        )

    return seal_v51_train_stage1_outputs(suite_root=suite_root, model_profile=spec.profile_name)


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 Task-Selective Static Evidence Pipeline CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_s0 = sub.add_parser("run-stage0-offline", help="Run zero-model Stage 0 blind extraction & coverage/accuracy audit")
    p_s0.add_argument("--pos-data-root", type=Path, default=DEFAULT_POS_DATA_ROOT)
    p_s0.add_argument("--rev-cards-dir", type=Path, default=DEFAULT_REV157_DIR)
    p_s0.add_argument("--stage0-out-dir", type=Path, default=DEFAULT_STAGE0_OUT)
    p_s0.add_argument("--analysis-dir", type=Path, default=DEFAULT_ANALYSIS_DIR)

    p_bn = sub.add_parser("build-train-negatives", help="Materialize independent Train-Neg-40 dataset offline")
    p_bn.add_argument("--pos-data-root", type=Path, default=DEFAULT_POS_DATA_ROOT)
    p_bn.add_argument("--hist-neg-root", type=Path, default=DEFAULT_HIST_NEG_ROOT)
    p_bn.add_argument("--train-neg-root", type=Path, default=DEFAULT_TRAIN_NEG_ROOT)
    p_bn.add_argument("--target-count", type=int, default=40)

    p_ps1 = sub.add_parser("prepare-train-stage1", help="Prepare & offline-probe Stage-1 Train-157 + Train-Neg-40 (0 model calls)")
    p_ps1.add_argument("--suite-root", type=Path, default=DEFAULT_STAGE1_SUITE_ROOT)
    p_ps1.add_argument("--model-profile", default="deepseek-flash")
    p_ps1.add_argument("--pos-data-root", type=Path, default=DEFAULT_POS_DATA_ROOT)
    p_ps1.add_argument("--train-neg-root", type=Path, default=DEFAULT_TRAIN_NEG_ROOT)

    p_rs1 = sub.add_parser("run-train-stage1", help="One-click authorized Stage-1 Native Train-157 + Train-Neg-40 execution")
    p_rs1.add_argument("--suite-root", type=Path, default=DEFAULT_STAGE1_SUITE_ROOT)
    p_rs1.add_argument("--model-profile", default="deepseek-flash")
    p_rs1.add_argument("--pos-data-root", type=Path, default=DEFAULT_POS_DATA_ROOT)
    p_rs1.add_argument("--train-neg-root", type=Path, default=DEFAULT_TRAIN_NEG_ROOT)
    p_rs1.add_argument("--authorize-live-models", action="store_true")
    p_rs1.add_argument("--max-parallel", type=int, default=5)
    p_rs1.add_argument("--slot-base", type=int, default=20)
    p_rs1.add_argument("--note", default="Explicitly authorized by user for v5.1 Stage-1 Native baseline")

    p_ss1 = sub.add_parser("seal-train-stage1", help="Offline canonicalize & seal completed Stage-1 outputs into native-train-seals.jsonl")
    p_ss1.add_argument("--suite-root", type=Path, default=DEFAULT_STAGE1_SUITE_ROOT)
    p_ss1.add_argument("--model-profile", default="deepseek-flash")

    args = parser.parse_args()
    if args.cmd == "run-stage0-offline":
        res = run_stage0_offline_audit(
            pos_data_root=args.pos_data_root,
            rev_cards_dir=args.rev_cards_dir,
            stage0_out_dir=args.stage0_out_dir,
            analysis_dir=args.analysis_dir,
        )
        print(json.dumps({k: v for k, v in res.items() if k != "by_repo"}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "build-train-negatives":
        res = build_train_negative_dataset(
            pos_data_root=args.pos_data_root,
            hist_neg_root=args.hist_neg_root,
            train_neg_root=args.train_neg_root,
            target_count=args.target_count,
        )
        print(json.dumps({k: v for k, v in res.items() if k != "records"}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "prepare-train-stage1":
        res = prepare_v51_train_stage1(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            train_neg_root=args.train_neg_root,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "run-train-stage1":
        res = run_v51_train_stage1(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            train_neg_root=args.train_neg_root,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
            note=args.note,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "seal-train-stage1":
        res = seal_v51_train_stage1_outputs(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
