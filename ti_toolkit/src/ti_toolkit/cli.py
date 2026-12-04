"""Unified command-line interface for `ti-toolkit`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from . import reader as standalone_reader
from .ast_index import atomic_write_json
from .bundle import build_bundle, validate_bundle
from .caching import build_or_load_base_corpus, load_cached_corpus
from .constants import CORE_FIELDS, WEIGHT_PRESETS
from .fitting import (
    calibrate_single_field_recall,
    extract_feature_matrix,
    fit_leave_one_repo_out,
    fit_unified_joint,
    has_numpy,
)
from .query import extract_query_clauses
from .scoring import match_document


def _load_weights_arg(preset: str | None, weights_file: Path | None) -> str | dict[str, float] | None:
    if weights_file is not None:
        payload = json.loads(weights_file.read_text(encoding="utf-8"))
        return payload["weights"] if isinstance(payload, dict) and "weights" in payload else payload
    return preset


def _load_fitting_frames(tasks_path: Path, cache_dir: Path, *, mode: str = "fast10") -> list[dict[str, Any]]:
    """Build feature frames from a JSON/JSONL task specification file.

    Each task entry requires:
      - `task_id`: str
      - `repo`: str (e.g. "org/project")
      - `base_sha`: str
      - `repository`: path to checked-out base snapshot
      - `title` & `body` (or pre-extracted `queries`: list[str])
      - `gold_testcases`: list[str] (canonical `path::qualname` test IDs)
    """
    raw_text = tasks_path.read_text(encoding="utf-8").strip()
    if tasks_path.suffix == ".jsonl":
        tasks = [json.loads(line) for line in raw_text.splitlines() if line.strip()]
    else:
        parsed = json.loads(raw_text)
        tasks = parsed["tasks"] if isinstance(parsed, dict) and "tasks" in parsed else parsed

    corpus_cache: dict[tuple[str, str], dict[str, Any]] = {}
    frames: list[dict[str, Any]] = []
    for task in tasks:
        key = (task["repo"], task["base_sha"])
        if key not in corpus_cache:
            info = build_or_load_base_corpus(
                task["repository"],
                task["repo"],
                task["base_sha"],
                cache_dir,
                mode=mode,
            )
            corpus_cache[key] = load_cached_corpus(info["path"])
        corpus = corpus_cache[key]
        documents = corpus["documents"]
        stats = corpus["statistics"]
        queries = task.get("queries")
        if queries is None:
            queries = extract_query_clauses(
                f"{task.get('title', '')}\n{task.get('body', '')}"
            )
        x, eligible = extract_feature_matrix(documents, stats, queries, fields=CORE_FIELDS)
        # Also record exact per-field literal eligibility for faithful G Recall@K calibration.
        field_eligible = []
        for doc in documents:
            _, hits = match_document(doc, queries, mode="or", fields=CORE_FIELDS)
            hit_fields = {h[0]["field"] for h in hits}
            field_eligible.append([f in hit_fields for f in CORE_FIELDS])
        if has_numpy():
            import numpy as np  # type: ignore[import-not-found]
            field_eligible_arr: Any = np.asarray(field_eligible, dtype=bool)
        else:
            field_eligible_arr = field_eligible

        ids = [d["id"] for d in documents]
        gold_set = set(task.get("gold_testcases", []))
        gold_mask = [i in gold_set for i in ids]
        frames.append({
            "task_id": task["task_id"],
            "repo": task["repo"],
            "base_sha": task["base_sha"],
            "ids": ids,
            "x": x,
            "eligible": eligible,
            "field_eligible": field_eligible_arr,
            "gold": gold_mask,
            "gold_count": len(gold_set),
        })
    return frames


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ti-toolkit",
        description="Reusable AST test structuring, 10-field parameter fitting, and bounded Agent reader.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    # presets
    sub.add_parser("presets", help="Print built-in 10-field weight presets as JSON")

    # build
    p_build = sub.add_parser("build", help="Build a frozen SQLite test-intention bundle")
    p_build.add_argument("--repository", type=Path, required=True)
    p_build.add_argument("--output", type=Path, required=True)
    p_build.add_argument("--mode", choices=("fast10", "full18"), default="fast10")
    p_build.add_argument("--preset", default="b2_unified_4repo")
    p_build.add_argument("--weights-file", type=Path)
    p_build.add_argument("--base-sha")
    p_build.add_argument("--write-jsonl", action="store_true")
    p_build.add_argument("--top-level-tests-only", action="store_true")

    # validate
    p_val = sub.add_parser("validate", help="Verify SHA-256 integrity of a built bundle")
    p_val.add_argument("bundle", type=Path)

    # read
    p_read = sub.add_parser("read", help="Run the bounded reader against a bundle directory")
    p_read.add_argument("--bundle", type=Path, required=True)
    p_read.add_argument("reader_args", nargs=argparse.REMAINDER)

    # fit-joint (B2 coordinate ascent)
    p_joint = sub.add_parser(
        "fit-joint", help="Fit 10-field weights via B2 coordinate ascent (unified or LORO)"
    )
    p_joint.add_argument("--tasks", type=Path, required=True, help="JSON/JSONL tasks file")
    p_joint.add_argument("--cache-dir", type=Path, required=True)
    p_joint.add_argument("--output", type=Path, required=True)
    p_joint.add_argument("--strategy", choices=("unified", "leave-one-repo-out"), default="unified")
    p_joint.add_argument("--folds", type=int, default=5)
    p_joint.add_argument("--restarts", type=int, default=5)
    p_joint.add_argument("--sweeps", type=int, default=4)
    p_joint.add_argument("--seed", type=int, default=20261120)

    # fit-recall (G single-field Recall@100 calibration)
    p_rec = sub.add_parser(
        "fit-recall", help="Calibrate 10-field integer weights via G single-field Recall@K"
    )
    p_rec.add_argument("--tasks", type=Path, required=True, help="JSON/JSONL tasks file")
    p_rec.add_argument("--cache-dir", type=Path, required=True)
    p_rec.add_argument("--output", type=Path, required=True)
    p_rec.add_argument("--cutoff", type=int, default=100)
    p_rec.add_argument("--max-weight", type=int, default=8)
    p_rec.add_argument("--min-weight", type=int, default=1)

    args = parser.parse_args(argv)

    if args.subcommand == "presets":
        print(json.dumps(WEIGHT_PRESETS, indent=2, sort_keys=True))
        return 0

    if args.subcommand == "build":
        weights = _load_weights_arg(args.preset, args.weights_file)
        result = build_bundle(
            args.repository,
            args.output,
            mode=args.mode,
            weights=weights,
            base_sha=args.base_sha,
            portable_test_discovery=not args.top_level_tests_only,
            write_jsonl=args.write_jsonl,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "validate":
        manifest = validate_bundle(args.bundle)
        print(
            json.dumps(
                {
                    "status": "PASS",
                    "bundle": str(args.bundle),
                    "bundle_mode": manifest["bundle_mode"],
                    "test_count": manifest["test_count"],
                },
                ensure_ascii=False,
            )
        )
        return 0

    if args.subcommand == "read":
        r_args = list(args.reader_args)
        if r_args and r_args[0] == "--":
            r_args = r_args[1:]
        return standalone_reader.main(r_args, root=args.bundle)

    if args.subcommand == "fit-joint":
        frames = _load_fitting_frames(args.tasks, args.cache_dir)
        if args.strategy == "unified":
            result = fit_unified_joint(
                frames,
                folds=args.folds,
                seed=args.seed,
                restarts=args.restarts,
                sweeps=args.sweeps,
            )
        else:
            result = fit_leave_one_repo_out(
                frames,
                folds=args.folds,
                seed=args.seed,
                restarts=args.restarts,
                sweeps=args.sweeps,
            )
        atomic_write_json(args.output, result)
        print(json.dumps({"status": "OK", "output": str(args.output), "numpy": has_numpy()}, indent=2))
        return 0

    if args.subcommand == "fit-recall":
        frames = _load_fitting_frames(args.tasks, args.cache_dir)
        result = calibrate_single_field_recall(
            frames,
            cutoff=args.cutoff,
            max_weight=args.max_weight,
            min_weight=args.min_weight,
        )
        atomic_write_json(args.output, result)
        print(json.dumps({"status": "OK", "output": str(args.output), "numpy": has_numpy()}, indent=2))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
