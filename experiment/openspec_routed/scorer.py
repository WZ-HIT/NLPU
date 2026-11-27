"""Deterministic, strictly pre-task, leakage-free 0-10 PR Readiness Scorer (v3).

Evaluates 4 interpretable pre-task dimensions (total 0-10) using only public PR
title/body (plus optional verified pre-PR linked issue text):
  D1 (0-3): Substantive Description Richness
  D2 (0-2): Target Anchor Specificity
  D3 (0-3): Desired Behavior & Change Clarity
  D4 (0-2): Scope Boundedness & Self-Containment

Zero LLM calls, zero gold labels, zero diff access.
"""

from __future__ import annotations

import re
from typing import Any

HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
URL_RE = re.compile(r"https?://\S+")

TEMPLATE_HEADER_RE = re.compile(
    r"^\s*#{1,6}\s*(?:"
    r"pr\s+summary|summary|pr\s+checklist|pr\s+quality\s+check|checklist|ai\s+disclosure|"
    r"issue\s+type|component\s+name|additional\s+information|description|motivation|background|"
    r"pandas\s+version\s+checks|reproducible\s+example|bug\s+summary|expected\s+behavior|"
    r"actual\s+outcome|steps\s+to\s+reproduce|code\s+for\s+reproduction|code\s+sample.*|"
    r"problem\s+description|feature\s+type|feature\s+description|linked\s+issue\b.*|"
    r"pre-pr\s+issue\s+comments"
    r")\s*$",
    re.I,
)

BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:"
    r"-\s*\[[ xX/nNaA-]*\]\s*(?:"
    r"(?:closes?|fixes?|resolves?)\s+#?(?:\d+|xxxx|0000).*|"
    r"\[?tests?\s+added.*|"
    r"all\s+\[?code\s+checks?.*|"
    r"added\s+\[?type\s+annotations?.*|"
    r"added\s+an?\s+entry\s+in\s+the\s+latest\s+.*whatsnew.*|"
    r'"?closes\s+#0000"?.*|'
    r"new\s+and\s+changed\s+code\s+is\s+\[?tested.*|"
    r"\*?plotting\s+related\*?\s+features.*|"
    r"\*?new\s+features\*?\s+and\s+\*?api\s+changes\*?.*|"
    r"documentation\s+(?:is\s+updated|complies\s+with).*|"
    r"use\s+an\s+expressive\s+title.*|"
    r"i\s+have\s+reviewed\s+and\s+followed\s+all\s+the\s+\[?contribution\s+guidelines.*|"
    r"if\s+i\s+used\s+ai\s+to\s+develop\s+this\s+pull\s+request.*|"
    r"i\s+did\s+\*?\*?not\*?\*?\s+use\s+ai\s+to\s+develop\s+this\s+pull\s+request.*|"
    r"i\s+used\s+ai\s+to\s+develop\s+this\s+pull\s+request.*|"
    r"i\s+have\s+checked\s+that\s+this\s+issue\s+has\s+not\s+already\s+been\s+reported.*|"
    r"i\s+have\s+confirmed\s+this\s+bug\s+exists.*|"
    r"i\s+have\s+(?:searched|asked).*stackoverflow.*|"
    r"(?:adding|changing|removing)\s+(?:new|existing)\s+functionality\s+to\s+pandas.*|"
    r"\[?(?:flake8|ruff|pre-commit).*|"
    r"code\s+follows.*|"
    r"n/a.*"
    r")|"
    r"(?:-\s*)?(?:bugfix|feature|docs?|test|new\s+module|new\s+plugin)\s+pull\s+request\s*|"
    r"check\s+exactly\s+one\s+of\s+the\s+following.*automated\s+contributions\s+policy.*|"
    r"(?:ai\s+disclosure|no\s+ai(?:\s+was\s+used)?|none\s+used|using\s+claude.*|🤖\s*generated\s+with.*).*|"
    r"signed-off-by:.*|"
    r"co-authored-by:.*|"
    r"\(cherry\s+picked\s+from\s+commit\s+[0-9a-f]+\)\s*|"
    r"backport\s+(?:of|for|pr)\s+(?:https?://github\.com/\S+|#\d+)[:\s].*|"
    r"backport\s+(?:of|for)\s+(?:https?://github\.com/\S+|#\d+)\.?\s*|"
    r"(?:follow[\s-]?up(?:\s+to|\s+on)?|split\s+off\s+from)\s+(?:https?://github\.com/\S+|#\d+)\.?\s*|"
    r"\*\*note\*\*:\s*please\s+read\s+\[this\s+guide\].*|"
    r"(?:none|n/?a)\.?\s*|"
    r"(?:closes?|fixes?|resolves?|addresses?)\s*(?::|\s)\s*(?:https?://github\.com/\S+|#\d+)"
    r"(?:[\s,;]*(?:and\s+)?(?:closes?|fixes?|resolves?|addresses?)?\s*(?:https?://github\.com/\S+|#\d+))*\.?\s*"
    r")$",
    re.I,
)

BARE_PATH_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:`?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.*-]+)+`?)\s*$")
URL_ONLY_LINE_RE = re.compile(r"^\s*https?://\S+\s*$")

BOT_AUTHORS = {
    "codecov", "codecov[bot]", "codspeed-hq[bot]", "meeseeksmachine",
    "github-actions", "github-actions[bot]", "ansibullbot", "ansibotmini",
    "pre-commit-ci[bot]", "dependabot[bot]", "mergify[bot]",
}

BOT_COMMENT_PREFIXES = (
    "files identified in the description:",
    "## [codecov]",
    "<!-- __codspeed_",
)

TRIVIAL_HUMAN_COMMENT_RE = re.compile(
    r"^\s*(?:"
    r"/take|take|\+1|lgtm|bump|ping|"
    r"(?:hi|hello)[,!.\s]*(?:i'?d|i\s+would|i\s+am)\s+(?:like\s+to|interested\s+in)\s+(?:work|take|contribut).*|"
    r"can\s+(?:you|i)\s+(?:assign|explain\s+more|work\s+on).*|"
    r"i'?d\s+like\s+to\s+work\s+on\s+this.*|"
    r"happy\s+to\s+take\s+this.*"
    r")\s*$",
    re.I,
)

OPEN_SCOPE_TITLE_RE = re.compile(
    r"\b(?:"
    r"assorted\s+test\s+fixes|fix\s+typos?|test\s+restructuring|fix\s+broken\s+tests|"
    r"(?:improve|complete)\s+(?:the\s+)?test\s+coverage|"
    r"generalize\s+.*internally|"
    r"address\s+warnings\s+from|"
    r"type\s+(?:the\s+last|spider-related|downloader\s+middleware|tests?\s+(?:related|involving))|"
    r"next\s+refactoring\s+pass|"
    r"warnings\s*[→>-]+\s*errors|"
    r"add\s+python\s+3\.\d+\s+to\s+ci|"
    r"fixes\s+for\s+python\s+3\.\d+|"
    r"unified\s+download\s+handler\s+exceptions|"
    r"provide\s+extras\s+for\s+optional\s+dependencies|"
    r"migrate\s+away\s+from|"
    r"relocate\s+more\s+internal\s+code|"
    r"compatibility\s+fixes\s+for\s+future\s+pytest|"
    r"remove\s+font-related\s+deprecations|"
    r"update\s+module_utils\s+urls\s+unit\s+tests|"
    r"trim\s+\w+\s+from\s+ci\s+matrix|"
    r"clean\s*up\s+.*tests?|misc\s+fixes?"
    r")\b",
    re.I,
)

MULTI_FEATURE_TITLE_RE = re.compile(
    r"\badd\s+support\s+for\s+.+\s+and\s+(?:for\s+)?.+,\s*improve\b",
    re.I,
)

BACKPORT_TITLE_RE = re.compile(r"^(?:\[?(?:backport|stable-\d+\.\d+)\]?)", re.I)

ANCHOR_PATTERNS = [
    re.compile(r"`[A-Za-z_][\w.:/\-\[\]\(\)=*]{2,}`"),
    re.compile(r"\b[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_.]*\b"),
    re.compile(r"\b[A-Z][a-z]+[A-Z][A-Za-z0-9_]*\b"),
    re.compile(r"\b[A-Z]{2,}[a-z]+[A-Za-z0-9_]*\b"),
    re.compile(r"\b[A-Z][A-Z0-9_]{4,}\b"),
    re.compile(r"\b[a-z_][a-z0-9_]*_[a-z0-9_]+\b"),
    re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\(\)"),
    re.compile(r"(?:--[a-z][a-z0-9-]+|\b[\w/-]+\.(?:py|ini|toml|ya?ml)\b)"),
    re.compile(r"\b(?:ansible-test|s3://|pylint|pytest|mypy|tox\.ini)\b", re.I),
]

SHORT_BOUNDED_TARGET_RE = re.compile(
    r"\b(?:"
    r"shutdown\s+signal\s+handlers?|download\s+delay\s+tests?|"
    r"real\s+internet\s+access|100\s*ms\s+before|mismatched\s+font\s+weight\s+warning|"
    r"import\s+tests?|plugin\s+loading|base/default\s+containers?"
    r")\b",
    re.I,
)

SHORT_BOUNDED_ACTION_RE = re.compile(
    r"(?:(?:\b(?:"
    r"drop\s+\w+|deprecat(?:e|ing)\s+\w+|disable\s+\w+|rewrite\s+\w+|replace\s+\w+|"
    r"re-enable\s+\w+|rerun\s+\w+|stop\s+\w+ing|do\s+not\s+\w+|"
    r"fix\s+(?:a\s+)?.*(?:flake|flakiness|plugin\s+loading)|improve\s+a\s+flaky\s+\w+|"
    r"crawl\s+more\s+pages|default\s+to\s+python|merge\s+\w+.*test\s+classes|"
    r"add\s+font\s+family\s+to"
    r"))|→)",
    re.I,
)

BEHAVIOR_PATTERNS = [
    re.compile(r"\b(?:should|expected|expect(?:s|ed|ing)?|instead\s+of|rather\s+than|must\s+not|must\s+be|shall)\b", re.I),
    re.compile(r"\b(?:currently|previously|before|after|now\s+(?:returns?|raises?|uses?|compares?|sets?|converts?|emits?|reports?)|when\s+\w+)\b", re.I),
    re.compile(r"\b(?:raises?|returns?|throws?|fails?\s+(?:with|when|on|to)|crash(?:es)?|overflow|infinite\s+loop|racy|flaky|silently)\b", re.I),
    re.compile(r"\b(?:deprecat(?:e[sd]?|ing|ion)|remov(?:e[sd]?|ing)|replac(?:e[sd]?|ing)|drop(?:ping|ped)?|mandatory|privatiz(?:e[sd]?|ing))\b", re.I),
    re.compile(r"\b(?:root\s+cause|because|due\s+to|causes?|leads?\s+to|results?\s+in|in\s+order\s+to|so\s+that|so\s+it)\b", re.I),
    re.compile(r"\b(?:stop\s+\w+ing|do\s+not|don't|allow\s+\w+|support\s+\w+|reject\s+\w+|prevent\s+\w+|enable\s+\w+|disable\s+\w+|preserve\s+\w+|keep\s+\w+)\b", re.I),
    re.compile(r"(?:>>>|Traceback\s+\(most\s+recent|AssertionError|TypeError|ValueError|OverflowError|KeyError|AttributeError|NameError|IndexError|ConversionError)", re.I),
]

CLEAR_TITLE_CONTRACT_RE = re.compile(
    r"\b(?:"
    r"instead\s+of|when\s+\w+|on\s+\w+\s+errors?|as\s+iso\s+8601|via\s+\w+|"
    r"by\s+\w+ing|not\s+adding|without\s+\w+|only\s+once|from\s+\w+ing|"
    r"return\s+exit\s+code|make\s+\w+.*\b(?:mandatory|enable|break|hard\s+dependency)|"
    r"deprecat(?:e|ing)\s+\w+|drop\s+\w+|stop\s+\w+ing|reject\s+\w+|keep\s+\w+\s+in|"
    r"restore\s+\w+|replace\s+\w+\s+with|serialize\s+\w+\s+as"
    r")\b",
    re.I,
)


def is_bot_comment(author: str | None, body: str) -> bool:
    if author:
        low = author.lower()
        if low in BOT_AUTHORS or low.endswith("[bot]") or low == "bot":
            return True
    b = (body or "").strip().lower()
    return any(b.startswith(p) for p in BOT_COMMENT_PREFIXES)


def count_words(text: str) -> int:
    no_urls = URL_RE.sub(" ", text)
    return len(re.findall(r"[A-Za-z0-9_]+", no_urls))


def clean_pr_body(body: str, drop_bare_paths: bool = True) -> str:
    if not body:
        return ""
    text = HTML_COMMENT_RE.sub("\n", body)
    kept_lines: list[str] = []
    in_code = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if line.strip().startswith("```"):
            in_code = not in_code
            kept_lines.append(line)
            continue
        if in_code:
            kept_lines.append(line)
            continue
        stripped = line.strip()
        if not stripped:
            if kept_lines and kept_lines[-1] != "":
                kept_lines.append("")
            continue
        if TEMPLATE_HEADER_RE.match(stripped):
            continue
        if BOILERPLATE_LINE_RE.match(stripped):
            continue
        if drop_bare_paths and BARE_PATH_LINE_RE.match(stripped):
            continue
        if URL_ONLY_LINE_RE.match(stripped):
            continue
        stripped_clean = re.sub(r"\(Replace\s+xxxx[^)]*\)", "", stripped, flags=re.I).strip()
        if not stripped_clean or stripped_clean in ("---", "___", "***"):
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines).strip()


def clean_issue_block(issue: dict[str, Any]) -> tuple[str, int]:
    """Return (cleaned issue prose, prose word count excluding just repeating title)."""
    ibody = clean_pr_body(issue.get("body") or "", drop_bare_paths=False)
    human_comments = []
    for comment in issue.get("pre_pr_comments") or []:
        if is_bot_comment(comment.get("author"), comment.get("body") or ""):
            continue
        cb = clean_pr_body(comment.get("body") or "", drop_bare_paths=False)
        if not cb or TRIVIAL_HUMAN_COMMENT_RE.match(cb):
            continue
        if count_words(cb) >= 10:
            human_comments.append(cb)
    prose_parts = [p for p in [ibody, "\n".join(human_comments[:5]) if human_comments else ""] if p]
    prose = "\n\n".join(prose_parts).strip()
    ititle = (issue.get("title") or "").strip()
    full = "\n\n".join([p for p in [ititle, prose] if p]).strip()
    return full, count_words(prose)


def extract_anchors(text: str) -> list[str]:
    found: set[str] = set()
    generic = {
        "python", "scrapy", "pandas", "matplotlib", "ansible", "tests", "test", "true", "false",
        "none", "pr", "ci", "bug", "fix", "enh", "depr", "perf", "ref", "tst", "mnt", "doc", "err",
        "regr", "issue", "pull", "request", "summary", "checklist", "windows", "linux", "macos",
        "backport", "stable", "main", "branch", "commit", "ai", "claude", "opus", "sonnet",
    }
    for pat in ANCHOR_PATTERNS:
        for m in pat.findall(text):
            tok = m.strip("`().,:;[]")
            if len(tok) >= 3 and tok.lower() not in generic:
                found.add(tok)
    return sorted(found)


def score_pr_text(
    title: str,
    pr_body: str,
    inlined_issues: list[dict[str, Any]] | None = None,
    skipped_pr_refs: list[dict[str, Any]] | None = None,
    skipped_external_refs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    inlined_issues = inlined_issues or []
    skipped_pr_refs = skipped_pr_refs or []
    skipped_external_refs = skipped_external_refs or []

    clean_body = clean_pr_body(pr_body, drop_bare_paths=True)
    issue_blocks = []
    issue_prose_words = 0
    for iss in inlined_issues:
        block, pw = clean_issue_block(iss)
        if pw > 0:
            issue_blocks.append(block)
            issue_prose_words += pw

    body_words = count_words(clean_body)
    combined_prose = "\n\n".join([p for p in [clean_body, *issue_blocks] if p]).strip()
    full_text = (title.strip() + "\n\n" + combined_prose).strip()

    prose_words = body_words + issue_prose_words
    title_words = count_words(title)
    has_code_snippet = bool(CODE_BLOCK_RE.search(combined_prose)) or (">>>" in combined_prose)

    # D1 (0-3): Substantive Description Richness
    if prose_words >= 75 or (prose_words >= 40 and has_code_snippet):
        d1 = 3
    elif prose_words >= 22 or (prose_words >= 15 and has_code_snippet):
        d1 = 2
    elif prose_words >= 6:
        d1 = 1
    else:
        d1 = 0

    # D2 (0-2): Target Anchor Specificity
    title_anchors = extract_anchors(title)
    all_anchors = extract_anchors(full_text)
    if len(all_anchors) >= 3 or (len(title_anchors) >= 1 and len(all_anchors) >= 2):
        d2 = 2
    elif len(all_anchors) >= 1:
        d2 = 1
    else:
        d2 = 0

    # D3 (0-3): Desired Behavior & Change Boundary Clarity
    beh_hits = sum(1 for pat in BEHAVIOR_PATTERNS if pat.search(full_text))
    title_clear = bool(CLEAR_TITLE_CONTRACT_RE.search(title))
    if (beh_hits >= 4 and prose_words >= 25) or (beh_hits >= 3 and has_code_snippet):
        d3 = 3
    elif (beh_hits >= 2 and prose_words >= 12) or (beh_hits >= 2 and title_clear and len(title_anchors) >= 1):
        d3 = 2
    elif beh_hits >= 1 or title_clear:
        d3 = 1
    else:
        d3 = 0

    # D4 (0-2): Scope Boundedness & Self-Containment
    is_open_scope = bool(OPEN_SCOPE_TITLE_RE.search(title))
    is_multi_feature_no_prose = bool(MULTI_FEATURE_TITLE_RE.search(title)) and prose_words < 20
    is_bare_backport = bool(BACKPORT_TITLE_RE.search(title)) and body_words < 20 and issue_prose_words == 0
    has_unexpanded_pr_dep = bool(skipped_pr_refs) and body_words < 25 and issue_prose_words == 0
    has_unexpanded_issue_only = (
        bool(re.search(r"(?:fixes?|closes?|resolves?)\s+(?:https?://github\.com/\S+|#(?!0000\b)\d+)", pr_body, re.I))
        and issue_prose_words == 0
        and body_words < 15
    )
    has_external_issue_only = bool(skipped_external_refs) and body_words < 20 and issue_prose_words == 0

    has_concrete_title_target = (len(title_anchors) >= 1) or bool(SHORT_BOUNDED_TARGET_RE.search(title))
    has_bounded_title_action = bool(SHORT_BOUNDED_ACTION_RE.search(title)) or title_clear
    is_short_anchored_bounded = (
        prose_words < 22
        and not is_open_scope
        and not is_multi_feature_no_prose
        and not is_bare_backport
        and not has_unexpanded_pr_dep
        and not has_unexpanded_issue_only
        and not has_external_issue_only
        and has_concrete_title_target
        and has_bounded_title_action
    )

    if is_short_anchored_bounded:
        d2 = max(d2, 1)
        d3 = max(d3, 2)
        d4 = 2
    else:
        very_short_no_prose = prose_words == 0 and title_words <= 6
        if (
            is_bare_backport
            or is_multi_feature_no_prose
            or (is_open_scope and prose_words < 60)
            or has_unexpanded_issue_only
            or has_unexpanded_pr_dep
            or has_external_issue_only
            or very_short_no_prose
        ):
            d4 = 0
        elif is_open_scope and prose_words >= 60:
            d4 = 1
        elif prose_words == 0 and not title_clear:
            d4 = 0
        elif prose_words == 0 and title_clear:
            d4 = 1
        else:
            d4 = 2

    total = d1 + d2 + d3 + d4
    group = "2_info_complete" if total >= 5 else "1_info_missing"
    if group == "1_info_missing":
        completeness_subtype = "1_info_missing"
        stage1_route = "1C_INFO_MISSING"
        recommended_spec_mode = "AMBIGUITY_AWARE_GATED_SPEC"
    elif is_short_anchored_bounded or (d1 <= 1 and total <= 6):
        completeness_subtype = "2b_short_anchored_complete"
        stage1_route = "1B_SHORT_ANCHORED"
        recommended_spec_mode = "ANCHOR_FIRST_LIGHTWEIGHT_SPEC"
    elif d4 < 2:
        completeness_subtype = "2a_full_prose_complete"
        stage1_route = "1C_INFO_MISSING"
        recommended_spec_mode = "AMBIGUITY_AWARE_GATED_SPEC"
    else:
        completeness_subtype = "2a_full_prose_complete"
        stage1_route = "1A_FULL_PROSE"
        recommended_spec_mode = "FULL_CONTRACT_SPEC"

    return {
        "d1_richness": d1,
        "d2_anchors": d2,
        "d3_behavior": d3,
        "d4_boundedness": d4,
        "total_score": total,
        "group": group,
        "completeness_subtype": completeness_subtype,
        "stage1_route": stage1_route,
        "recommended_spec_mode": recommended_spec_mode,
        "metrics": {
            "title_words": title_words,
            "clean_pr_body_words": body_words,
            "inlined_issue_prose_words": issue_prose_words,
            "clean_combined_prose_words": prose_words,
            "inlined_issue_count": len(inlined_issues),
            "anchor_count": len(all_anchors),
            "sample_anchors": all_anchors[:8],
            "behavior_pattern_hits": beh_hits,
            "has_code_snippet": has_code_snippet,
            "open_scope_title_flag": is_open_scope,
            "is_bare_backport": is_bare_backport,
            "has_unexpanded_pr_ref_dep": has_unexpanded_pr_dep,
            "is_short_anchored_bounded": is_short_anchored_bounded,
        },
    }


def render_readiness_card_markdown(score: dict[str, Any]) -> str:
    """Render a compact, zero-leakage Stage-1 readiness card for task.md."""
    metrics = score["metrics"]
    flags = []
    if metrics["open_scope_title_flag"]:
        flags.append("open_scope_title")
    if metrics["is_bare_backport"]:
        flags.append("bare_backport")
    if metrics["has_unexpanded_pr_ref_dep"]:
        flags.append("unexpanded_pr_ref_dep")
    if metrics["is_short_anchored_bounded"]:
        flags.append("short_anchored_bounded")
    if metrics["inlined_issue_count"] > 0:
        flags.append(f"pre_pr_issues_inlined={metrics['inlined_issue_count']}")
    anchors = ", ".join(f"`{a}`" for a in metrics["sample_anchors"]) if metrics["sample_anchors"] else "(none detected)"
    flag_text = ", ".join(flags) if flags else "none"
    return (
        "## Requirement Readiness Assessment (Automated Pre-Check)\n\n"
        "This card is computed deterministically from the public task text above only "
        "(no repository diff or hidden labels). Treat it as an initial routing signal and "
        "verify against the base repository before locking scope.\n\n"
        f"- **Readiness Score**: `{score['total_score']}/10` "
        f"(D1 Richness `{score['d1_richness']}/3`, D2 Anchors `{score['d2_anchors']}/2`, "
        f"D3 Behavior Clarity `{score['d3_behavior']}/3`, D4 Boundedness `{score['d4_boundedness']}/2`)\n"
        f"- **Completeness Group**: `{score['group']}` (`{score['completeness_subtype']}`)\n"
        f"- **Suggested Stage-1 Route**: `{score['stage1_route']}` -> `{score['recommended_spec_mode']}`\n"
        f"- **Detected Public Anchors**: {anchors}\n"
        f"- **Structural Signals**: `{flag_text}`\n"
    )
