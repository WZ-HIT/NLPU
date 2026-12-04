"""Base-level content-addressed corpus caching and multi-process extraction.

Reusing per-base extracted corpora and precomputed feature matrices eliminates
redundant AST parsing across PRs sharing the same base commit and across repeated
weight-fitting or retrieval experiments.
"""
from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, as_completed
import gzip
import json
from pathlib import Path
import time
from typing import Any

from .ast_index import atomic_write_json, extract_fast10_records, sha256_file
from .constants import ALL_STATIC_18_FIELDS, CORE_FIELDS
from .scoring import compute_statistics, project_fast10_record, project_full18_record
from .static_ti import StaticTIExtractor


def corpus_cache_path(cache_dir: Path | str, repo: str, base_sha: str, mode: str = "fast10") -> Path:
    safe_repo = repo.replace("/", "__")
    return Path(cache_dir) / mode / safe_repo / f"{base_sha}.json.gz"


def build_or_load_base_corpus(
    repository: Path | str,
    repo_name: str,
    base_sha: str,
    cache_dir: Path | str,
    *,
    mode: str = "fast10",
    portable_test_discovery: bool = True,
    max_depth: int = 2,
    max_context_chars: int = 24000,
    force_rebuild: bool = False,
) -> dict[str, Any]:
    """Build or reuse a SHA-256-verified per-base structured test corpus."""
    if mode not in ("fast10", "full18"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'fast10' or 'full18'")

    destination = corpus_cache_path(cache_dir, repo_name, base_sha, mode)
    meta_path = destination.with_suffix(".meta.json")
    if not force_rebuild and destination.is_file() and meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if sha256_file(destination) == meta.get("sha256"):
            return {**meta, "cache_hit": True, "path": str(destination)}

    started = time.monotonic()
    if mode == "fast10":
        index, records = extract_fast10_records(
            repository, portable_test_discovery=portable_test_discovery
        )
        documents = [project_fast10_record(r) for r in records]
        stats = compute_statistics(documents, fields=CORE_FIELDS)
        source_errors = index.errors
        module_aliases_count = len(index.module_aliases)
        source_files = {p: f["sha256"] for p, f in sorted(index.files.items())}
    else:
        extractor = StaticTIExtractor(
            repository, portable_test_discovery=portable_test_discovery
        )
        records = [
            extractor.describe(
                identity, max_depth=max_depth, max_context_chars=max_context_chars
            )
            for identity in extractor.index.tests()
        ]
        documents = [project_full18_record(r) for r in records]
        stats = compute_statistics(documents, fields=ALL_STATIC_18_FIELDS)
        source_errors = extractor.index.errors
        module_aliases_count = len(extractor.index.module_aliases)
        source_files = {p: f["sha256"] for p, f in sorted(extractor.index.files.items())}

    payload = {
        "mode": mode,
        "repository": repo_name,
        "base_sha": base_sha,
        "source_files": source_files,
        "source_errors": source_errors,
        "module_aliases_count": module_aliases_count,
        "records": records,
        "documents": documents,
        "statistics": stats,
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=1) as stream:
        json.dump(payload, stream, ensure_ascii=False, separators=(",", ":"))
    temporary.replace(destination)

    meta = {
        "mode": mode,
        "repository": repo_name,
        "base_sha": base_sha,
        "tests": len(documents),
        "source_files_count": len(source_files),
        "source_errors": len(source_errors),
        "module_aliases_count": module_aliases_count,
        "sha256": sha256_file(destination),
        "seconds": round(time.monotonic() - started, 3),
    }
    atomic_write_json(meta_path, meta)
    return {**meta, "cache_hit": False, "path": str(destination)}


def load_cached_corpus(path: Path | str) -> dict[str, Any]:
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        return json.load(stream)


def _worker_build(job: dict[str, Any]) -> dict[str, Any]:
    return build_or_load_base_corpus(**job)


def build_bases_parallel(
    jobs: list[dict[str, Any]],
    *,
    max_workers: int = 4,
) -> list[dict[str, Any]]:
    """Build or reuse multiple `(repo, base_sha)` corpora concurrently."""
    if not jobs:
        return []
    if max_workers <= 1 or len(jobs) == 1:
        return [build_or_load_base_corpus(**job) for job in jobs]

    results: list[dict[str, Any]] = []
    with ProcessPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_worker_build, job) for job in jobs]
        for future in as_completed(futures):
            results.append(future.result())
    results.sort(key=lambda r: (r["repository"], r["base_sha"]))
    return results
