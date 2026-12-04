"""Field-weighted BM25 / TF-IDF scoring, record projection, and ranking (stdlib only).

All scoring functions accept `weights` explicitly as an argument so multiple weight
profiles (uniform, B0, B2, G, custom) can be evaluated or served side-by-side
without mutating global state.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import math
from typing import Any, Iterator

from .ast_index import encoded
from .constants import (
    ALL_STATIC_18_FIELDS,
    CORE_FIELDS,
    DEFAULT_BM25_B,
    DEFAULT_BM25_K1,
    DEFAULT_FIELD_WEIGHT,
    FACTS_FIELDS,
    SORTS,
)
from .query import tokens

SCORING_VERSION = "field-bm25-v1"

_IGNORED_LEAF_KEYS = frozenset({
    "id",
    "line",
    "start_line",
    "end_line",
    "status",
    "depth",
    "evidence",
})

_IGNORED_STATIC_TI_KEYS = frozenset({
    "id",
    "source",
    "scope",
    "origin_scope",
    "controls",
    "status",
    "basis",
    "reason",
    "runtime_value_evaluated",
    "order_basis",
    "file_sha256",
    "source_sha256",
    "line",
    "related_assignment_lines",
    "call_id",
    "call_source",
    "depth",
    "origin",
})


def iter_leaves(value: Any, pointer: str) -> Iterator[tuple[str, str]]:
    """Yield `(json_pointer, leaf_text)` pairs from a structured record."""
    if isinstance(value, str):
        if value:
            yield pointer, value
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from iter_leaves(child, f"{pointer}/{i}")
    elif isinstance(value, dict):
        for key, child in value.items():
            if key in _IGNORED_LEAF_KEYS:
                continue
            escaped = key.replace("~", "~0").replace("/", "~1")
            yield from iter_leaves(child, f"{pointer}/{escaped}")


def _searchable_texts(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        return [text for item in value for text in _searchable_texts(item)]
    if isinstance(value, dict):
        return [
            text
            for key, item in value.items()
            if key not in _IGNORED_STATIC_TI_KEYS
            for text in _searchable_texts(item)
        ]
    return []


def project_fast10_record(record: dict[str, Any]) -> dict[str, Any]:
    """Project a 10-field core record into searchable units and token vectors."""
    identity = record["identity"]
    path = record["path"]
    owner = record.get("owner", "")
    dependencies = record.get("dependencies", [])
    facts = record.get("facts", {})
    root = {
        "identity": identity,
        "path": path,
        "owner": owner,
        "dependencies": dependencies,
        "facts": facts,
    }
    fields: list[dict[str, str]] = []
    for field in CORE_FIELDS:
        if field.startswith("facts."):
            key = field.split(".", 1)[1]
            value = facts.get(key, [])
            ref = f"/facts/{key}"
            origin = "saved static fact or candidate"
        else:
            value = root[field]
            ref = f"/{field}"
            origin = "saved static candidate" if field == "dependencies" else "saved identity"
        for pointer, text in iter_leaves(value, ref):
            fields.append({"field": field, "ref": pointer, "text": text, "origin": origin})
    return {
        "id": identity,
        "path": path,
        "fields": fields,
        "vectors": vectorize(fields),
    }


def iter_static_ti_units(
    record: dict[str, Any],
    *,
    allowed_fields: tuple[str, ...] = ALL_STATIC_18_FIELDS,
) -> Iterator[tuple[str, str, str, str]]:
    """Yield `(field, ref, evidence_key, text)` units from an 18-field static TI record."""
    for field in allowed_fields:
        parts = field.split(".")
        value: Any = record.get(parts[0])
        if value is None:
            continue
        if len(parts) == 2:
            value = value.get(parts[1]) if isinstance(value, dict) else None
            if value is None:
                continue
        items = value if isinstance(value, list) else [value]
        for i, item in enumerate(items):
            ref = "/" + "/".join(parts) + (f"/{i}" if isinstance(value, list) else "")
            src = (item.get("call_source") or item.get("source")) if isinstance(item, dict) else None
            if isinstance(src, dict):
                key = encoded([src["path"], src["start_line"], src.get("start_column")])
            elif isinstance(item, dict) and "line" in item:
                key = encoded([record["path"], item["line"], None])
            else:
                key = ref
            text = " ".join(_searchable_texts(item))
            if text:
                yield field, ref, key, text
            if field == "inputs" and isinstance(item, dict):
                origin = item.get("origin")
                origin_ref = f"{ref}/origin"
                while isinstance(origin, dict) and isinstance(origin.get("source"), dict):
                    src_o = origin["source"]
                    o_key = encoded([src_o["path"], src_o["start_line"], src_o.get("start_column")])
                    expr = origin.get("expression", "")
                    if expr:
                        yield field, origin_ref, o_key, expr
                    origin = origin.get("upstream")
                    origin_ref += "/upstream"


def project_full18_record(
    record: dict[str, Any],
    *,
    allowed_fields: tuple[str, ...] = ALL_STATIC_18_FIELDS,
) -> dict[str, Any]:
    """Project an 18-field static TI record into searchable units and token vectors."""
    fields = [
        {"field": field, "ref": ref, "evidence": evidence, "text": text}
        for field, ref, evidence, text in iter_static_ti_units(
            record, allowed_fields=allowed_fields
        )
    ]
    return {
        "id": record["identity"],
        "path": record["path"],
        "fields": fields,
        "vectors": vectorize(fields),
    }


def vectorize(fields: list[dict[str, Any]]) -> dict[str, dict[str, int]]:
    """Aggregate per-field term frequency counters."""
    grouped: dict[str, Counter[str]] = defaultdict(Counter)
    for item in fields:
        grouped[item["field"]].update(tokens(item["text"]))
    return {field: dict(counter) for field, counter in grouped.items()}


def compute_statistics(
    documents: list[dict[str, Any]],
    *,
    fields: tuple[str, ...] = CORE_FIELDS,
) -> dict[str, Any]:
    """Compute corpus document count N, document frequency DF, and per-field average lengths."""
    df: Counter[str] = Counter()
    lengths: Counter[str] = Counter()
    all_fields = list(fields)
    known = set(all_fields)
    for doc in documents:
        vocabulary: set[str] = set()
        for field, vector in doc["vectors"].items():
            vocabulary.update(vector.keys())
            lengths[field] += sum(vector.values())
            if field not in known:
                known.add(field)
                all_fields.append(field)
        df.update(vocabulary)
    n = len(documents)
    denom = max(n, 1)
    return {
        "n": n,
        "df": dict(sorted(df.items())),
        "avg": {f: lengths[f] / denom for f in all_fields},
        "version": SCORING_VERSION,
    }


def match_document(
    doc: dict[str, Any],
    queries: list[str] | tuple[str, ...],
    *,
    mode: str = "or",
    fields: tuple[str, ...] | list[str] = (),
) -> tuple[bool, list[tuple[dict[str, Any], str]]]:
    """Check literal case-insensitive OR/AND eligibility and return hit pairs."""
    allowed = set(fields) if fields else None
    values = [f for f in doc["fields"] if allowed is None or f["field"] in allowed]
    folded_queries = [(q, q.casefold()) for q in queries]
    hits = [
        (f, q)
        for f in values
        for q, q_fold in folded_queries
        if q_fold in f["text"].casefold()
    ]
    if not queries:
        return True, hits
    if mode == "and":
        matched_queries = {h[1] for h in hits}
        eligible = all(q in matched_queries for q in queries)
    else:
        eligible = bool(hits)
    return eligible, hits


def bm25_idf(n: int, df_term: int) -> float:
    return math.log(1.0 + (n - df_term + 0.5) / (df_term + 0.5))


def score_document(
    doc: dict[str, Any],
    queries: list[str] | tuple[str, ...],
    hits: list[tuple[dict[str, Any], str]],
    stats: dict[str, Any],
    weights: dict[str, float],
    *,
    sort: str = "field-bm25-v1",
    fields: tuple[str, ...] | list[str] = (),
    default_weight: float = DEFAULT_FIELD_WEIGHT,
    k1: float = DEFAULT_BM25_K1,
    b: float = DEFAULT_BM25_B,
) -> float:
    """Compute field-weighted BM25 (or TF-IDF) plus exact-value match bonus."""
    if sort == "id" or not queries:
        return 0.0
    query_terms = set(tokens(" ".join(queries)))
    n = stats["n"]
    df = stats["df"]
    avg_map = stats["avg"]
    allowed = set(fields) if fields else None
    result = 0.0

    for field, vector in doc["vectors"].items():
        if allowed is not None and field not in allowed:
            continue
        weight = float(weights.get(field, default_weight))
        if weight == 0.0:
            continue
        length = sum(vector.values())
        if sort == "tfidf":
            def _idf(term: str) -> float:
                return math.log((1.0 + n) / (1.0 + df.get(term, 0))) + 1.0

            norm = math.sqrt(
                sum(((1.0 + math.log(tf)) * _idf(t)) ** 2 for t, tf in sorted(vector.items()))
            ) or 1.0
            result += weight * sum(
                (1.0 + math.log(vector[t])) * (_idf(t) ** 2) / norm
                for t in sorted(query_terms)
                if t in vector
            )
        else:
            average = avg_map.get(field) or 1.0
            denom_base = k1 * (1.0 - b + b * length / average)
            for term in sorted(query_terms & vector.keys()):
                idf = bm25_idf(n, df.get(term, 0))
                tf = vector[term]
                result += weight * idf * tf * (k1 + 1.0) / (tf + denom_base)

    for field_item, query in hits:
        if field_item["text"].casefold() == query.casefold():
            weight = float(weights.get(field_item["field"], default_weight))
            if weight == 0.0:
                continue
            term_idf = sum(bm25_idf(n, df.get(t, 0)) for t in sorted(set(tokens(query))))
            result += weight * term_idf
    return result


def rank_documents(
    documents: list[dict[str, Any]],
    stats: dict[str, Any],
    queries: list[str] | tuple[str, ...],
    weights: dict[str, float],
    *,
    mode: str = "or",
    fields: tuple[str, ...] | list[str] = (),
    file: str | None = None,
    sort: str = "field-bm25-v1",
    default_weight: float = DEFAULT_FIELD_WEIGHT,
    limit: int | None = None,
) -> list[tuple[dict[str, Any], list[tuple[dict[str, Any], str]], float]]:
    """Filter and rank documents by descending score, tie-breaking by ascending ID."""
    if sort not in SORTS or mode not in ("and", "or"):
        raise ValueError("INVALID_SEARCH_OPTION")
    ranked = []
    for doc in documents:
        if file and doc["path"] != file:
            continue
        eligible, hits = match_document(doc, queries, mode=mode, fields=fields)
        if eligible:
            relevance = score_document(
                doc,
                queries,
                hits,
                stats,
                weights,
                sort=sort,
                fields=fields,
                default_weight=default_weight,
            )
            ranked.append((doc, hits, relevance))
    ranked.sort(key=lambda row: (-row[2], row[0]["id"]))
    if limit is not None:
        return ranked[:limit]
    return ranked


def json_pointer_get(root: Any, ref: str) -> Any:
    """Resolve an RFC 6901 JSON Pointer inside a nested dict/list."""
    if not ref or not ref.startswith("/"):
        raise ValueError("INVALID_EVIDENCE_REF")
    value = root
    try:
        for part in ref[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            value = value[int(part)] if isinstance(value, list) else value[part]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_EVIDENCE_REF: {ref}") from exc
    return value
