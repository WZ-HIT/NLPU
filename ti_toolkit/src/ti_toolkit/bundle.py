"""Offline frozen SQLite bundle builder with dual modes (`fast10` and `full18`).

Creates a self-contained, hash-sealed directory containing:
- `.ti.sqlite3`: read-only indexed test records, searchable field units, BM25 vectors & stats
- `read.py`: standalone zero-dependency bounded reader for Agents or scripts
- `weights.json`: active field weight profile (preset or custom fitted JSON)
- `.rgignore`: prevents Agents from grepping raw SQLite/manifest metadata
- `manifest.json`: SHA-256 inventory of every bundle file and analyzed source file
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
from typing import Any

from . import reader as standalone_reader
from .ast_index import (
    atomic_write_json,
    encoded,
    extract_fast10_records,
    sha256_file,
)
from .constants import (
    ALL_STATIC_18_FIELDS,
    CORE_FIELDS,
    DEFAULT_FIELD_WEIGHT,
    PAGE1_FIELDS,
    PAGE2_FIELDS,
    VERSION,
    resolve_weights,
)
from .scoring import (
    SCORING_VERSION,
    compute_statistics,
    project_fast10_record,
    project_full18_record,
)
from .static_ti import StaticTIExtractor

BUNDLE_FORMAT = "ti-toolkit-bundle-v1"


def _bundle_readme(mode: str, weight_label: str) -> str:
    return f"""# Structured Test Intention Bundle ({mode})

Static AST-derived test index (zero LLM calls). Use the standalone reader:

    python3 read.py files
    python3 read.py search --query timeout
    python3 read.py search --query timeout --query Client --mode and --bounded
    python3 read.py menu 'TEST_ID'
    python3 read.py show 'TEST_ID' --page 1
    python3 read.py match 'TEST_ID' --ref /facts/calls
    python3 read.py source 'TEST_ID' --repository /path/to/repo

- Bundle mode: `{mode}`
- Default weights: `{weight_label}` (override at query time via `--preset` or `--weights-file`)
- Use `--bounded` for 6,000-byte default (12,000-byte ceiling) non-lossy fragment pagination.
- Scores indicate lexical relevance only; empty static fields do not prove irrelevance.
"""


def _detect_git_sha(repository: Path) -> str:
    if (repository / ".git").exists():
        try:
            return subprocess.check_output(
                ["git", "-C", str(repository), "rev-parse", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            pass
    return "unversioned"


def build_bundle(
    repository: Path | str,
    output: Path | str,
    *,
    mode: str = "fast10",
    weights: str | dict[str, float] | None = "b2_unified_4repo",
    default_field_weight: float = DEFAULT_FIELD_WEIGHT,
    base_sha: str | None = None,
    portable_test_discovery: bool = True,
    max_depth: int = 2,
    max_context_chars: int = 24000,
    write_jsonl: bool = False,
) -> dict[str, Any]:
    """Build a self-contained, SHA-256-sealed static TI bundle for any Python repo."""
    if mode not in ("fast10", "full18"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'fast10' or 'full18'")

    repo_path = Path(repository).resolve()
    out_path = Path(output).absolute()
    if out_path.exists():
        raise ValueError(f"Output directory already exists: {out_path}")
    if out_path.is_relative_to(repo_path):
        raise ValueError("Output directory must be outside the analyzed repository")

    resolved_weights = resolve_weights(weights, default_weight=default_field_weight)
    weight_label = weights if isinstance(weights, str) else "custom"
    resolved_sha = base_sha or _detect_git_sha(repo_path)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".ti-bundle-", dir=out_path.parent))
    try:
        if mode == "fast10":
            index, records = extract_fast10_records(
                repo_path, portable_test_discovery=portable_test_discovery
            )
            documents = [project_fast10_record(r) for r in records]
            allowed_fields = CORE_FIELDS
            source_files = {p: f["sha256"] for p, f in sorted(index.files.items())}
            source_errors = index.errors
        else:
            extractor = StaticTIExtractor(
                repo_path, portable_test_discovery=portable_test_discovery
            )
            records = [
                extractor.describe(
                    identity, max_depth=max_depth, max_context_chars=max_context_chars
                )
                for identity in extractor.index.tests()
            ]
            documents = [project_full18_record(r) for r in records]
            allowed_fields = ALL_STATIC_18_FIELDS
            source_files = {p: f["sha256"] for p, f in sorted(extractor.index.files.items())}
            source_errors = extractor.index.errors

        stats = compute_statistics(documents, fields=allowed_fields)
        canonical_digest = hashlib.sha256()
        file_counts: dict[str, int] = {}

        jsonl_stream = (temporary / "all-ti.jsonl").open("w", encoding="utf-8") if write_jsonl else None
        try:
            with sqlite3.connect(temporary / ".ti.sqlite3") as db:
                db.executescript(
                    """
                    CREATE TABLE tests(id TEXT PRIMARY KEY, path TEXT, record TEXT);
                    CREATE TABLE search(test_id TEXT, field TEXT, ref TEXT, evidence TEXT, text TEXT);
                    CREATE TABLE search_vectors(test_id TEXT PRIMARY KEY, vectors TEXT);
                    CREATE TABLE search_metadata(value TEXT);
                    CREATE INDEX tests_path ON tests(path);
                    CREATE INDEX search_test ON search(test_id);
                    """
                )
                for record, doc in zip(records, documents):
                    identity = record["identity"]
                    line = encoded(record)
                    canonical_digest.update((line + "\n").encode("utf-8"))
                    if jsonl_stream is not None:
                        jsonl_stream.write(line + "\n")
                    db.execute(
                        "INSERT INTO tests VALUES(?,?,?)",
                        (identity, record["path"], line),
                    )
                    db.executemany(
                        "INSERT INTO search VALUES(?,?,?,?,?)",
                        (
                            (
                                identity,
                                f["field"],
                                f["ref"],
                                f.get("evidence", f["ref"]),
                                f["text"],
                            )
                            for f in doc["fields"]
                        ),
                    )
                    db.execute(
                        "INSERT INTO search_vectors VALUES(?,?)",
                        (identity, encoded(doc["vectors"])),
                    )
                    file_counts[record["path"]] = file_counts.get(record["path"], 0) + 1

                db.execute(
                    "INSERT INTO search_metadata VALUES(?)",
                    (
                        encoded({
                            "search_version": SCORING_VERSION,
                            "bundle_mode": mode,
                            "fields": list(allowed_fields),
                            "statistics": stats,
                        }),
                    ),
                )
                db.commit()
        finally:
            if jsonl_stream is not None:
                jsonl_stream.close()

        atomic_write_json(
            temporary / "weights.json",
            {
                "label": weight_label,
                "default_field_weight": default_field_weight,
                "weights": resolved_weights,
            },
        )
        atomic_write_json(
            temporary / "index.json",
            {
                "tests": len(records),
                "files": [
                    {"path": p, "tests": c} for p, c in sorted(file_counts.items())
                ],
            },
        )
        atomic_write_json(
            temporary / "field-contract.json",
            {
                "toolkit_version": VERSION,
                "bundle_mode": mode,
                "fields": list(allowed_fields),
                "page_1": list(PAGE1_FIELDS),
                "page_2": list(PAGE2_FIELDS) if mode == "full18" else [],
                "scoring": SCORING_VERSION,
                "weights_label": weight_label,
                "weights": resolved_weights,
                "default_field_weight": default_field_weight,
                "models_called": 0,
            },
        )
        shutil.copyfile(Path(standalone_reader.__file__), temporary / "read.py")
        (temporary / "README.md").write_text(
            _bundle_readme(mode, weight_label), encoding="utf-8"
        )
        (temporary / ".rgignore").write_text(
            ".ti.sqlite3\nmanifest.json\nread.py\nweights.json\n", encoding="utf-8"
        )

        files_manifest = {
            p.relative_to(temporary).as_posix(): sha256_file(p)
            for p in sorted(temporary.rglob("*"))
            if p.is_file()
        }
        manifest = {
            "schema_version": 1,
            "format": BUNDLE_FORMAT,
            "toolkit_version": VERSION,
            "bundle_mode": mode,
            "base_sha": resolved_sha,
            "test_count": len(records),
            "canonical_content_sha256": canonical_digest.hexdigest(),
            "source_files": source_files,
            "source_errors": source_errors,
            "models_called": 0,
            "tests_executed": 0,
            "files": files_manifest,
        }
        atomic_write_json(temporary / "manifest.json", manifest)
        validate_bundle(temporary)
        temporary.rename(out_path)
        return {
            "output": str(out_path),
            "bundle_mode": mode,
            "base_sha": resolved_sha,
            "test_count": len(records),
            "source_files_count": len(source_files),
            "weights_label": weight_label,
            "canonical_content_sha256": canonical_digest.hexdigest(),
            "total_bytes": sum(
                (out_path / rel).stat().st_size for rel in files_manifest
            ),
        }
    except BaseException:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def validate_bundle(bundle_dir: Path | str) -> dict[str, Any]:
    """Verify bundle file inventory and SHA-256 checksums against `manifest.json`."""
    root = Path(bundle_dir)
    if root.is_symlink() or any(p.is_symlink() for p in root.rglob("*")):
        raise ValueError("Unsafe symlink inside bundle")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    actual = {
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and p != root / "manifest.json"
    }
    expected = set(manifest["files"])
    if actual != expected:
        raise ValueError(
            f"Bundle file inventory mismatch: extra={sorted(actual - expected)}, "
            f"missing={sorted(expected - actual)}"
        )
    for rel, checksum in manifest["files"].items():
        rel_path = Path(rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise ValueError(f"Unsafe manifest path: {rel}")
        if sha256_file(root / rel_path) != checksum:
            raise ValueError(f"Bundle checksum mismatch: {rel}")
    return manifest
