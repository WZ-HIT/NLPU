"""Tokenization and PR-text literal query clause extraction."""
from __future__ import annotations

import re

DEFAULT_STOPWORDS = frozenset(
    (
        "a an the this that these those i we you it its is are was were be been being "
        "to of for from in on at by with without as and or but if then than so "
        "can could should would will may might must do does did done not no "
        "have has had more some any all other only also when where which who "
        "what how why into out up use using used change changes fix fixes fixed "
        "add adds added update updates updated test tests testing support allow "
        "issue pull request pr see https http www com github code example"
    ).split()
)


def tokens(text: str) -> list[str]:
    """CamelCase-aware, Unicode-safe lowercase tokenization."""
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return re.findall(r"[^\W_]+", expanded.casefold(), re.UNICODE)


def extract_query_clauses(
    text: str,
    *,
    max_clauses: int = 16,
    stopwords: frozenset[str] = DEFAULT_STOPWORDS,
    min_length: int = 2,
) -> list[str]:
    """Extract up to `max_clauses` deduplicated literal identifier/word clauses from task text."""
    cleaned = re.sub(r"https?://\S+", " ", text)
    terms: list[str] = []
    seen: set[str] = set()
    for match in re.finditer(r"\b[A-Za-z_][\w]*(?:[./][\w]+)*", cleaned):
        term = match.group().strip("./")
        folded = term.casefold()
        if folded in stopwords or folded in seen or len(term) < min_length:
            continue
        terms.append(term)
        seen.add(folded)
        if len(terms) >= max_clauses:
            break
    return terms
