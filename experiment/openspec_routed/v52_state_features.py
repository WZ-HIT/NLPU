"""v5.2 Phase 0 (T11a-T11c): Dual-model attribution & isomorphic tri-dimensional state features.

Builds three strictly separated artifacts from sealed v5.1.5 T10b runs and zero-oracle public caches:
1. `v52-inference-features.csv`: Pure inference-time tri-dimensional state features
   `z = (c_req, tau_maint, s_P0)` computed identically across `train_pos157` and `train_neg40`
   solely from `(task.md, base source-index, public-features, prompt-manifest, Stage-1 trajectory, P0)`.
   Contains ZERO gold labels, ZERO partition/dataset flags, ZERO historical `proposal.md` tags,
   and ZERO missing (`NaN`/empty) cells.
2. `v52-diag-metadata.csv`: Offline diagnostic metadata (`dataset`, `is_pilot_28`,
   `route2_hist_diag` from historical v2.4 `proposal.md`, `c2_triggered`), physically separated
   and prohibited from entering any v5.2 gate or router.
3. `v52-host-targets.csv` + `t11a-*.csv/md`: Host-only per-arm supervision targets (`Delta F1_actual`,
   method transitions) and dual-model mechanism attribution tables (`F_*`, `CLAUSE_*`, `|Add|` buckets,
   and state heterogeneity).

Zero live model calls (`live_model_calls_made == 0`).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .scorer import score_pr_text

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence.source_index import PORTABLE_TEST_RE, build_or_load_source_index  # type: ignore
from public_static_evidence.task_clues import extract_task_clues  # type: ignore

V52_FEATURE_SCHEMA_VERSION = "v52-phase0-tri-state-v1"

DEFAULT_SEALED_DIR = Path("/data2/wangzuohit/NLPU-experiments/v515-t10b-full-q9AwhXoR/handoff-full/sealed")
DEFAULT_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1")
DEFAULT_PUBLIC_FEATURES = Path("/data2/wangzuohit/NLPU-experiments/v515-cache-review-OH52bRbk/cold/public-features.jsonl")
DEFAULT_SOURCE_INDEX_CACHE = Path("/data2/wangzuohit/NLPU-experiments/v515-cache-review-OH52bRbk/cold/source-index-cache")
DEFAULT_PROMPT_MANIFEST = Path("/data2/wangzuohit/NLPU-experiments/v515-t9b2-sG5kIMk1/public/t9b2/prompt-manifest.jsonl")
DEFAULT_HISTORY_CSV = Path(
    "/home/wangzuohit/NLPU/experiment-artifacts/analysis/v51-next-20261217-v1/v515-t10b-ds-full-20261221/history.csv"
)
DEFAULT_OUTPUT_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-phase0")

_NEW_FEATURE_RE = re.compile(
    r"\b(add\s+support\s+for|adds?\s+new|introduce[sd]?|implement[sd]?|"
    r"new\s+(?:feature|function|method|class|option|parameter|module|hook|setting|api|command|filter))\b",
    re.IGNORECASE,
)
_BUGFIX_RE = re.compile(
    r"\b(fix|fixes|fixed|bug|bugfix|regression|crash|crashes|incorrect|wrong|broken|"
    r"error\s+when|fails?\s+when|raises?\s+unexpected|handle\s+missing)\b",
    re.IGNORECASE,
)
_P2_INTERFACE_RE = re.compile(
    r"\b(signature|parameter|argument|kwarg|keyword[- ]only|positional|default\s+value|"
    r"deprecat\w*|rename[sd]?|alias|mock|monkeypatch|typing|overload|return\s+tuple)\b",
    re.IGNORECASE,
)
_T1_TEST_MAINT_RE = re.compile(
    r"\b(parametrize|parameterize|test\s+suite|flaky|refactor\s+test|split\s+test|"
    r"test\s+helper|assertion|test_[\w]+)\b",
    re.IGNORECASE,
)
_T2_ENV_FIXTURE_RE = re.compile(
    r"\b(fixture|conftest|skipif|xfail|pytest\.mark|importorskip|environment\s+variable|"
    r"python\s*3\.\d+|windows|macos|darwin|platform|version\s+check|backend)\b",
    re.IGNORECASE,
)
_UNEXPANDED_REF_RE = re.compile(
    r"\b(?:fixes|closes|resolves|see|refs?)\s+#(\d+)\b",
    re.IGNORECASE,
)


def task_repo_slash(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}/{parts[1]}" if len(parts) >= 2 else task_id


def parse_public_task_markdown(task_markdown: str) -> dict[str, Any]:
    """Deterministically parse public `experiment-inputs/task.md` sections without host metadata."""
    m_title = re.search(r"^## Title\s*\n(.*?)(?=^## |\Z)", task_markdown, flags=re.M | re.S)
    title = m_title.group(1).strip() if m_title else ""
    m_body = re.search(r"^## Body\s*\n(.*?)(?=^## Referenced |\Z)", task_markdown, flags=re.M | re.S)
    body = m_body.group(1).strip() if m_body else ""
    m_ref = re.search(r"^## Referenced[^\n]*\n(.*)\Z", task_markdown, flags=re.M | re.S)

    inlined_issues: list[dict[str, Any]] = []
    if m_ref:
        ref_txt = m_ref.group(1).strip()
        parts = re.split(r"^### Issue[^\n]*\n", ref_txt, flags=re.M)
        chunks = parts[1:] if len(parts) > 1 else ([ref_txt] if ref_txt else [])
        for chunk in chunks:
            c = chunk.strip()
            if c:
                lines = c.splitlines()
                inlined_issues.append({
                    "title": lines[0].strip(),
                    "body": "\n".join(lines[1:]).strip() if len(lines) > 1 else c,
                })

    skipped_refs: list[dict[str, Any]] = []
    if not inlined_issues:
        for m in _UNEXPANDED_REF_RE.finditer(f"{title}\n{body}"):
            skipped_refs.append({"number": int(m.group(1)), "kind": "unexpanded_ref"})

    return {
        "title": title,
        "body": body,
        "inlined_issues": inlined_issues,
        "skipped_refs": skipped_refs,
    }


def load_cached_source_index_payload(
    *,
    tree_sha256: str,
    workspace_dir: Path,
    cache_dir: Path,
) -> dict[str, Any]:
    """Load precomputed `source-index-<tree_sha[:24]>.json` or build via `build_or_load_source_index`."""
    if tree_sha256:
        disk_f = cache_dir / f"source-index-{tree_sha256[:24]}.json"
        if disk_f.is_file():
            data = json.loads(disk_f.read_text(encoding="utf-8"))
            if "tests_by_called_leaf_lower" not in data:
                by_leaf: dict[str, set[str]] = defaultdict(set)
                tfiles = data.get("test_files") or {}
                for t in data.get("all_tests") or []:
                    tid = t["test_id"]
                    t_helpers = (tfiles.get(t["rel_path"]) or {}).get("helpers") or {}
                    for lf in t.get("called_leaves") or []:
                        by_leaf[lf.lower()].add(tid)
                        h_rec = t_helpers.get(lf) or (
                            t_helpers.get(f"{t['class_name']}.{lf}") if t.get("class_name") else None
                        )
                        if h_rec:
                            for h_lf in h_rec.get("called_leaves") or []:
                                by_leaf[h_lf.lower()].add(tid)
                data["tests_by_called_leaf_lower"] = {k: sorted(v) for k, v in by_leaf.items()}
            return data

    idx = build_or_load_source_index(workspace_dir, cache_dir=cache_dir, use_disk_cache=True)
    return {
        "tree_sha256": idx.tree_sha256,
        "file_hashes": idx.file_hashes,
        "prod_by_leaf_lower": idx.prod_by_leaf_lower,
        "fixtures_by_name": idx.fixtures_by_name,
        "test_files": idx.test_files,
        "conftest_files": idx.conftest_files,
        "all_tests": idx.all_tests,
        "tests_by_called_leaf_lower": idx.tests_by_called_leaf_lower,
    }


def summarize_stage1_trajectory(
    agent_jsonl_path: Path | None,
    displayed_candidate_ids: list[str],
) -> dict[str, float]:
    """Extract purely public Stage-1 search coverage statistics from `output/agent.jsonl`."""
    top8_files = sorted({cid.split("::", 1)[0] for cid in displayed_candidate_ids if "::" in cid})
    if agent_jsonl_path is None or not agent_jsonl_path.is_file():
        return {
            "s1_event_count": 0.0,
            "s1_inspected_any_test_file": 0.0,
            "s1_read_top8_file_ratio": 0.0,
        }
    raw_txt = agent_jsonl_path.read_text(encoding="utf-8", errors="replace")
    event_count = sum(1 for ln in raw_txt.splitlines() if ln.strip())
    inspected_test = 1.0 if re.search(r"(?:tests?/|test_[A-Za-z0-9_]+\.py|[A-Za-z0-9_]+_test\.py)", raw_txt) else 0.0
    if not top8_files:
        read_ratio = 0.0
    else:
        hits = 0
        for fp in top8_files:
            bname = Path(fp).name
            if fp in raw_txt or bname in raw_txt:
                hits += 1
        read_ratio = hits / len(top8_files)
    return {
        "s1_event_count": float(event_count),
        "s1_inspected_any_test_file": inspected_test,
        "s1_read_top8_file_ratio": round(read_ratio, 6),
    }


def extract_single_task_inference_features(
    *,
    model: str,
    task_id: str,
    task_markdown: str,
    canonical_p0: list[str],
    d_feature_rows: list[dict[str, Any]],
    displayed_candidate_ids: list[str],
    manifest_row: dict[str, Any],
    source_index: dict[str, Any],
    stage1_agent_jsonl_path: Path | None = None,
) -> dict[str, Any]:
    """Compute zero-leakage tri-dimensional state features for a single `(model, task_id)`."""
    parsed_md = parse_public_task_markdown(task_markdown)
    sc = score_pr_text(
        parsed_md["title"],
        parsed_md["body"],
        inlined_issues=parsed_md["inlined_issues"],
    )
    r1_code = sc["stage1_route"][:2]  # "1A" | "1B" | "1C"
    clues = extract_task_clues(task_markdown)

    # Index D rows
    d_by_id = {str(r["test_id"]): r for r in d_feature_rows}
    top8_rows = [d_by_id[cid] for cid in displayed_candidate_ids if cid in d_by_id]
    p0_set = set(canonical_p0)
    p0_files = {cid.split("::", 1)[0] for cid in p0_set if "::" in cid}
    unselected_top8 = [r for r in top8_rows if str(r["test_id"]) not in p0_set]

    # Source-index lookups (pure pre-task base snapshot)
    file_hashes: dict[str, str] = source_index.get("file_hashes") or {}
    prod_by_leaf: dict[str, list[dict[str, Any]]] = source_index.get("prod_by_leaf_lower") or {}
    fixtures_by_name: dict[str, list[dict[str, Any]]] = source_index.get("fixtures_by_name") or {}
    called_by_leaf: dict[str, list[str]] = source_index.get("tests_by_called_leaf_lower") or {}

    explicit_paths = [str(x["path"]) for x in clues.explicit_paths]
    prod_paths = [p for p in explicit_paths if not PORTABLE_TEST_RE.search(p)]
    test_paths = [p for p in explicit_paths if PORTABLE_TEST_RE.search(p)]

    def _path_exists(p: str) -> bool:
        if p in file_hashes:
            return True
        return any(k.endswith(f"/{p}") or k == p for k in file_hashes)

    existing_path_hits = sum(1 for p in explicit_paths if _path_exists(p))
    path_exists_ratio = (existing_path_hits / len(explicit_paths)) if explicit_paths else 0.0
    has_missing_explicit_path = 1 if (explicit_paths and existing_path_hits < len(explicit_paths)) else 0

    raw_syms = [str(x["symbol"]) for x in clues.explicit_symbols]
    non_test_syms = [
        s for s in raw_syms
        if not s.rsplit(".", 1)[-1].startswith("test_")
        and not s.rsplit(".", 1)[-1].startswith("Test")
    ]
    prod_def_hits = 0
    prod_with_defaults_hits = 0
    called_by_test_hits = 0
    fixture_name_hits = 0
    missing_backtick_prod_sym = 0

    for s_entry in clues.explicit_symbols:
        sym = str(s_entry["symbol"])
        leaf = sym.rsplit(".", 1)[-1]
        leaf_low = leaf.lower()
        if leaf in fixtures_by_name:
            fixture_name_hits += 1
        if leaf.startswith("test_") or leaf.startswith("Test"):
            continue
        p_defs = prod_by_leaf.get(leaf_low) or []
        if p_defs:
            prod_def_hits += 1
            if any(bool(d.get("defaults")) for d in p_defs):
                prod_with_defaults_hits += 1
        elif s_entry.get("source") in ("backtick_call", "call_expr") and len(leaf) >= 4:
            missing_backtick_prod_sym += 1
        if called_by_leaf.get(leaf_low):
            called_by_test_hits += 1

    n_nt_syms = len(non_test_syms)
    existing_prod_def_ratio = (prod_def_hits / n_nt_syms) if n_nt_syms > 0 else 0.0
    called_by_tests_ratio = (called_by_test_hits / n_nt_syms) if n_nt_syms > 0 else 0.0

    # Lexical intent signals from title + first 400 chars of body
    head_text = f"{parsed_md['title']}\n{parsed_md['body'][:400]}"
    has_bugfix_lex = 1 if _BUGFIX_RE.search(head_text) else 0
    has_new_feat_lex = 1 if (_NEW_FEATURE_RE.search(head_text) and not has_bugfix_lex) else 0
    full_public_text = f"{parsed_md['title']}\n{parsed_md['body']}"

    # Top-8 & P0 collision / support statistics
    def _is_direct_call(r: dict[str, Any]) -> bool:
        return bool(r.get("ep_symbol_call")) or (
            str(r.get("a_target_call_match")) in ("exact_prod_binding", "callee_leaf_match", "helper_forwarded")
        )

    def _is_closed_call_assert(r: dict[str, Any]) -> bool:
        has_assert = (
            (int(r.get("fact_count_02") or 0) + int(r.get("fact_count_03") or 0)) > 0
            or bool(r.get("a_local_assertion"))
            or bool(r.get("a_shared_check_only"))
        )
        return _is_direct_call(r) and has_assert

    raw_scores_top8 = sorted((float(r.get("raw_score") or 0.0) for r in top8_rows), reverse=True)
    top8_max_raw = raw_scores_top8[0] if raw_scores_top8 else 0.0
    top8_mean_raw = (sum(raw_scores_top8) / len(raw_scores_top8)) if raw_scores_top8 else 0.0
    top8_gap_raw = (raw_scores_top8[0] - raw_scores_top8[1]) if len(raw_scores_top8) >= 2 else top8_max_raw

    top8_exact_prod = sum(1 for r in top8_rows if r.get("a_target_call_match") == "exact_prod_binding")
    top8_direct_call = sum(1 for r in top8_rows if _is_direct_call(r))
    top8_lexical_only = sum(1 for r in top8_rows if r.get("a_target_call_match") in ("lexical_only", "none"))
    top8_closed = sum(1 for r in top8_rows if _is_closed_call_assert(r))
    top8_param_table = sum(1 for r in top8_rows if r.get("a_case_table_owner") == "parametrize_table")
    top8_shared_helper = sum(1 for r in top8_rows if bool(r.get("a_shared_check_only")))
    top8_omitted_default = sum(
        1 for r in top8_rows if bool(r.get("b_has_omitted_default")) or bool(r.get("b_has_omitted_task_kwarg"))
    )
    top8_mock_or_warn = sum(
        1 for r in top8_rows
        if bool(r.get("has_mock_interception")) or str(r.get("b_warning_capture_mode", "none")) != "none"
    )
    top8_guard_or_fixture = sum(
        1 for r in top8_rows
        if bool(r.get("ep_env_guard"))
        or str(r.get("b_guard_applies", "none")) != "none"
        or int(r.get("fact_count_04") or 0) > 0
        or str(r.get("b_fixture_scope_match", "")) == "resolved_local_or_conftest"
    )

    unsel_max_raw = max((float(r.get("raw_score") or 0.0) for r in unselected_top8), default=0.0)
    unsel_exact_prod = sum(1 for r in unselected_top8 if r.get("a_target_call_match") == "exact_prod_binding")
    unsel_closed = sum(1 for r in unselected_top8 if _is_closed_call_assert(r))
    unsel_uncov_callee = sum(1 for r in unselected_top8 if bool(r.get("a_p0_uncovered_callee")))
    unsel_uncov_axis = sum(1 for r in unselected_top8 if bool(r.get("a_p0_uncovered_axis")))
    unsel_uncov_assert = sum(1 for r in unselected_top8 if bool(r.get("a_p0_uncovered_assert_dim")))
    unsel_same_file_p0 = sum(
        1 for r in unselected_top8 if str(r["test_id"]).split("::", 1)[0] in p0_files
    )

    p0_count = len(canonical_p0)
    p0_in_d = [d_by_id[cid] for cid in canonical_p0 if cid in d_by_id]
    p0_supported = sum(
        1 for r in p0_in_d
        if _is_direct_call(r) or bool(r.get("ep_explicit_file")) or bool(r.get("ep_symbol_name"))
    )
    p0_supported_ratio = (p0_supported / p0_count) if p0_count > 0 else 0.0
    p0_weak_count = p0_count - p0_supported
    p0_in_top8_count = sum(1 for cid in canonical_p0 if cid in set(displayed_candidate_ids))

    # Layer-2 inference-time maintenance evolution scores (`P1 / P2 / T1 / T2`)
    r2_p1_score = (
        1.5 * float(len(clues.boundary_predicates) > 0)
        + 1.0 * float(len(clues.result_dimensions) > 0)
        + 1.0 * float(has_bugfix_lex)
        + 0.4 * float(top8_closed)
        + 0.3 * float(top8_exact_prod)
    )
    r2_p2_score = (
        1.5 * float(bool(_P2_INTERFACE_RE.search(full_public_text)))
        + 1.2 * float(len(clues.explicit_kwargs) > 0)
        + 1.0 * float(prod_with_defaults_hits > 0 and top8_omitted_default > 0)
        + 0.5 * float(top8_mock_or_warn)
        + 0.3 * float(top8_omitted_default)
    )
    r2_t1_score = (
        2.0 * float(len(test_paths) > 0)
        + 1.2 * float(bool(_T1_TEST_MAINT_RE.search(full_public_text)))
        + 0.4 * float(top8_param_table)
        + 0.4 * float(top8_shared_helper)
    )
    r2_t2_score = (
        1.8 * float(bool(_T2_ENV_FIXTURE_RE.search(full_public_text)))
        + 1.5 * float(fixture_name_hits > 0)
        + 1.2 * float(len(clues.backends_and_guards) > 0)
        + 0.4 * float(top8_guard_or_fixture)
    )

    # Deterministic primary evolution class
    spec_candidates = [
        ("T2", r2_t2_score, 3),
        ("P2", r2_p2_score, 2),
        ("T1", r2_t1_score, 1),
    ]
    best_spec = max(spec_candidates, key=lambda x: (x[1], x[2]))
    if best_spec[1] >= 2.2 and best_spec[1] >= r2_p1_score - 0.3:
        route2_infer_primary = best_spec[0]
    else:
        route2_infer_primary = "P1"

    # Manifest static evidence profile
    rep_facts = manifest_row.get("rendered_repo_facts") or []
    cs_qs = manifest_row.get("rendered_cs_questions") or []
    f_tmpls = [str(f.get("template_id") or "") for f in rep_facts]
    nontrivial_f = [t for t in f_tmpls if t and t != "F_ASSERT_OPS"]
    has_param_f = any(t.startswith("F_INPUT_") or t.startswith("F_CMP_PARAM") or t == "F_CMP_TWO_STATIC_PARAM" for t in f_tmpls)
    has_owner_f = any(t.startswith("F_OWNERSHIP_") or t == "F_CMP_OWNERSHIP" for t in f_tmpls)
    has_cmp_f = any(t.startswith("F_CMP_") for t in f_tmpls)
    assert_ops_only = 1 if (len(f_tmpls) > 0 and len(nontrivial_f) == 0) else 0
    arm_bytes = manifest_row.get("arm_bytes") or {}

    s1_stats = summarize_stage1_trajectory(stage1_agent_jsonl_path, displayed_candidate_ids)

    return {
        "schema_version": V52_FEATURE_SCHEMA_VERSION,
        "model": model,
        "task_id": task_id,
        "repo": task_repo_slash(task_id),
        # Dimension 1: Requirement completeness
        "route1_completeness": r1_code,
        "r1_is_1A": 1 if r1_code == "1A" else 0,
        "r1_is_1B": 1 if r1_code == "1B" else 0,
        "r1_is_1C": 1 if r1_code == "1C" else 0,
        "r1_total_score": int(sc["total_score"]),
        "r1_d1_richness": int(sc["d1_richness"]),
        "r1_d2_anchors": int(sc["d2_anchors"]),
        "r1_d3_behavior": int(sc["d3_behavior"]),
        "r1_d4_boundedness": int(sc["d4_boundedness"]),
        "r1_prose_words": int(sc["metrics"]["clean_combined_prose_words"]),
        "r1_anchor_count": int(sc["metrics"]["anchor_count"]),
        "r1_has_code_snippet": 1 if sc["metrics"]["has_code_snippet"] else 0,
        "r1_inlined_issue_count": int(sc["metrics"]["inlined_issue_count"]),
        "r1_unexpanded_ref_count": len(parsed_md["skipped_refs"]),
        # Dimension 2: Inference-time maintenance evolution type
        "route2_infer_primary": route2_infer_primary,
        "r2_p1_behavior_score": round(r2_p1_score, 4),
        "r2_p2_interface_score": round(r2_p2_score, 4),
        "r2_t1_test_maint_score": round(r2_t1_score, 4),
        "r2_t2_env_fixture_score": round(r2_t2_score, 4),
        # Dimension 3: Initial draft state & empty-draft authenticity
        "p0_is_empty": 1 if p0_count == 0 else 0,
        "p0_is_single": 1 if p0_count == 1 else 0,
        "p0_is_multi": 1 if p0_count >= 2 else 0,
        "p0_count": p0_count,
        "p0_log1p": round(math.log1p(p0_count), 6),
        "p0_file_count": len(p0_files),
        "p0_in_d_count": len(p0_in_d),
        "p0_in_top8_count": p0_in_top8_count,
        "p0_supported_ratio": round(p0_supported_ratio, 6),
        "p0_weak_count": p0_weak_count,
        "clue_explicit_sym_count": len(raw_syms),
        "clue_non_test_sym_count": n_nt_syms,
        "clue_explicit_prod_path_count": len(prod_paths),
        "clue_explicit_test_path_count": len(test_paths),
        "pr_anchor_existing_prod_def_count": prod_def_hits,
        "pr_anchor_existing_prod_def_ratio": round(existing_prod_def_ratio, 6),
        "pr_anchor_called_by_tests_count": called_by_test_hits,
        "pr_anchor_called_by_tests_ratio": round(called_by_tests_ratio, 6),
        "pr_explicit_path_exists_ratio": round(path_exists_ratio, 6),
        "clue_has_missing_explicit_path": has_missing_explicit_path,
        "clue_missing_backtick_prod_sym_count": missing_backtick_prod_sym,
        "clue_new_feature_lex_flag": has_new_feat_lex,
        "clue_bugfix_lex_flag": has_bugfix_lex,
        # Candidate collision & uncovered gap signals
        "d_pool_size": len(d_feature_rows),
        "top8_count": len(top8_rows),
        "top8_max_raw_score": round(top8_max_raw, 6),
        "top8_mean_raw_score": round(top8_mean_raw, 6),
        "top8_top1_top2_raw_gap": round(top8_gap_raw, 6),
        "top8_exact_prod_call_count": top8_exact_prod,
        "top8_direct_or_helper_call_count": top8_direct_call,
        "top8_lexical_only_count": top8_lexical_only,
        "top8_closed_call_assert_count": top8_closed,
        "top8_param_table_count": top8_param_table,
        "top8_shared_helper_count": top8_shared_helper,
        "top8_omitted_default_count": top8_omitted_default,
        "top8_mock_or_warn_count": top8_mock_or_warn,
        "top8_guard_or_fixture_count": top8_guard_or_fixture,
        "unselected_top8_count": len(unselected_top8),
        "unselected_top8_max_raw_score": round(unsel_max_raw, 6),
        "unselected_top8_exact_prod_call_count": unsel_exact_prod,
        "unselected_top8_closed_call_assert_count": unsel_closed,
        "unselected_top8_uncovered_callee_count": unsel_uncov_callee,
        "unselected_top8_uncovered_axis_count": unsel_uncov_axis,
        "unselected_top8_uncovered_assert_dim_count": unsel_uncov_assert,
        "unselected_top8_same_file_as_p0_count": unsel_same_file_p0,
        # Stage-1 trajectory coverage
        "s1_event_count": int(s1_stats["s1_event_count"]),
        "s1_inspected_any_test_file": int(s1_stats["s1_inspected_any_test_file"]),
        "s1_read_top8_file_ratio": s1_stats["s1_read_top8_file_ratio"],
        # Manifest static evidence profile
        "manifest_repo_fact_count": len(f_tmpls),
        "manifest_nontrivial_repo_fact_count": len(nontrivial_f),
        "manifest_assert_ops_only": assert_ops_only,
        "manifest_has_param_fact": 1 if has_param_f else 0,
        "manifest_has_ownership_fact": 1 if has_owner_f else 0,
        "manifest_has_cmp_fact": 1 if has_cmp_f else 0,
        "manifest_cs_question_count": len(cs_qs),
        "manifest_s_bytes": int(arm_bytes.get("S") or 0),
        "manifest_s_repo_bytes": int(arm_bytes.get("S+Repo") or 0),
        "manifest_cs_bytes": int(arm_bytes.get("S+Repo+CS") or 0),
    }


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        path.write_text("", encoding="utf-8")
        return
    fieldnames = list(rows[0].keys())
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


def run_phase0_build(
    *,
    sealed_dir: Path = DEFAULT_SEALED_DIR,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
    history_csv: Path = DEFAULT_HISTORY_CSV,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
) -> dict[str, Any]:
    """Execute T11a, T11b, and T11c, writing separated inference, diagnostic, target, and attribution tables."""
    output_dir.mkdir(parents=True, exist_ok=True)
    models = ["deepseek-flash", "glm-5-3-flash"]

    # 1. Load public D features
    d_feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    tree_sha_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                r = json.loads(ln)
                mt = (str(r["model_profile"]), str(r["task_id"]))
                d_feats_by_mt[mt].append(r)
                if r.get("tree_sha256"):
                    tree_sha_by_tid[str(r["task_id"])] = str(r["tree_sha256"])

    # 2. Load T10b frozen prompt manifest (`ranker == "B0", k == 8`)
    manifest_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if not ln.strip():
                continue
            r = json.loads(ln)
            if str(r.get("ranker")) == "B0" and int(r.get("k") or 0) == 8:
                manifest_by_mt[(str(r["model"]), str(r["task_id"]))] = r
                if r.get("tree_sha256"):
                    tree_sha_by_tid[str(r["task_id"])] = str(r["tree_sha256"])

    # 3. Load historical diagnostic Layer-2 labels (strictly isolated into diag-metadata!)
    hist_by_tid: dict[str, dict[str, str]] = {}
    if history_csv.is_file():
        with history_csv.open("r", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                hist_by_tid[r["task_id"]] = r

    # 4. Load sealed task deltas & method transitions
    deltas_by_mt: dict[tuple[str, str], dict[str, str]] = {}
    with (sealed_dir / "paired-task-deltas.csv").open("r", encoding="utf-8") as fh:
        for r in csv.DictReader(fh):
            deltas_by_mt[(r["model"], r["task_id"])] = r

    transitions: list[dict[str, str]] = []
    with (sealed_dir / "t10c-method-transitions.csv").open("r", encoding="utf-8") as fh:
        transitions = list(csv.DictReader(fh))

    paired_runs_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in models:
        with (sealed_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    paired_runs_by_mt[(m, o["task_id"])] = o

    # 5. Cache source indices by `tree_sha256` across unique tasks
    src_idx_by_tree: dict[str, dict[str, Any]] = {}
    inference_rows: list[dict[str, Any]] = []
    diag_rows: list[dict[str, Any]] = []
    target_rows: list[dict[str, Any]] = []

    for m in models:
        m_s1 = stage1_root / m
        tgt_by_tid: dict[str, tuple[str, dict[str, Any]]] = {}
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            for t in read_json(m_s1 / sub / "plan.json").get("targets") or []:
                tgt_by_tid[t["task_id"]] = (sname, t)

        for (mm, tid), drow in sorted(deltas_by_mt.items()):
            if mm != m:
                continue
            pr_obj = paired_runs_by_mt.get((m, tid))
            if pr_obj is None:
                continue
            sname, tgt_meta = tgt_by_tid[tid]
            tdir = Path(tgt_meta["task_dir"])
            task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
            agent_jsonl = tdir / "output/agent.jsonl"
            t_sha = tree_sha_by_tid.get(tid, "")
            if t_sha not in src_idx_by_tree:
                src_idx_by_tree[t_sha] = load_cached_source_index_payload(
                    tree_sha256=t_sha,
                    workspace_dir=tdir / "workspace",
                    cache_dir=source_index_cache_dir,
                )
            s_idx = src_idx_by_tree[t_sha]
            man_row = manifest_by_mt.get((m, tid)) or {}
            disp_ids = list(man_row.get("displayed_candidate_ids") or [])
            canon_p0 = list(pr_obj.get("canonical_p0") or [])

            inf_feat = extract_single_task_inference_features(
                model=m,
                task_id=tid,
                task_markdown=task_md,
                canonical_p0=canon_p0,
                d_feature_rows=d_feats_by_mt.get((m, tid)) or [],
                displayed_candidate_ids=disp_ids,
                manifest_row=man_row,
                source_index=s_idx,
                stage1_agent_jsonl_path=agent_jsonl,
            )
            inference_rows.append(inf_feat)

            h_rec = hist_by_tid.get(tid) or {}
            diag_rows.append({
                "model": m,
                "task_id": tid,
                "repo": inf_feat["repo"],
                "dataset": sname,
                "wave": drow["wave"],
                "is_pilot_28": drow["is_pilot_28"],
                "is_zero_target_pos": drow["is_zero_target_pos"],
                "c2_triggered": drow["c2_triggered"],
                "route1_hist": h_rec.get("stage1") or "UNLABELED_NEG",
                "route2_hist_diag": h_rec.get("first_type") or "UNLABELED_NEG",
                "route2_hist_seq": h_rec.get("type_sequence") or "UNLABELED_NEG",
            })

            # Compute exact negative empty preservation per arm
            neg_clean_p0 = 1 if (sname == "train_neg40" and len(canon_p0) == 0) else 0
            neg_clean_arms = {}
            for arm_k, col_k in (
                ("R", "R"),
                ("L", "L"),
                ("S", "S"),
                ("S+Repo", "S_Repo"),
                ("S+Repo+CS", "S_Repo_CS"),
            ):
                p1_list = pr_obj["arms"][arm_k].get("p1") or []
                neg_clean_arms[col_k] = 1 if (sname == "train_neg40" and len(p1_list) == 0) else 0

            def _f(val: str) -> float:
                s = str(val).strip()
                return float(s) if s else 0.0

            target_rows.append({
                "model": m,
                "task_id": tid,
                "repo": inf_feat["repo"],
                "dataset": sname,
                "is_zero_target_pos": 1 if drow["is_zero_target_pos"] == "True" else 0,
                "gold_count": int(drow["gold_count"]),
                "p0_count": int(drow["p0_count"]),
                "f1_P0": _f(drow["f1_P0"]),
                "f1_R": _f(drow["f1_R"]),
                "df1_R": _f(drow["df1_R"]),
                "fn_rec_R": int(drow["fn_rec_R"]),
                "tp_lost_R": int(drow["tp_lost_R"]),
                "fp_rem_R": int(drow["fp_rem_R"]),
                "fp_add_R": int(drow["fp_add_R"]),
                "f1_L": _f(drow["f1_L"]),
                "df1_L": _f(drow["df1_L"]),
                "fn_rec_L": int(drow["fn_rec_L"]),
                "tp_lost_L": int(drow["tp_lost_L"]),
                "fp_rem_L": int(drow["fp_rem_L"]),
                "fp_add_L": int(drow["fp_add_L"]),
                "f1_S": _f(drow["f1_S"]),
                "df1_S": _f(drow["df1_S"]),
                "fn_rec_S": int(drow["fn_rec_S"]),
                "tp_lost_S": int(drow["tp_lost_S"]),
                "fp_rem_S": int(drow["fp_rem_S"]),
                "fp_add_S": int(drow["fp_add_S"]),
                "f1_S_Repo": _f(drow["f1_S_Repo"]),
                "df1_S_Repo": _f(drow["df1_S_Repo"]),
                "fn_rec_S_Repo": int(drow["fn_rec_S_Repo"]),
                "tp_lost_S_Repo": int(drow["tp_lost_S_Repo"]),
                "fp_rem_S_Repo": int(drow["fp_rem_S_Repo"]),
                "fp_add_S_Repo": int(drow["fp_add_S_Repo"]),
                "f1_S_Repo_CS": _f(drow["f1_S_Repo_CS"]),
                "df1_S_Repo_CS": _f(drow["df1_S_Repo_CS"]),
                "fn_rec_S_Repo_CS": int(drow["fn_rec_S_Repo_CS"]),
                "tp_lost_S_Repo_CS": int(drow["tp_lost_S_Repo_CS"]),
                "fp_rem_S_Repo_CS": int(drow["fp_rem_S_Repo_CS"]),
                "fp_add_S_Repo_CS": int(drow["fp_add_S_Repo_CS"]),
                "neg_clean_P0": neg_clean_p0,
                "neg_clean_R": neg_clean_arms["R"],
                "neg_clean_L": neg_clean_arms["L"],
                "neg_clean_S": neg_clean_arms["S"],
                "neg_clean_S_Repo": neg_clean_arms["S_Repo"],
                "neg_clean_S_Repo_CS": neg_clean_arms["S_Repo_CS"],
                "c2_triggered": 1 if drow["c2_triggered"] == "True" else 0,
            })

    inf_path = output_dir / "v52-inference-features.csv"
    diag_path = output_dir / "v52-diag-metadata.csv"
    tgt_path = output_dir / "v52-host-targets.csv"
    _write_csv(inf_path, inference_rows)
    _write_csv(diag_path, diag_rows)
    _write_csv(tgt_path, target_rows)

    # 6. Build T11a Dual-Model Attribution Tables
    inf_by_mt = {(r["model"], r["task_id"]): r for r in inference_rows}
    tgt_by_mt = {(r["model"], r["task_id"]): r for r in target_rows}
    diag_by_mt = {(r["model"], r["task_id"]): r for r in diag_rows}

    # 6a. Addition Cardinality & In-Table vs Out-of-Table Table (Both Models)
    card_rows: list[dict[str, Any]] = []
    for m in models:
        for arm in ("R", "L", "S", "S+Repo", "S+Repo+CS"):
            adds_per_task: dict[str, list[dict[str, str]]] = defaultdict(list)
            for tr in transitions:
                if tr["model"] != m or tr["arm"] != arm or tr["dataset"] != "train_pos157":
                    continue
                if tgt_by_mt.get((m, tr["task_id"]), {}).get("is_zero_target_pos") == 1:
                    continue
                if tr["transition"] in ("FN_to_TP", "NonTarget_to_FP"):
                    adds_per_task[tr["task_id"]].append(tr)
            # Note: verify exact transition labels in t10c-method-transitions.csv
            for bucket_lbl, pred_fn in (
                ("1", lambda n: n == 1),
                ("2", lambda n: n == 2),
                ("1_to_2", lambda n: 1 <= n <= 2),
                ("3_to_5", lambda n: 3 <= n <= 5),
                ("6_plus", lambda n: n >= 6),
                ("3_plus", lambda n: n >= 3),
                ("all_added", lambda n: n >= 1),
            ):
                tids = [t for t, lst in adds_per_task.items() if pred_fn(len(lst))]
                items = [x for t in tids for x in adds_per_task[t]]
                tp_in = tp_out = fp_in = fp_out = 0
                for x in items:
                    disp_set = set((manifest_by_mt.get((m, x["task_id"])) or {}).get("displayed_candidate_ids") or [])
                    is_in = x["method_id"] in disp_set
                    is_tp = x["transition"] == "FN_to_TP"
                    if is_tp and is_in:
                        tp_in += 1
                    elif is_tp and not is_in:
                        tp_out += 1
                    elif not is_tp and is_in:
                        fp_in += 1
                    else:
                        fp_out += 1
                tp_tot = tp_in + tp_out
                fp_tot = fp_in + fp_out
                card_rows.append({
                    "model": m,
                    "arm": arm,
                    "add_bucket": bucket_lbl,
                    "tasks_with_add": len(tids),
                    "tp_recovered": tp_tot,
                    "fp_added": fp_tot,
                    "precision_pct": round(tp_tot / (tp_tot + fp_tot) * 100, 2) if (tp_tot + fp_tot) else 0.0,
                    "tp_in_top8": tp_in,
                    "tp_out_top8": tp_out,
                    "fp_in_top8": fp_in,
                    "fp_out_top8": fp_out,
                })
    _write_csv(output_dir / "t11a-addition-cardinality.csv", card_rows)

    # 6b. Template-Level (`F_*` & `CLAUSE_*`) Attribution Table across Both Models
    tmpl_rows: list[dict[str, Any]] = []
    for m in models:
        pos_mts = [
            (m, r["task_id"])
            for r in target_rows
            if r["model"] == m and r["dataset"] == "train_pos157" and r["is_zero_target_pos"] == 0
        ]
        # Repo fact regime partition
        regimes = [
            ("repo_no_facts", lambda inf, man: inf["manifest_repo_fact_count"] == 0),
            ("repo_assert_ops_only", lambda inf, man: inf["manifest_assert_ops_only"] == 1),
            ("repo_has_nontrivial", lambda inf, man: inf["manifest_nontrivial_repo_fact_count"] > 0),
            ("repo_has_param_fact", lambda inf, man: inf["manifest_has_param_fact"] == 1),
            ("repo_has_ownership_fact", lambda inf, man: inf["manifest_has_ownership_fact"] == 1),
            ("repo_has_cmp_fact", lambda inf, man: inf["manifest_has_cmp_fact"] == 1),
            ("cs_zero_questions", lambda inf, man: inf["manifest_cs_question_count"] == 0),
            ("cs_has_questions", lambda inf, man: inf["manifest_cs_question_count"] > 0),
        ]
        # Plus individual CLAUSE_* templates
        all_clauses = sorted({
            str(q.get("clause_id"))
            for mt in pos_mts
            for q in ((manifest_by_mt.get(mt) or {}).get("rendered_cs_questions") or [])
            if q.get("clause_id")
        })
        for cl in all_clauses:
            regimes.append((
                f"clause:{cl}",
                lambda inf, man, _c=cl: any(
                    q.get("clause_id") == _c for q in (man.get("rendered_cs_questions") or [])
                ),
            ))
        for reg_name, reg_fn in regimes:
            sub = [
                mt for mt in pos_mts
                if reg_fn(inf_by_mt[mt], manifest_by_mt.get(mt) or {})
            ]
            if not sub:
                continue
            n = len(sub)
            f1_p0 = sum(tgt_by_mt[mt]["f1_P0"] for mt in sub) / n * 100
            f1_s = sum(tgt_by_mt[mt]["f1_S"] for mt in sub) / n * 100
            f1_sr = sum(tgt_by_mt[mt]["f1_S_Repo"] for mt in sub) / n * 100
            f1_cs = sum(tgt_by_mt[mt]["f1_S_Repo_CS"] for mt in sub) / n * 100
            tmpl_rows.append({
                "model": m,
                "regime": reg_name,
                "pos_tasks": n,
                "f1_P0_pct": round(f1_p0, 2),
                "f1_S_pct": round(f1_s, 2),
                "f1_S_Repo_pct": round(f1_sr, 2),
                "f1_S_Repo_CS_pct": round(f1_cs, 2),
                "delta_Repo_minus_S_pp": round(f1_sr - f1_s, 2),
                "delta_CS_minus_Repo_pp": round(f1_cs - f1_sr, 2),
                "fn_rec_S": sum(tgt_by_mt[mt]["fn_rec_S"] for mt in sub),
                "fn_rec_S_Repo": sum(tgt_by_mt[mt]["fn_rec_S_Repo"] for mt in sub),
                "fn_rec_S_Repo_CS": sum(tgt_by_mt[mt]["fn_rec_S_Repo_CS"] for mt in sub),
                "fp_add_S": sum(tgt_by_mt[mt]["fp_add_S"] for mt in sub),
                "fp_add_S_Repo": sum(tgt_by_mt[mt]["fp_add_S_Repo"] for mt in sub),
                "fp_add_S_Repo_CS": sum(tgt_by_mt[mt]["fp_add_S_Repo_CS"] for mt in sub),
                "tp_lost_S": sum(tgt_by_mt[mt]["tp_lost_S"] for mt in sub),
                "tp_lost_S_Repo": sum(tgt_by_mt[mt]["tp_lost_S_Repo"] for mt in sub),
                "tp_lost_S_Repo_CS": sum(tgt_by_mt[mt]["tp_lost_S_Repo_CS"] for mt in sub),
            })
    _write_csv(output_dir / "t11a-template-attribution.csv", tmpl_rows)

    # 6c. Tri-Dimensional State Heterogeneity Table
    het_rows: list[dict[str, Any]] = []
    for m in models:
        pos_mts = [
            (m, r["task_id"])
            for r in target_rows
            if r["model"] == m and r["dataset"] == "train_pos157" and r["is_zero_target_pos"] == 0
        ]
        slices: list[tuple[str, Any]] = [
            ("all_sealed_pos", lambda inf, dg: True),
            ("p0_empty", lambda inf, dg: inf["p0_is_empty"] == 1),
            ("p0_single", lambda inf, dg: inf["p0_is_single"] == 1),
            ("p0_multi", lambda inf, dg: inf["p0_is_multi"] == 1),
            ("r1_1A", lambda inf, dg: inf["route1_completeness"] == "1A"),
            ("r1_1B", lambda inf, dg: inf["route1_completeness"] == "1B"),
            ("r1_1C", lambda inf, dg: inf["route1_completeness"] == "1C"),
            ("r2_infer_P1", lambda inf, dg: inf["route2_infer_primary"] == "P1"),
            ("r2_infer_P2", lambda inf, dg: inf["route2_infer_primary"] == "P2"),
            ("r2_infer_T1", lambda inf, dg: inf["route2_infer_primary"] == "T1"),
            ("r2_infer_T2", lambda inf, dg: inf["route2_infer_primary"] == "T2"),
            ("r2_hist_P1", lambda inf, dg: dg["route2_hist_diag"] == "P1"),
            ("r2_hist_P2", lambda inf, dg: dg["route2_hist_diag"] == "P2"),
            ("r2_hist_T1", lambda inf, dg: dg["route2_hist_diag"] == "T1"),
            ("r2_hist_T2", lambda inf, dg: dg["route2_hist_diag"] == "T2"),
            ("cross_1A_inferP1", lambda inf, dg: inf["route1_completeness"] == "1A" and inf["route2_infer_primary"] == "P1"),
            ("cross_1B_inferP1", lambda inf, dg: inf["route1_completeness"] == "1B" and inf["route2_infer_primary"] == "P1"),
            ("cross_1A_empty", lambda inf, dg: inf["route1_completeness"] == "1A" and inf["p0_is_empty"] == 1),
            ("cross_1A_nonempty", lambda inf, dg: inf["route1_completeness"] == "1A" and inf["p0_is_empty"] == 0),
            ("cross_1B_nonempty", lambda inf, dg: inf["route1_completeness"] == "1B" and inf["p0_is_empty"] == 0),
            ("repo_scrapy", lambda inf, dg: inf["repo"] == "scrapy/scrapy"),
        ]
        for s_lbl, s_fn in slices:
            sub = [mt for mt in pos_mts if s_fn(inf_by_mt[mt], diag_by_mt[mt])]
            if not sub:
                continue
            n = len(sub)
            het_rows.append({
                "model": m,
                "state_slice": s_lbl,
                "n_pos": n,
                "P0_pct": round(sum(tgt_by_mt[mt]["f1_P0"] for mt in sub) / n * 100, 2),
                "R_pct": round(sum(tgt_by_mt[mt]["f1_R"] for mt in sub) / n * 100, 2),
                "L_pct": round(sum(tgt_by_mt[mt]["f1_L"] for mt in sub) / n * 100, 2),
                "S_pct": round(sum(tgt_by_mt[mt]["f1_S"] for mt in sub) / n * 100, 2),
                "S_Repo_pct": round(sum(tgt_by_mt[mt]["f1_S_Repo"] for mt in sub) / n * 100, 2),
                "S_Repo_CS_pct": round(sum(tgt_by_mt[mt]["f1_S_Repo_CS"] for mt in sub) / n * 100, 2),
            })
    _write_csv(output_dir / "t11a-state-heterogeneity.csv", het_rows)

    summary = {
        "schema": "v52-phase0-build-summary-v1",
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "inference_rows": len(inference_rows),
        "inference_columns": len(inference_rows[0]) if inference_rows else 0,
        "diag_rows": len(diag_rows),
        "target_rows": len(target_rows),
        "unique_cached_trees_loaded": len(src_idx_by_tree),
        "route1_distribution_by_model_and_split": {
            f"{m}__{sp}": dict(Counter(
                inf_by_mt[(m, r["task_id"])]["route1_completeness"]
                for r in diag_rows if r["model"] == m and r["dataset"] == sp
            ))
            for m in models
            for sp in ("train_pos157", "train_neg40")
        },
        "route2_infer_distribution_by_model_and_split": {
            f"{m}__{sp}": dict(Counter(
                inf_by_mt[(m, r["task_id"])]["route2_infer_primary"]
                for r in diag_rows if r["model"] == m and r["dataset"] == sp
            ))
            for m in models
            for sp in ("train_pos157", "train_neg40")
        },
        "output_sha256": {
            "v52-inference-features.csv": sha256_file(inf_path),
            "v52-diag-metadata.csv": sha256_file(diag_path),
            "v52-host-targets.csv": sha256_file(tgt_path),
            "t11a-addition-cardinality.csv": sha256_file(output_dir / "t11a-addition-cardinality.csv"),
            "t11a-template-attribution.csv": sha256_file(output_dir / "t11a-template-attribution.csv"),
            "t11a-state-heterogeneity.csv": sha256_file(output_dir / "t11a-state-heterogeneity.csv"),
        },
    }
    write_json(output_dir / "t11-phase0-summary.json", summary)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description="Build v5.2 Phase 0 dual-model attribution and tri-dimensional state tables.")
    ap.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = ap.parse_args()
    summary = run_phase0_build(output_dir=args.output_dir)
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
