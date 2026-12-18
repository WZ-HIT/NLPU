"""Public D-layer deterministic AST feature exporter for v5.1.5 Gate 1 (P7.0 + P7.1).

Strictly public inputs ONLY:
- Sealed Stage-1 `native-train-seals.jsonl` + `plan.json` (`task.md`, `workspace`, `canonical_p0`)
- Optional pre-built `source-index-cache` directory for fast zero-reparse execution
- ZERO gold labels, ZERO TP/FP/FN, ZERO historical Q tags, ZERO live model calls.

Outputs:
- `public-features.jsonl`: one deterministic feature row per `(model_profile, task_id, test_id)` in `D`
- `evidence-refs.jsonl`: traceable `base` file/line/SHA-256 refs per extracted feature
- `export-summary.json`: counts, fingerprints, and A1 vs A0 long-identifier check
"""
from __future__ import annotations

import argparse
import hashlib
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
    ANALYZER_VERSION,
    FEATURE_RULE_VERSION,
    build_or_load_source_index,
    extract_d_layer_structural_features,
    extract_task_evidence,
    render_location_pair,
)


def export_public_d_features(
    *,
    stage1_root: Path,
    models: list[str],
    output_dir: Path,
    cache_batch_root: Path | None = None,
) -> dict[str, Any]:
    """Export public `D`-layer features (B0 + Pack A + Pack B) and evidence refs across models."""
    output_dir.mkdir(parents=True, exist_ok=True)
    feat_path = output_dir / "public-features.jsonl"
    refs_path = output_dir / "evidence-refs.jsonl"

    per_model_stats: dict[str, Any] = {}
    total_feature_rows = 0
    total_ref_rows = 0

    with feat_path.open("w", encoding="utf-8") as f_feat, refs_path.open("w", encoding="utf-8") as f_refs:
        for model in models:
            m_s1 = stage1_root / model
            seals_f = m_s1 / "native-train-seals.jsonl"
            if not seals_f.is_file():
                raise FileNotFoundError(f"Missing Stage-1 seals file: {seals_f}")

            seals_by_tid: dict[str, dict[str, Any]] = {}
            for ln in seals_f.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    rec = json.loads(ln)
                    seals_by_tid[rec["task_id"]] = rec

            target_meta_by_tid: dict[str, dict[str, Any]] = {}
            for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
                pf = m_s1 / sub / "plan.json"
                if pf.is_file():
                    for tgt in read_json(pf).get("targets") or []:
                        target_meta_by_tid[tgt["task_id"]] = tgt

            cache_dir = (
                cache_batch_root / model / "materials/source-index-cache"
                if cache_batch_root is not None
                and (cache_batch_root / model / "materials/source-index-cache").is_dir()
                else output_dir / "source-index-cache"
            )

            sealed_count = 0
            unsealed_tids: list[str] = []
            d_cand_total = 0
            a1_audit_errors = 0
            a1_v_not_subset_k6 = 0
            long_ident_displayed = 0
            cache_hit_tasks = 0
            cache_miss_tasks = 0
            d_manifest_tasks: dict[str, Any] = {}

            for tid in sorted(seals_by_tid.keys()):
                seal = seals_by_tid[tid]
                if seal.get("sealed") is not True:
                    unsealed_tids.append(tid)
                    continue
                if seal.get("model_profile") != model:
                    raise RuntimeError(f"Cross-model seal mismatch for {tid}: {seal.get('model_profile')} != {model}")

                tgt_meta = target_meta_by_tid[tid]
                s1_tdir = Path(tgt_meta["task_dir"])
                ws = s1_tdir / "workspace"
                task_md = (s1_tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
                p0 = list(seal.get("canonical_p0") or [])

                idx = build_or_load_source_index(ws, cache_dir=cache_dir, use_disk_cache=True)
                if getattr(idx, "cache_hit", False):
                    cache_hit_tasks += 1
                else:
                    cache_miss_tasks += 1
                bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)

                # Verify A1 P6.1 long-identifier fix on `render_location_pair`
                lpair = render_location_pair(index=idx, bundle=bundle, canonical_p0=p0)
                a1_audit_errors += len(lpair.audit_errors)
                k6_ids = {g.test_id for g in bundle.groups[:6]}
                if set(lpair.displayed_candidate_ids) - k6_ids:
                    a1_v_not_subset_k6 += 1
                long_ident_displayed += sum(
                    1
                    for loc in lpair.locations
                    if any(len(seg) > 64 for seg in loc["qualified_name"].split("."))
                )

                f_rows, r_rows = extract_d_layer_structural_features(
                    index=idx,
                    bundle=bundle,
                    task_markdown=task_md,
                    canonical_p0=p0,
                    model_profile=model,
                )
                for row in f_rows:
                    f_feat.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
                for ref in r_rows:
                    f_refs.write(json.dumps(ref, ensure_ascii=False, sort_keys=True) + "\n")

                sealed_count += 1
                d_cand_total += len(f_rows)
                total_feature_rows += len(f_rows)
                total_ref_rows += len(r_rows)

                d_order_payload = [
                    [int(r["raw_deep_rank"]), r["test_id"], float(r["raw_score"])]
                    for r in f_rows
                ]
                d_order_sha = hashlib.sha256(
                    json.dumps(d_order_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                ).hexdigest()
                d_manifest_tasks[tid] = {
                    "base_sha": tgt_meta.get("base_sha"),
                    "task_md_sha256": sha256_file(s1_tdir / "experiment-inputs/task.md"),
                    "tree_sha256": idx.tree_sha256,
                    "p0_sha256": hashlib.sha256(
                        json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                    ).hexdigest(),
                    "cache_hit": bool(getattr(idx, "cache_hit", False)),
                    "d_count": len(f_rows),
                    "d_order_sha256": d_order_sha,
                }

            per_model_stats[model] = {
                "sealed_tasks": sealed_count,
                "unsealed_tasks": unsealed_tids,
                "d_candidates_exported": d_cand_total,
                "cache_hit_tasks": cache_hit_tasks,
                "cache_miss_tasks": cache_miss_tasks,
                "a1_location_audit_errors": a1_audit_errors,
                "a1_v_not_subset_k6_tasks": a1_v_not_subset_k6,
                "a1_long_ident_over64_displayed": long_ident_displayed,
                "seals_sha256": sha256_file(seals_f),
            }
            write_json(
                output_dir / f"d-manifest-{model}.json",
                {
                    "schema": "v515-d-manifest-v1",
                    "model_profile": model,
                    "analyzer_version": ANALYZER_VERSION,
                    "feature_rule_version": FEATURE_RULE_VERSION,
                    "tasks": d_manifest_tasks,
                },
            )

    summary = {
        "schema": "v515-public-features-export-v1",
        "exported_at": now_utc(),
        "live_model_calls_made": 0,
        "analyzer_version": ANALYZER_VERSION,
        "feature_rule_version": FEATURE_RULE_VERSION,
        "models": per_model_stats,
        "total_feature_rows": total_feature_rows,
        "total_evidence_ref_rows": total_ref_rows,
        "public_features_jsonl": str(feat_path),
        "public_features_sha256": sha256_file(feat_path),
        "evidence_refs_jsonl": str(refs_path),
        "evidence_refs_sha256": sha256_file(refs_path),
    }
    write_json(output_dir / "export-summary.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 Gate 1 (P7.0+P7.1) public D-layer feature exporter")
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--cache-batch-root", type=Path, default=None, help="Optional P5c batch root to reuse source-index-cache")
    args = parser.parse_args()

    res = export_public_d_features(
        stage1_root=args.stage1_root,
        models=args.models,
        output_dir=args.output_dir,
        cache_batch_root=args.cache_batch_root,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
