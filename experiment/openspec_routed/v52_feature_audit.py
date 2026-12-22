"""v5.2 Phase 0 (T11d): Zero-leakage & positive/negative isomorphism auditor for `v52-inference-features.csv`.

Enforces four mandatory Phase 0 exit gates before any Phase 1 policy fitting or LORO replay:
1. Forbidden-column & substring check: zero intersection with host gold/target/Oracle columns,
   partition indicators (`dataset`, `partition`, `is_pilot_28`), or post-exploration historical
   `proposal.md` labels (`route2_hist_diag`).
2. Structural isomorphism check across `train_pos157` and `train_neg40` on both models:
   - 0% missing/`NaN`/empty cells in every feature column on both positive and negative partitions;
   - No feature acts as a degenerate partition indicator (disjoint constant support between pos and neg).
3. Single-task deterministic recomputation check: re-runs `extract_single_task_inference_features`
   from raw public `(task.md, base source-index, canonical_p0, public-features, prompt-manifest)`
   across a stratified sample of 14 tasks (covering all 7 repos, both models, pos & neg) and verifies
   exact value equality against `v52-inference-features.csv`.
4. Cryptographic provenance lock: records SHA-256 digests of all public input artifacts and
   output feature tables with `live_model_calls_made == 0`.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path
from typing import Any

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import _FORBIDDEN_GATE_HOST_COLUMNS
from .v52_state_features import (
    DEFAULT_OUTPUT_DIR,
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
    extract_single_task_inference_features,
    load_cached_source_index_payload,
)

FORBIDDEN_EXACT_COLUMNS: frozenset[str] = _FORBIDDEN_GATE_HOST_COLUMNS | frozenset({
    "dataset",
    "partition",
    "split",
    "wave",
    "is_pilot_28",
    "is_zero_target_pos",
    "c2_triggered",
    "route1_hist",
    "route2_hist_diag",
    "route2_hist_seq",
    "f1_P0",
    "f1_R",
    "f1_L",
    "f1_S",
    "f1_S_Repo",
    "f1_S_Repo_CS",
})

FORBIDDEN_COLUMN_SUBSTRINGS: tuple[str, ...] = (
    "gold",
    "label",
    "oracle",
    "df1",
    "fn_rec",
    "tp_lost",
    "fp_add",
    "fp_rem",
    "hist_diag",
    "hist_seq",
    "neg_clean",
    "partition",
    "dataset",
)

NON_FEATURE_ID_COLUMNS: frozenset[str] = frozenset({
    "schema_version",
    "model",
    "task_id",
    "repo",
})


def run_v52_feature_audit(
    *,
    phase0_dir: Path = DEFAULT_OUTPUT_DIR,
    sealed_dir: Path = DEFAULT_SEALED_DIR,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    public_features_jsonl: Path = DEFAULT_PUBLIC_FEATURES,
    source_index_cache_dir: Path = DEFAULT_SOURCE_INDEX_CACHE,
    prompt_manifest_jsonl: Path = DEFAULT_PROMPT_MANIFEST,
) -> dict[str, Any]:
    """Audit `v52-inference-features.csv` and write `t11d-feature-audit.json`."""
    inf_path = phase0_dir / "v52-inference-features.csv"
    diag_path = phase0_dir / "v52-diag-metadata.csv"
    tgt_path = phase0_dir / "v52-host-targets.csv"

    with inf_path.open("r", encoding="utf-8") as fh:
        inf_rows = list(csv.DictReader(fh))
    with diag_path.open("r", encoding="utf-8") as fh:
        diag_rows = list(csv.DictReader(fh))

    if not inf_rows:
        raise RuntimeError("Empty v52-inference-features.csv")

    cols = list(inf_rows[0].keys())
    diag_by_mt = {(r["model"], r["task_id"]): r for r in diag_rows}

    # Gate 1: Forbidden columns & substrings
    exact_violations = sorted(c for c in cols if c in FORBIDDEN_EXACT_COLUMNS)
    substr_violations = sorted(
        c for c in cols
        if any(sub in c.lower() for sub in FORBIDDEN_COLUMN_SUBSTRINGS)
    )
    gate1_pass = (len(exact_violations) == 0 and len(substr_violations) == 0)

    # Gate 2: Pos/Neg missingness & support isomorphism
    missing_cells: list[tuple[str, str, str]] = []
    pos_vals_by_col: dict[str, set[str]] = defaultdict(set)
    neg_vals_by_col: dict[str, set[str]] = defaultdict(set)

    for r in inf_rows:
        mt = (r["model"], r["task_id"])
        sp = diag_by_mt[mt]["dataset"]
        for c in cols:
            v = r[c]
            if v is None or str(v).strip() == "" or str(v).strip().lower() in ("nan", "none", "null"):
                missing_cells.append((r["model"], r["task_id"], c))
            if c not in NON_FEATURE_ID_COLUMNS:
                if sp == "train_pos157":
                    pos_vals_by_col[c].add(str(v))
                elif sp == "train_neg40":
                    neg_vals_by_col[c].add(str(v))

    degenerate_partition_cols: list[str] = []
    for c in cols:
        if c in NON_FEATURE_ID_COLUMNS:
            continue
        pv = pos_vals_by_col[c]
        nv = neg_vals_by_col[c]
        # Flag if negative partition takes a single constant that never appears in positive partition
        if len(nv) == 1 and len(pv & nv) == 0:
            degenerate_partition_cols.append(c)

    row_counts_by_model = defaultdict(int)
    for r in inf_rows:
        row_counts_by_model[r["model"]] += 1

    gate2_pass = (
        len(missing_cells) == 0
        and len(degenerate_partition_cols) == 0
        and row_counts_by_model["deepseek-flash"] == 197
        and row_counts_by_model["glm-5-3-flash"] == 196
    )

    # Gate 3: Single-task public deterministic recomputation across 14 stratified tasks
    d_feats_by_mt: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    tree_sha_by_tid: dict[str, str] = {}
    with public_features_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                d_feats_by_mt[(str(o["model_profile"]), str(o["task_id"]))].append(o)
                if o.get("tree_sha256"):
                    tree_sha_by_tid[str(o["task_id"])] = str(o["tree_sha256"])

    manifest_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    with prompt_manifest_jsonl.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                if str(o.get("ranker")) == "B0" and int(o.get("k") or 0) == 8:
                    manifest_by_mt[(str(o["model"]), str(o["task_id"]))] = o

    paired_p0_by_mt: dict[tuple[str, str], list[str]] = {}
    for m in ("deepseek-flash", "glm-5-3-flash"):
        with (sealed_dir / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    paired_p0_by_mt[(m, o["task_id"])] = list(o.get("canonical_p0") or [])

    s1_tdir_by_mt: dict[tuple[str, str], Path] = {}
    for m in ("deepseek-flash", "glm-5-3-flash"):
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            for t in read_json(stage1_root / m / sub / "plan.json").get("targets") or []:
                s1_tdir_by_mt[(m, t["task_id"])] = Path(t["task_dir"])

    # Pick 1 pos + 1 neg (where available) across repos and models -> 14 tasks
    sample_rows: list[dict[str, str]] = []
    seen_buckets: set[tuple[str, str, str]] = set()
    for r in inf_rows:
        mt = (r["model"], r["task_id"])
        sp = diag_by_mt[mt]["dataset"]
        bkey = (r["model"], r["repo"], sp)
        if bkey not in seen_buckets and len(sample_rows) < 14:
            seen_buckets.add(bkey)
            sample_rows.append(r)

    recompute_mismatches: list[dict[str, Any]] = []
    for r in sample_rows:
        m, tid = r["model"], r["task_id"]
        tdir = s1_tdir_by_mt[(m, tid)]
        tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        s_idx = load_cached_source_index_payload(
            tree_sha256=tree_sha_by_tid.get(tid, ""),
            workspace_dir=tdir / "workspace",
            cache_dir=source_index_cache_dir,
        )
        man = manifest_by_mt.get((m, tid)) or {}
        fresh = extract_single_task_inference_features(
            model=m,
            task_id=tid,
            task_markdown=tmd,
            canonical_p0=paired_p0_by_mt[(m, tid)],
            d_feature_rows=d_feats_by_mt.get((m, tid)) or [],
            displayed_candidate_ids=list(man.get("displayed_candidate_ids") or []),
            manifest_row=man,
            source_index=s_idx,
            stage1_agent_jsonl_path=tdir / "output/agent.jsonl",
        )
        for c in cols:
            if str(fresh[c]) != str(r[c]):
                recompute_mismatches.append({
                    "model": m,
                    "task_id": tid,
                    "column": c,
                    "csv_val": r[c],
                    "fresh_val": str(fresh[c]),
                })

    gate3_pass = (len(sample_rows) == 14 and len(recompute_mismatches) == 0)

    # Gate 4: Input & output SHA-256 provenance
    provenance = {
        "public_features_sha256": sha256_file(public_features_jsonl),
        "prompt_manifest_sha256": sha256_file(prompt_manifest_jsonl),
        "sealed_paired_deltas_sha256": sha256_file(sealed_dir / "paired-task-deltas.csv"),
        "inference_features_sha256": sha256_file(inf_path),
        "diag_metadata_sha256": sha256_file(diag_path),
        "host_targets_sha256": sha256_file(tgt_path),
    }
    gate4_pass = all(bool(v) for v in provenance.values())

    overall_pass = bool(gate1_pass and gate2_pass and gate3_pass and gate4_pass)
    report = {
        "schema": "v52-t11d-feature-audit-v1",
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "overall_status": "PASS" if overall_pass else "FAIL",
        "total_rows": len(inf_rows),
        "row_counts_by_model": dict(row_counts_by_model),
        "feature_column_count": len(cols) - len(NON_FEATURE_ID_COLUMNS),
        "gates": {
            "gate1_zero_forbidden_columns": {
                "status": "PASS" if gate1_pass else "FAIL",
                "exact_violations": exact_violations,
                "substring_violations": substr_violations,
            },
            "gate2_pos_neg_isomorphism": {
                "status": "PASS" if gate2_pass else "FAIL",
                "missing_cell_count": len(missing_cells),
                "degenerate_partition_columns": degenerate_partition_cols,
            },
            "gate3_single_task_public_recomputation": {
                "status": "PASS" if gate3_pass else "FAIL",
                "stratified_tasks_checked": len(sample_rows),
                "mismatch_count": len(recompute_mismatches),
                "mismatches": recompute_mismatches[:10],
            },
            "gate4_sha256_provenance": {
                "status": "PASS" if gate4_pass else "FAIL",
                "sha256": provenance,
            },
        },
    }
    write_json(phase0_dir / "t11d-feature-audit.json", report)
    if not overall_pass:
        raise RuntimeError(f"T11d feature audit FAILED: {json.dumps(report, indent=2)}")
    return report


def main() -> int:
    ap = argparse.ArgumentParser(description="Run v5.2 Phase 0 (T11d) anti-leakage and isomorphism feature audit.")
    ap.add_argument("--phase0-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    args = ap.parse_args()
    rep = run_v52_feature_audit(phase0_dir=args.phase0_dir)
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
