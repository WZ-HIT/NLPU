"""Strictly pre-PR issue enrichment and task.md rendering for OpenSpec-Routed v1.

Guarantees:
1. Same-repository referenced Issues only (no PRs, no external repos).
2. Strict temporal guard: issue.createdAt < pr_created_at and comment.createdAt < pr_created_at.
3. Fail-closed verification of cache SHA-256 and timestamps.
4. Decoupled feature switches:
   - inline_issues=False, routed_spec=False -> byte-for-byte identical to baseline task.md
   - inline_issues=True  -> appends verified pre-PR issues section
   - routed_spec=True    -> appends deterministic 0-10 readiness card
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .scorer import (
    TRIVIAL_HUMAN_COMMENT_RE,
    count_words,
    is_bot_comment,
    render_readiness_card_markdown,
    score_pr_text,
)

MAX_ISSUE_BODY_CHARS = 8000
MAX_COMMENT_CHARS = 2500
MAX_COMMENTS_PER_ISSUE = 6


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _parse_iso(ts: str | None) -> str:
    if not isinstance(ts, str) or not ts.strip():
        raise ValueError("Missing ISO-8601 timestamp in pre-PR issue cache")
    # GitHub timestamps are UTC ISO-8601 (YYYY-MM-DDTHH:MM:SSZ), lexicographically ordered.
    value = ts.strip()
    if len(value) < 19 or "T" not in value or not value.endswith("Z"):
        raise ValueError(f"Unsupported timestamp format: {ts!r}")
    return value


def verify_pre_pr_record(record: dict[str, Any]) -> None:
    """Fail-closed check that every inlined issue and comment strictly precedes pr_created_at."""
    pr_created = _parse_iso(record.get("pr_created_at"))
    for issue in record.get("inlined_issues") or []:
        issue_created = _parse_iso(issue.get("createdAt"))
        if not (issue_created < pr_created):
            raise ValueError(
                f"Temporal leakage violation in PR {record.get('pr_id')}: "
                f"issue #{issue.get('number')} createdAt={issue_created} >= pr_created_at={pr_created}"
            )
        for comment in issue.get("pre_pr_comments") or []:
            comment_created = _parse_iso(comment.get("createdAt"))
            if not (comment_created < pr_created):
                raise ValueError(
                    f"Temporal leakage violation in PR {record.get('pr_id')}: "
                    f"issue #{issue.get('number')} comment createdAt={comment_created} >= pr_created_at={pr_created}"
                )


def load_verified_issue_cache(
    cache_path: Path,
    *,
    expected_sha256: str | None = None,
) -> dict[tuple[str, int], dict[str, Any]]:
    """Load and verify the enriched pre-PR issue JSONL cache keyed by (repo, pr_id)."""
    if expected_sha256 is not None:
        actual = sha256_file(cache_path)
        if actual != expected_sha256:
            raise ValueError(f"Issue cache SHA-256 mismatch: expected {expected_sha256}, got {actual}")
    records: dict[tuple[str, int], dict[str, Any]] = {}
    for line in cache_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        verify_pre_pr_record(item)
        key = (str(item["repo"]), int(item["pr_id"]))
        if key in records:
            raise ValueError(f"Duplicate cache entry for {key}")
        records[key] = item
    return records


def _truncate(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n\n[... truncated for context budget ...]"


def render_pre_pr_issues_markdown(inlined_issues: list[dict[str, Any]]) -> tuple[str, list[int]]:
    """Render strictly pre-PR same-repo issues (excluding bots and trivial chatter)."""
    if not inlined_issues:
        return "", []
    blocks: list[str] = []
    issue_numbers: list[int] = []
    for issue in inlined_issues:
        number = int(issue["number"])
        issue_numbers.append(number)
        title = (issue.get("title") or "").strip()
        created_at = (issue.get("createdAt") or "").strip()
        body = _truncate(issue.get("body") or "", MAX_ISSUE_BODY_CHARS)
        lines = [f"### Issue #{number}: {title}", f"Created before PR (`{created_at}`).", ""]
        if body:
            lines.append(body)
        else:
            lines.append("(empty issue body)")

        kept_comments: list[tuple[str, str, str]] = []
        for comment in issue.get("pre_pr_comments") or []:
            c_author = comment.get("author") or "unknown"
            c_body = (comment.get("body") or "").strip()
            if is_bot_comment(c_author, c_body):
                continue
            if not c_body or TRIVIAL_HUMAN_COMMENT_RE.match(c_body):
                continue
            if count_words(c_body) < 6:
                continue
            kept_comments.append((c_author, comment.get("createdAt") or "", _truncate(c_body, MAX_COMMENT_CHARS)))
            if len(kept_comments) >= MAX_COMMENTS_PER_ISSUE:
                break

        if kept_comments:
            lines.append("")
            lines.append("#### Pre-PR Issue Comments")
            for c_author, c_ts, c_body in kept_comments:
                lines.append("")
                lines.append(f"- **@{c_author}** (`{c_ts}`):")
                lines.append("")
                lines.append(c_body)
        blocks.append("\n".join(lines).strip())

    section = "## Referenced Pre-PR Issues (Same Repository)\n\n" + "\n\n---\n\n".join(blocks) + "\n"
    return section, issue_numbers


def render_task_markdown(
    *,
    repository: str,
    pr_id: int,
    base_sha: str,
    title: str,
    body: str,
    inline_issues: bool,
    routed_spec: bool,
    cache_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically render experiment-inputs/task.md and provenance metadata.

    When both inline_issues=False and routed_spec=False, returns the exact
    baseline task.md format byte-for-byte.
    """
    base_md = (
        f"# Pull request task\n\n"
        f"Repository: `{repository}`\n\n"
        f"Pull request: `{pr_id}`\n\n"
        f"Base commit: `{base_sha}`\n\n"
        f"## Title\n\n{title}\n\n"
        f"## Body\n\n{body}\n"
    )

    inlined_issues: list[dict[str, Any]] = []
    skipped_pr_refs: list[dict[str, Any]] = []
    skipped_external_refs: list[dict[str, Any]] = []
    if cache_record is not None:
        verify_pre_pr_record(cache_record)
        if cache_record.get("base_sha") and cache_record["base_sha"] != base_sha:
            raise ValueError(
                f"Base SHA mismatch in issue cache for {repository}#{pr_id}: "
                f"cache={cache_record['base_sha']} task={base_sha}"
            )
        skipped_pr_refs = list(cache_record.get("skipped_pr_refs") or [])
        skipped_external_refs = list(cache_record.get("skipped_external_refs") or [])
        if inline_issues:
            inlined_issues = list(cache_record.get("inlined_issues") or [])

    issues_md = ""
    inlined_issue_numbers: list[int] = []
    if inline_issues and inlined_issues:
        issues_md, inlined_issue_numbers = render_pre_pr_issues_markdown(inlined_issues)

    score = None
    card_md = ""
    if routed_spec:
        score = score_pr_text(
            title=title,
            pr_body=body,
            inlined_issues=inlined_issues if inline_issues else [],
            skipped_pr_refs=skipped_pr_refs,
            skipped_external_refs=skipped_external_refs,
        )
        card_md = render_readiness_card_markdown(score)

    parts = [base_md]
    if issues_md:
        parts.append("\n" + issues_md)
    if card_md:
        parts.append("\n" + card_md)
    rendered = "".join(parts)

    approved_public_parts = [title, body]
    if issues_md:
        approved_public_parts.append(issues_md)
    if card_md:
        approved_public_parts.append(card_md)
    approved_public_text = "\n".join(approved_public_parts)

    return {
        "task_md": rendered,
        "approved_public_text": approved_public_text,
        "inlined_issue_numbers": inlined_issue_numbers,
        "readiness_score": score,
    }
