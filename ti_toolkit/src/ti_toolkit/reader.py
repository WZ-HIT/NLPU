"""Standalone zero-dependency bounded reader for structured test-intention bundles.

This file has NO external or package-relative hard dependencies, so it can be:
1. Imported directly as `ti_toolkit.reader`
2. Copied standalone into any generated bundle as `read.py` for Agent consumption.

Token- and time-saving mechanisms built into this reader:
- Read-only immutable SQLite queries (no full-repo AST re-parsing at query time)
- Byte-capped (default 6,000 B, ceiling 12,000 B) and unit-capped pagination with
  explicit non-lossy JSON text fragmenting for oversized records
- Fingerprint-bound opaque cursors for reproducible search continuation
- Compact search rows (120-char hit snippet + hit field list + score + menu hint)
- Logical Page 1 (core 10 fields) vs Page 2 (extended 8 fields + provenance) split
- Single-field JSON Pointer lookup (`match TEST_ID --ref /facts/calls`)
- Query-time weight preset or JSON override without rebuilding the SQLite index
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import sys
import tokenize
from typing import Any

sys.dont_write_bytecode = True

READER_VERSION = "ti-toolkit-reader-v1"
SORTS = ("field-bm25-v1", "tfidf", "id")
PAGE1_TOP_KEYS = ("identity", "path", "owner", "dependencies", "facts")
PAGE1_FIELDS = (
    "identity",
    "path",
    "owner",
    "dependencies",
    "facts.assertions",
    "facts.assignments",
    "facts.calls",
    "facts.conditions",
    "facts.mock",
    "facts.parameters",
)
PAGE2_FIELDS = (
    "inputs",
    "operations",
    "environment_mock",
    "maintenance.annotations",
    "maintenance.inheritance",
    "maintenance.context_calls",
    "maintenance.imports",
    "maintenance.guards",
    "location",
    "evidence",
    "uncertainties",
    "extraction",
)

BUILTIN_PRESETS: dict[str, dict[str, float]] = {
    "uniform": {f: 1.0 for f in PAGE1_FIELDS},
    "b0_manual": {
        "identity": 8.0,
        "path": 5.0,
        "owner": 5.0,
        "dependencies": 2.0,
        "facts.assertions": 3.0,
        "facts.assignments": 2.0,
        "facts.calls": 4.0,
        "facts.conditions": 1.0,
        "facts.mock": 4.0,
        "facts.parameters": 1.0,
    },
    "g_four_repo_recall100": {
        "identity": 7.0,
        "path": 4.0,
        "owner": 2.0,
        "dependencies": 5.0,
        "facts.assertions": 4.0,
        "facts.assignments": 4.0,
        "facts.calls": 8.0,
        "facts.conditions": 2.0,
        "facts.mock": 1.0,
        "facts.parameters": 2.0,
    },
    "b2_unified_4repo": {
        "identity": 1.3601443955410313,
        "path": 0.609257111553761,
        "owner": 0.3357072473063173,
        "dependencies": 0.0,
        "facts.assertions": 1.0470629089069794,
        "facts.assignments": 0.15498711215533684,
        "facts.calls": 1.1919135904666234,
        "facts.conditions": 0.6555473439557301,
        "facts.mock": 2.857142857142857,
        "facts.parameters": 1.788237432971364,
    },
    "b2_leave_scrapy_out": {
        "identity": 1.7167381974248928,
        "path": 0.0,
        "owner": 1.0729613733905579,
        "dependencies": 0.4291845493562232,
        "facts.assertions": 0.6437768240343348,
        "facts.assignments": 0.4291845493562232,
        "facts.calls": 1.7167381974248928,
        "facts.conditions": 0.2145922746781116,
        "facts.mock": 0.8583690987124464,
        "facts.parameters": 2.918454935622318,
    },
}


def encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def tokens(text: str) -> list[str]:
    expanded = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)
    return re.findall(r"[^\W_]+", expanded.casefold(), re.UNICODE)


def connect_readonly(root: Path) -> sqlite3.Connection:
    db_path = root / ".ti.sqlite3"
    if db_path.is_symlink() or not db_path.is_file():
        raise ValueError("TI database missing or unsafe")
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro&immutable=1", uri=True)


def split_logical_page(record: dict[str, Any], page_number: int) -> dict[str, Any]:
    """Split an 18-field record into Page 1 (core 10 fields) or Page 2 (extended + provenance)."""
    return {k: v for k, v in record.items() if (k in PAGE1_TOP_KEYS) == (page_number == 1)}


def load_record(db: sqlite3.Connection, identity: str) -> dict[str, Any]:
    row = db.execute("SELECT record FROM tests WHERE id=?", (identity,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown source test ID: {identity}")
    return json.loads(row[0])


def load_weights(
    root: Path,
    *,
    preset: str | None = None,
    weights_file: Path | None = None,
) -> tuple[dict[str, float], float]:
    if weights_file is not None:
        payload = json.loads(Path(weights_file).read_text(encoding="utf-8"))
        raw = payload["weights"] if isinstance(payload, dict) and "weights" in payload else payload
        return {str(k): float(v) for k, v in raw.items()}, float(
            payload.get("default_field_weight", 1.0) if isinstance(payload, dict) else 1.0
        )
    if preset is not None:
        if preset not in BUILTIN_PRESETS:
            raise ValueError(f"Unknown preset: {preset}")
        return dict(BUILTIN_PRESETS[preset]), 1.0
    bundle_weights = root / "weights.json"
    if bundle_weights.is_file():
        payload = json.loads(bundle_weights.read_text(encoding="utf-8"))
        raw = payload.get("weights", payload)
        return {str(k): float(v) for k, v in raw.items()}, float(
            payload.get("default_field_weight", 1.0)
        )
    return dict(BUILTIN_PRESETS["b2_unified_4repo"]), 1.0


def paginate_bounded(
    rows: list[Any],
    *,
    offset: int = 0,
    limit: int = 8,
    max_bytes: int = 6000,
) -> dict[str, Any]:
    """Byte-capped pagination that never silently drops oversized records.

    Records exceeding 2,400 UTF-8 bytes are split into explicitly numbered
    `json-text-fragment` units so the Agent can reassemble them without loss.
    """
    cap = max(4096, min(max_bytes, 12000))
    unit_limit = max(1, min(limit, 100))
    pieces: list[Any] = []
    for number, row in enumerate(rows):
        text = encoded(row)
        if len(text.encode("utf-8")) <= 2400:
            pieces.append(row)
        else:
            chunks = [text[i : i + 300] for i in range(0, len(text), 300)]
            pieces.extend(
                {
                    "record": number,
                    "fragment": i,
                    "fragments": len(chunks),
                    "format": "json-text-fragment",
                    "text": chunk,
                }
                for i, chunk in enumerate(chunks)
            )
    if offset > len(pieces):
        raise ValueError("Offset outside results")

    selected: list[Any] = []
    for item in pieces[offset : offset + unit_limit]:
        trial = {
            "items": [*selected, item],
            "offset": offset,
            "next_offset": offset + len(selected) + 1,
            "page_units": "records or explicitly marked fragments",
            "total_units": len(pieces),
        }
        if len(encoded(trial).encode("utf-8")) + 1 > cap:
            break
        selected.append(item)
    next_offset = offset + len(selected)
    return {
        "items": selected,
        "offset": offset,
        "next_offset": next_offset if next_offset < len(pieces) else None,
        "page_units": "records or explicitly marked fragments",
        "total_units": len(pieces),
    }


def make_cursor(binding: str, offset: int) -> str:
    raw = encoded({"v": 1, "b": binding, "o": offset}).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_cursor(value: str, binding: str) -> int:
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.b64decode(padded, altchars=b"-_", validate=True))
        if (
            set(data) != {"v", "b", "o"}
            or data["v"] != 1
            or data["b"] != binding
            or type(data["o"]) is not int
            or data["o"] < 0
        ):
            raise ValueError()
        return data["o"]
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("STALE_OR_INVALID_CURSOR: repeat the initial query") from exc


def search_fingerprint(
    root: Path,
    queries: list[str],
    mode: str,
    selected: list[str],
    file_filter: str | None,
    sort: str,
    weights: dict[str, float],
    default_weight: float,
    details: bool,
) -> str:
    payload = {
        "version": READER_VERSION,
        "query": queries,
        "mode": mode,
        "fields": selected,
        "file": file_filter,
        "sort": sort,
        "weights": sorted(weights.items()),
        "default_weight": default_weight,
        "details": details,
        "db_sha256": sha256_file(root / ".ti.sqlite3"),
    }
    return hashlib.sha256(encoded(payload).encode("utf-8")).hexdigest()


def _score_doc(
    doc: dict[str, Any],
    queries: list[str],
    hits: list[tuple[dict[str, Any], str]],
    stats: dict[str, Any],
    weights: dict[str, float],
    default_weight: float,
    sort: str,
    selected: tuple[str, ...],
) -> float:
    if sort == "id" or not queries:
        return 0.0
    query_terms = set(tokens(" ".join(queries)))
    n = stats["n"]
    df = stats["df"]
    avg_map = stats["avg"]
    allowed = set(selected) if selected else None
    result = 0.0
    for field, vector in doc["vectors"].items():
        if allowed is not None and field not in allowed:
            continue
        weight = weights.get(field, default_weight)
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
            denom_base = 1.2 * (0.25 + 0.75 * length / average)
            for term in sorted(query_terms & vector.keys()):
                freq = df.get(term, 0)
                idf = math.log(1.0 + (n - freq + 0.5) / (freq + 0.5))
                tf = vector[term]
                result += weight * idf * tf * 2.2 / (tf + denom_base)

    for field_item, query in hits:
        if field_item["text"].casefold() == query.casefold():
            weight = weights.get(field_item["field"], default_weight)
            if weight == 0.0:
                continue
            term_idf = sum(
                math.log(1.0 + (n - df.get(t, 0) + 0.5) / (df.get(t, 0) + 0.5))
                for t in sorted(set(tokens(query)))
            )
            result += weight * term_idf
    return result


def search_db(
    db: sqlite3.Connection,
    queries: list[str],
    *,
    weights: dict[str, float],
    default_weight: float = 1.0,
    mode: str = "or",
    selected: tuple[str, ...] | list[str] = (),
    file: str | None = None,
    sort: str = "field-bm25-v1",
    details: bool = False,
    snippet_chars: int = 120,
) -> list[dict[str, Any]]:
    if not queries or any(not q.strip() for q in queries):
        raise ValueError("At least one non-empty --query is required")
    if mode not in ("or", "and") or sort not in SORTS:
        raise ValueError("Invalid search mode or sort")

    metadata = json.loads(db.execute("SELECT value FROM search_metadata").fetchone()[0])
    stats = metadata["statistics"]
    allowed_fields = set(metadata.get("fields", ()))
    if selected and allowed_fields and any(f not in allowed_fields for f in selected):
        raise ValueError("Unknown search field")

    docs: dict[str, dict[str, Any]] = {}
    for identity, path in db.execute("SELECT id, path FROM tests ORDER BY id"):
        if file and path != file:
            continue
        docs[identity] = {"id": identity, "path": path, "fields": [], "vectors": {}}

    for identity, field, ref, evidence, text in db.execute(
        "SELECT test_id, field, ref, evidence, text FROM search"
    ):
        if identity in docs:
            docs[identity]["fields"].append({
                "field": field,
                "ref": ref,
                "evidence": evidence,
                "text": text,
            })

    for identity, raw_vec in db.execute("SELECT test_id, vectors FROM search_vectors"):
        if identity in docs:
            docs[identity]["vectors"] = json.loads(raw_vec)

    selected_tuple = tuple(selected)
    selected_set = set(selected_tuple) if selected_tuple else None
    folded_queries = [(q, q.casefold()) for q in queries]
    rows: list[dict[str, Any]] = []

    for doc in docs.values():
        values = [
            f for f in doc["fields"] if selected_set is None or f["field"] in selected_set
        ]
        hits = [
            (f, q)
            for f in values
            for q, q_fold in folded_queries
            if q_fold in f["text"].casefold()
        ]
        if mode == "and":
            matched_q = {h[1] for h in hits}
            eligible = all(q in matched_q for q in queries)
        else:
            eligible = bool(hits)
        if not eligible:
            continue

        relevance = _score_doc(
            doc, queries, hits, stats, weights, default_weight, sort, selected_tuple
        )
        if details:
            matches_map: dict[tuple[str, str, str], dict[str, Any]] = {}
            for hit, q in hits:
                key = (hit["field"], hit["ref"], hit["evidence"])
                entry = matches_map.setdefault(
                    key,
                    {
                        "field": hit["field"],
                        "ref": hit["ref"],
                        "evidence": hit["evidence"],
                        "clauses": [],
                    },
                )
                qf = q.casefold()
                if qf not in entry["clauses"]:
                    entry["clauses"].append(qf)
            rows.append({
                "identity": doc["id"],
                "score": round(relevance, 8),
                "matches": list(matches_map.values()),
            })
        else:
            best_hit = min(
                hits,
                key=lambda h: (-weights.get(h[0]["field"], default_weight), h[0]["ref"], h[1]),
            )
            raw_text = " ".join(best_hit[0]["text"].split())
            pos = raw_text.casefold().find(best_hit[1].casefold())
            start = max(0, pos - 35) if pos >= 0 else 0
            rows.append({
                "identity": doc["id"],
                "score": round(relevance, 8),
                "fields": sorted({h[0]["field"] for h in hits}),
                "snippet": raw_text[start : start + snippet_chars],
                "menu": f"menu {doc['id']}",
            })

    rows.sort(key=lambda r: (-r["score"], r["identity"]))
    return rows


def json_pointer_lookup(record: dict[str, Any], ref: str) -> Any:
    if not ref or not ref.startswith("/"):
        raise ValueError("match requires a JSON pointer --ref (e.g. /facts/calls)")
    value: Any = record
    try:
        for part in ref[1:].split("/"):
            part = part.replace("~1", "/").replace("~0", "~")
            value = value[int(part)] if isinstance(value, list) else value[part]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise ValueError(f"INVALID_EVIDENCE_REF: {ref}") from exc
    return value


def menu_for_test(db: sqlite3.Connection, identity: str, bundle_mode: str) -> dict[str, Any]:
    record = load_record(db, identity)
    present_page1 = [
        f
        for f in PAGE1_FIELDS
        if (f.split(".")[0] in record and (len(f.split(".")) == 1 or f.split(".")[1] in record.get("facts", {})))
    ]
    present_page2 = [
        f
        for f in PAGE2_FIELDS
        if (
            f.split(".")[0] in record
            and (len(f.split(".")) == 1 or f.split(".")[1] in record.get("maintenance", {}))
        )
    ]
    return {
        "test": identity,
        "bundle_mode": bundle_mode,
        "location": record.get("location"),
        "test_intention": {
            "page1": present_page1,
            "page2": present_page2,
            "read_field": f"match {identity} --ref /FIELD_PATH",
            "read_page1": f"show {identity} --page 1",
            "read_page2": f"show {identity} --page 2" if present_page2 else None,
        },
        "source": f"source {identity}",
    }


def read_verified_source(
    root: Path,
    manifest: dict[str, Any],
    record: dict[str, Any],
    repository: Path,
) -> list[dict[str, Any]]:
    location = record["location"]
    relative = Path(location["path"])
    repo_root = repository.resolve()
    target = repo_root / relative
    if (
        relative.is_absolute()
        or ".." in relative.parts
        or target.is_symlink()
        or not target.resolve().is_relative_to(repo_root)
    ):
        raise ValueError("Unsafe source path")
    expected = manifest.get("source_files", {}).get(relative.as_posix())
    if expected and sha256_file(target) != expected:
        raise ValueError("Base source changed since bundle generation")
    with tokenize.open(target) as stream:
        lines = stream.read().splitlines()
    start = max(0, location["start_line"] - 1)
    end = min(len(lines), location["end_line"])
    return [{"line": n + 1, "source": lines[n]} for n in range(start, end)]


def main(argv: list[str] | None = None, root: Path | str | None = None) -> int:
    bundle_root = Path(root) if root else Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Bounded read-only test-intention reader.")
    parser.add_argument("command", choices=("files", "search", "menu", "show", "match", "source"))
    parser.add_argument("id", nargs="?")
    parser.add_argument("--page", type=int, choices=(1, 2), default=1)
    parser.add_argument("--full", action="store_true", help="Return complete record for `show`")
    parser.add_argument("--file")
    parser.add_argument("--ref", help="JSON pointer for `match`, e.g. /facts/calls")
    parser.add_argument("--query", action="append", default=[])
    parser.add_argument("--search-field", action="append", default=[])
    parser.add_argument("--mode", choices=("or", "and"), default="or")
    parser.add_argument("--sort", choices=SORTS, default="field-bm25-v1")
    parser.add_argument("--details", action="store_true")
    parser.add_argument("--preset", help="Override weights using a built-in preset name")
    parser.add_argument("--weights-file", type=Path, help="Override weights from a JSON file")
    parser.add_argument("--repository", type=Path, help="Repository checkout for `source`")
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--max-bytes", type=int, default=6000)
    parser.add_argument("--cursor", help="Opaque cursor from a previous `search` call")
    parser.add_argument("--bounded", action="store_true", help="Apply byte-capped fragment pagination")
    args = parser.parse_args(argv)

    try:
        if args.offset < 0 or args.limit < 1:
            raise ValueError("Positive --limit and non-negative --offset required")
        manifest = json.loads((bundle_root / "manifest.json").read_text(encoding="utf-8"))
        bundle_mode = manifest.get("bundle_mode", "fast10")

        with connect_readonly(bundle_root) as db:
            if args.command == "files":
                rows = [
                    {"path": p, "tests": c}
                    for p, c in db.execute(
                        "SELECT path, COUNT(*) FROM tests GROUP BY path ORDER BY path"
                    )
                ]
                if args.bounded:
                    output = paginate_bounded(
                        rows, offset=args.offset, limit=args.limit, max_bytes=args.max_bytes
                    )
                else:
                    end = args.offset + args.limit
                    output = {
                        "items": rows[args.offset : end],
                        "total": len(rows),
                        "next_offset": end if end < len(rows) else None,
                    }
            elif args.command == "search":
                weights, default_weight = load_weights(
                    bundle_root, preset=args.preset, weights_file=args.weights_file
                )
                binding = search_fingerprint(
                    bundle_root,
                    args.query,
                    args.mode,
                    args.search_field,
                    args.file,
                    args.sort,
                    weights,
                    default_weight,
                    args.details,
                )
                offset = parse_cursor(args.cursor, binding) if args.cursor else args.offset
                if args.cursor and args.offset:
                    raise ValueError("Use either --cursor or --offset, not both")
                rows = search_db(
                    db,
                    args.query,
                    weights=weights,
                    default_weight=default_weight,
                    mode=args.mode,
                    selected=args.search_field,
                    file=args.file,
                    sort=args.sort,
                    details=args.details,
                )
                if args.bounded or args.cursor:
                    cap = max(4096, min(args.max_bytes, 12000))
                    page_result = paginate_bounded(
                        rows, offset=offset, limit=args.limit, max_bytes=cap
                    )
                    while True:
                        next_off = offset + len(page_result["items"])
                        has_more = next_off < page_result["total_units"]
                        page_result.update(
                            next_offset=next_off if has_more else None,
                            next_cursor=make_cursor(binding, next_off) if has_more else None,
                            matched_test_count=len(rows),
                        )
                        if len(encoded(page_result).encode("utf-8")) + 1 <= cap:
                            break
                        if not page_result["items"]:
                            raise ValueError("OUTPUT_METADATA_EXCEEDS_BUDGET")
                        page_result["items"].pop()
                    output = page_result
                else:
                    end = offset + args.limit
                    output = {
                        "items": rows[offset:end],
                        "total": len(rows),
                        "next_offset": end if end < len(rows) else None,
                        "next_cursor": make_cursor(binding, end) if end < len(rows) else None,
                    }
            elif args.command == "menu":
                if not args.id:
                    raise ValueError("menu requires TEST_ID")
                output = menu_for_test(db, args.id, bundle_mode)
            elif args.command == "show":
                if not args.id:
                    raise ValueError("show requires TEST_ID")
                record = load_record(db, args.id)
                value = record if (args.full or bundle_mode == "fast10") else split_logical_page(record, args.page)
                if args.bounded:
                    output = paginate_bounded(
                        [value], offset=args.offset, limit=args.limit, max_bytes=args.max_bytes
                    )
                else:
                    output = value
            elif args.command == "match":
                if not args.id or not args.ref:
                    raise ValueError("match requires TEST_ID and --ref /FIELD_PATH")
                record = load_record(db, args.id)
                value = {
                    "identity": args.id,
                    "ref": args.ref,
                    "value": json_pointer_lookup(record, args.ref),
                }
                if args.bounded:
                    output = paginate_bounded(
                        [value], offset=args.offset, limit=args.limit, max_bytes=args.max_bytes
                    )
                else:
                    output = value
            else:  # source
                if not args.id:
                    raise ValueError("source requires TEST_ID")
                record = load_record(db, args.id)
                repository = args.repository or bundle_root.parent
                rows = read_verified_source(bundle_root, manifest, record, repository)
                if args.bounded:
                    output = paginate_bounded(
                        rows, offset=args.offset, limit=args.limit, max_bytes=args.max_bytes
                    )
                else:
                    end = args.offset + args.limit
                    output = {
                        "items": rows[args.offset : end],
                        "total": len(rows),
                        "next_offset": end if end < len(rows) else None,
                    }

        print(encoded(output), flush=True)
        return 0
    except (ValueError, OSError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
        print(encoded({"error": type(exc).__name__, "message": str(exc)[:300]}), flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
