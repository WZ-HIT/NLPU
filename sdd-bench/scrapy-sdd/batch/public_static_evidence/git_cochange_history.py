"""Strictly pre-task Git commit history co-evolution & method-level co-change extractor (New Plan A).

Reads ONLY commit history reachable from `base_sha` (`H_0 <= base_sha`), enforcing a fail-closed
temporal isolation check (`commit_timestamp <= base_timestamp` and `git merge-base --is-ancestor`).
Never accesses target PR diffs, post-base commits, or benchmark labels, and contains zero
repository-specific string literals.

Provides two levels of historical co-evolution signals:
1. File-level co-change affinity (`prod_file <-> test_file`), automatically filtering out bulk
   tree-wide sweep commits (`> max_files_per_commit`) and discounting monolithic test files
   (`>= monolith_test_threshold` test functions in one file).
2. Function-level co-change hits (`prod_file <-> def test_xxx`), parsed directly from unified
   diff hunk headers (`@@ ... @@ def test_xxx`) and modified `def test_xxx` lines of co-changing
   pre-task commits to disambiguate inside large test suites.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
import re
import subprocess
from typing import Any, Sequence

GIT_COCHANGE_VERSION = "v54-pre-task-git-cochange-v1.0"

_HUNK_TEST_FN_RE = re.compile(r"@@ [^@]+ @@\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\b")
_DIFF_TEST_DEF_RE = re.compile(r"^[+-]\s*(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\b", re.MULTILINE)
_TEST_PATH_RE = re.compile(r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$", re.IGNORECASE)


class TemporalLeakageError(RuntimeError):
    """Raised if any commit returned by git history query violates `<= base_sha` ancestry or timestamp."""


@dataclass
class PreTaskCoChangeLedger:
    version: str
    git_available: bool
    base_sha: str
    base_commit_timestamp: int | None
    queried_prod_files: list[str]
    scanned_commits: int
    qualifying_cochange_commits: int
    temporal_ancestry_verified: bool
    file_cochange_counts: dict[str, int]
    file_cochange_scores: dict[str, float]
    method_cochange_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_git(git_dir: Path, args: Sequence[str], timeout: float = 10.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "--git-dir", str(git_dir), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def extract_pre_task_cochange_signals(
    *,
    git_dir: Path | None,
    base_sha: str,
    grounded_prod_files: Sequence[str],
    test_file_method_counts: dict[str, int] | None = None,
    max_commits: int = 80,
    max_files_per_commit: int = 30,
    max_diff_commits_for_methods: int = 12,
    monolith_test_threshold: int = 40,
    verify_ancestry: bool = True,
) -> PreTaskCoChangeLedger:
    """Extract strictly pre-task (`<= base_sha`) file-level and function-level test co-change signals."""
    clean_prod = sorted({str(p).strip("/") for p in grounded_prod_files if p and not _TEST_PATH_RE.search(str(p))})
    empty_ledger = PreTaskCoChangeLedger(
        version=GIT_COCHANGE_VERSION,
        git_available=False,
        base_sha=base_sha,
        base_commit_timestamp=None,
        queried_prod_files=clean_prod,
        scanned_commits=0,
        qualifying_cochange_commits=0,
        temporal_ancestry_verified=False,
        file_cochange_counts={},
        file_cochange_scores={},
        method_cochange_counts={},
    )
    if git_dir is None or not git_dir.is_dir() or not base_sha or not clean_prod:
        if git_dir is not None and git_dir.is_dir() and base_sha:
            empty_ledger.git_available = True
            empty_ledger.temporal_ancestry_verified = True
        return empty_ledger

    # 1. Resolve exact `base_sha` commit timestamp
    r_base = _run_git(git_dir, ["show", "-s", "--format=%H %ct", base_sha], timeout=5.0)
    if r_base.returncode != 0 or not r_base.stdout.strip():
        return empty_ledger
    parts_b = r_base.stdout.strip().split()
    resolved_base_sha = parts_b[0]
    base_ts = int(parts_b[1]) if len(parts_b) >= 2 and parts_b[1].isdigit() else None

    # 2. Query `git log --full-diff` starting strictly at `resolved_base_sha` (only ancestors of `base_sha` are reachable!)
    r_log = _run_git(
        git_dir,
        [
            "log",
            "-n",
            str(max_commits),
            "--full-diff",
            "--name-only",
            "--pretty=format:COMMIT:%H:%ct",
            resolved_base_sha,
            "--",
            *clean_prod,
        ],
        timeout=12.0,
    )
    if r_log.returncode != 0:
        return empty_ledger

    file_counts: Counter[str] = Counter()
    recency_weighted: dict[str, float] = {}
    qualifying_shas: list[str] = []
    scanned = 0

    for idx_blk, blk in enumerate(r_log.stdout.split("COMMIT:")):
        lines = [ln.strip() for ln in blk.splitlines() if ln.strip()]
        if not lines:
            continue
        hdr = lines[0].split(":")
        c_sha = hdr[0].strip()
        c_ts = int(hdr[1]) if len(hdr) >= 2 and hdr[1].isdigit() else None
        scanned += 1

        # Fail-closed temporal check: git commit topologies occasionally have clock skew on ancient merges,
        # so verify true DAG ancestry (`c_sha` MUST be an ancestor of `resolved_base_sha`) whenever `c_ts > base_ts`
        # or on the head of the log when `verify_ancestry` is enabled.
        if verify_ancestry and (idx_blk == 1 or (base_ts is not None and c_ts is not None and c_ts > base_ts)):
            anc = _run_git(git_dir, ["merge-base", "--is-ancestor", c_sha, resolved_base_sha], timeout=4.0)
            if anc.returncode != 0:
                raise TemporalLeakageError(
                    f"Commit {c_sha} is NOT an ancestor of base_sha {resolved_base_sha}!"
                )

        py_files = [f for f in lines[1:] if f.endswith(".py")]
        if len(py_files) < 2 or len(py_files) > max_files_per_commit:
            continue
        t_files = [f for f in py_files if _TEST_PATH_RE.search(f)]
        if not t_files:
            continue

        qualifying_shas.append(c_sha)
        # Compact commit size & recency decay weight (`1 / sqrt(n_files)` * `1 / (1 + 0.08 * rank)`)
        commit_w = (1.0 / (len(py_files) ** 0.5)) * (1.0 / (1.0 + 0.08 * len(qualifying_shas)))
        for tf in t_files:
            file_counts[tf] += 1
            recency_weighted[tf] = recency_weighted.get(tf, 0.0) + commit_w

    # Discount giant monolithic test files (`>= monolith_test_threshold` methods in one file)
    t_sizes = test_file_method_counts or {}
    file_scores: dict[str, float] = {}
    for tf, raw_w in recency_weighted.items():
        n_m = int(t_sizes.get(tf, 1))
        monolith_factor = 0.35 if n_m >= monolith_test_threshold else (0.65 if n_m >= 20 else 1.0)
        file_scores[tf] = round(raw_w * monolith_factor, 5)

    # 3. Function-level co-change extraction on top co-changing test files (`def test_xxx` in unified diff headers)
    method_counts: Counter[str] = Counter()
    top_tfiles = [tf for tf, _ in file_counts.most_common(6)]
    if top_tfiles and qualifying_shas:
        for c_sha in qualifying_shas[:max_diff_commits_for_methods]:
            r_diff = _run_git(
                git_dir,
                ["show", "--unified=0", "--no-color", c_sha, "--", *top_tfiles],
                timeout=5.0,
            )
            if r_diff.returncode != 0 or not r_diff.stdout:
                continue
            cur_file = ""
            seen_in_commit: set[str] = set()
            for ln in r_diff.stdout.splitlines():
                if ln.startswith("+++ b/"):
                    cur_file = ln[6:].strip()
                elif cur_file:
                    m_h = _HUNK_TEST_FN_RE.search(ln)
                    if m_h:
                        seen_in_commit.add(f"{cur_file}::{m_h.group(1).lower()}")
                    else:
                        m_d = _DIFF_TEST_DEF_RE.match(ln)
                        if m_d:
                            seen_in_commit.add(f"{cur_file}::{m_d.group(1).lower()}")
            for key_m in seen_in_commit:
                method_counts[key_m] += 1

    return PreTaskCoChangeLedger(
        version=GIT_COCHANGE_VERSION,
        git_available=True,
        base_sha=resolved_base_sha,
        base_commit_timestamp=base_ts,
        queried_prod_files=clean_prod,
        scanned_commits=scanned,
        qualifying_cochange_commits=len(qualifying_shas),
        temporal_ancestry_verified=True,
        file_cochange_counts=dict(file_counts),
        file_cochange_scores=file_scores,
        method_cochange_counts=dict(method_counts),
    )
