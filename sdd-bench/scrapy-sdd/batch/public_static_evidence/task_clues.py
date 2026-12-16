"""Deterministic public requirement clue extraction with provenance spans.

Extracts explicit code anchors, parameter/value pairs, boundary condition predicates,
environment/backend guards, and expected result/assertion dimensions from public
task markdown without invoking any LLM.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "where",
    "what", "which", "while", "should", "would", "could", "have", "has", "had",
    "does", "did", "not", "are", "was", "were", "been", "being", "will", "can",
    "may", "might", "must", "shall", "fix", "fixes", "fixed", "bug", "issue",
    "closes", "closed", "resolves", "resolved", "pull", "request", "task",
    "repository", "base", "commit", "title", "body", "referenced", "pre",
    "issues", "same", "created", "before", "summary", "description", "test",
    "tests", "testing", "python", "true", "false", "none", "return", "returns",
    "value", "values", "error", "errors", "using", "used", "use", "make", "add",
    "added", "adding", "update", "updated", "remove", "removed", "support",
    "change", "changes", "changed", "also", "only", "more", "some", "other",
    "than", "then", "there", "here", "just", "like", "such", "each", "both",
}

BACKTICK_RE = re.compile(r"`([^`\n]{1,120})`")
IDENT_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,}(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b")
CALL_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_.]*)\s*\(([^()\n]{0,120})\)")
KWARG_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(['\"][^'\"\n]{0,60}['\"]|[A-Za-z0-9_.-]+)")
PY_PATH_RE = re.compile(r"(?<![A-Za-z0-9_/.-])([A-Za-z0-9_][A-Za-z0-9_./-]*\.py)\b")
EXC_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning))\b")
VERSION_RE = re.compile(r"\b(?:python|py|v)?\s*(\d+\.\d+(?:\.\d+)?)\b", re.IGNORECASE)

KNOWN_BACKENDS_AND_ENGINES = {
    "pyarrow", "arrow", "numba", "cython", "c", "python", "lightgbm", "xgboost",
    "pgf", "pdf", "ps", "svg", "agg", "cairo", "macosx", "tkagg", "qt",
    "mysql", "postgresql", "postgres", "sqlite", "oracle",
    "twisted", "asyncio", "http2", "h2", "urllib3", "wasm",
}

PREDICATE_RULES: list[tuple[str, str, re.Pattern[str]]] = [
    (
        "SINGLE_LINE_NO_TRAILING_NEWLINE",
        "单行且末尾无换行符输入",
        re.compile(
            r"(single[- ]line.*?(?:without|no|missing|lack\w*).*?newline|"
            r"(?:without|no|missing).*?trailing\s+newline)",
            re.IGNORECASE,
        ),
    ),
    (
        "QUOTED_OR_MULTILINE_NEWLINE",
        "引号内换行或多行字段边界输入",
        re.compile(r"(quoted\s+(?:multi-?line|newline)|multi-?line\s+field)", re.IGNORECASE),
    ),
    (
        "EMPTY_OR_ZERO_LENGTH",
        "空输入、空容器或零长度边界",
        re.compile(r"\b(empty\s+(?:string|list|dict|array|dataframe|series|column|file|input)|zero[- ]length)\b", re.IGNORECASE),
    ),
    (
        "DUPLICATE_OR_MANGLED_KEYS",
        "重复列名或重复键输入",
        re.compile(r"\b(duplicate\s+(?:column|key|name|field)s?|mangled\s+column)\b", re.IGNORECASE),
    ),
    (
        "NUMERIC_TYPE_OR_SCALAR_VALIDATION",
        "数值类型（int/float/uint8）或标量参数合法性校验",
        re.compile(
            r"\b(parameter\s+validation|validate\s+parameter|check_scalar|check_param|"
            r"uint8|int\s+vs\s+float|non-contiguous|float\s+for\s+int|invalid\s+parameter)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "REGEX_WHITESPACE_OR_URL_ESCAPE",
        "正则空白转义（\\s/\\S）或 URI 百分号转义字符",
        re.compile(r"(\\[sS]\b|whitespace\s+character|percent[- ]escap|escaped\s+url|query\s+param.*saniti[sz])", re.IGNORECASE),
    ),
    (
        "SPARSE_MATRIX_INPUT",
        "稀疏矩阵（scipy.sparse / csr_matrix）输入",
        re.compile(r"\b(sparse\s+[xy]|scipy\.sparse|csr_matrix|csc_matrix|issparse)\b", re.IGNORECASE),
    ),
]

RESULT_DIMENSION_RULES: list[tuple[str, re.Pattern[str]]] = [
    ("ORDER_OR_TOPOLOGICAL_SEQUENCE", re.compile(r"\b(topological|order(?:ing|ed)?|sort(?:ed|ing)?|sequence)\b", re.IGNORECASE)),
    ("TYPE_DTYPE_OR_PRECISION", re.compile(r"\b(dtype|precision|return\s+type|overflow|uint8|float64|int64)\b", re.IGNORECASE)),
    ("HTML_OR_TEXT_REPLACEMENT", re.compile(r"\b(html|base\s+tag|base\s+url|regex\s+replace|open_in_browser|hatch|glyph|cursor)\b", re.IGNORECASE)),
    ("EXCEPTION_OR_WARNING_CONTRACT", re.compile(r"\b(deprecat\w+|warning|RuntimeWarning|FutureWarning|UserWarning|raises?|TypeError|ValueError|OverflowError)\b", re.IGNORECASE)),
    ("STATE_OR_DIRECT_ASSIGNMENT", re.compile(r"\b(direct\s+assignment|setitem|loc\s+set|in-?place|mutat\w+|cache|lazy\s+import)\b", re.IGNORECASE)),
]


@dataclass
class TaskSpan:
    line_start: int
    line_end: int
    quote: str


@dataclass
class TaskClues:
    explicit_paths: list[dict[str, Any]] = field(default_factory=list)
    explicit_symbols: list[dict[str, Any]] = field(default_factory=list)
    inferred_symbol_stems: list[dict[str, Any]] = field(default_factory=list)
    explicit_kwargs: list[dict[str, Any]] = field(default_factory=list)
    exceptions_and_warnings: list[dict[str, Any]] = field(default_factory=list)
    backends_and_guards: list[dict[str, Any]] = field(default_factory=list)
    boundary_predicates: list[dict[str, Any]] = field(default_factory=list)
    result_dimensions: list[dict[str, Any]] = field(default_factory=list)
    sub_requirements: list[dict[str, Any]] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clean_markdown_lines(task_markdown: str) -> list[tuple[int, str]]:
    """Keep 1-based line numbers while stripping HTML comments and metadata headers."""
    out: list[tuple[int, str]] = []
    in_comment = False
    for idx, raw in enumerate(task_markdown.splitlines(), 1):
        s = raw.strip()
        if not in_comment and "<!--" in s:
            if "-->" in s:
                s = re.sub(r"<!--.*?-->", "", s).strip()
            else:
                in_comment = True
                continue
        elif in_comment:
            if "-->" in s:
                in_comment = False
            continue
        if not s:
            continue
        if s.startswith(("Repository: `", "Pull request: `", "Base commit: `", "Created before PR (")):
            continue
        out.append((idx, s))
    return out


def _expand_camel_or_acronym_stems(sym: str) -> list[str]:
    """Deterministically generate fuzzy stems for acronym/CamelCase variants (e.g. LinearSVM -> linearsv)."""
    stems: list[str] = []
    leaf = sym.split(".")[-1]
    low = leaf.lower()
    if len(low) >= 5:
        if low.endswith("svm"):
            stems.append(low[:-1])  # linearsvm -> linearsv (matches LinearSVC / LinearSVR)
        parts = re.findall(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|\d+", leaf)
        if len(parts) >= 2:
            joined = "_".join(p.lower() for p in parts if len(p) >= 2)
            if joined and joined != low:
                stems.append(joined)
    return stems


def extract_task_clues(task_markdown: str) -> TaskClues:
    """Deterministically parse public `task.md` into explicit and inferred clues with line provenance."""
    cleaned = _clean_markdown_lines(task_markdown)
    clues = TaskClues()

    seen_paths: set[str] = set()
    seen_syms: set[str] = set()
    seen_inferred: set[str] = set()
    seen_kwargs: set[tuple[str, str]] = set()
    seen_exc: set[str] = set()
    seen_guards: set[str] = set()
    seen_preds: set[str] = set()
    seen_dims: set[str] = set()
    kw_freq: dict[str, int] = {}

    for lineno, line in cleaned:
        quote = line[:160]
        span = {"line_start": lineno, "line_end": lineno, "quote": quote}

        for m in PY_PATH_RE.finditer(line):
            p = m.group(1).lstrip("./")
            if p not in seen_paths:
                seen_paths.add(p)
                clues.explicit_paths.append({"path": p, "span": span})

        # Backticked code fragments carry high-precision explicit symbols
        for m in BACKTICK_RE.finditer(line):
            frag = m.group(1).strip()
            for cm in CALL_RE.finditer(frag):
                fn = cm.group(1).strip(".")
                if fn and fn.lower() not in STOPWORDS and fn not in seen_syms:
                    seen_syms.add(fn)
                    clues.explicit_symbols.append({"symbol": fn, "source": "backtick_call", "span": span})
            for idm in IDENT_RE.finditer(frag):
                tok = idm.group(1).strip(".")
                if len(tok) >= 3 and tok.lower() not in STOPWORDS and not tok.isdigit():
                    if tok not in seen_syms:
                        seen_syms.add(tok)
                        clues.explicit_symbols.append({"symbol": tok, "source": "backtick_ident", "span": span})

        # Calls and kwargs in prose/code blocks
        for cm in CALL_RE.finditer(line):
            fn = cm.group(1).strip(".")
            if len(fn) >= 3 and fn.lower() not in STOPWORDS and fn not in seen_syms:
                seen_syms.add(fn)
                clues.explicit_symbols.append({"symbol": fn, "source": "call_expr", "span": span})

        for km in KWARG_RE.finditer(line):
            k, v = km.group(1), km.group(2).strip("'\"")
            if len(k) >= 2 and (k, v) not in seen_kwargs:
                seen_kwargs.add((k, v))
                clues.explicit_kwargs.append({"param": k, "value": v, "span": span})
                if v.lower() in KNOWN_BACKENDS_AND_ENGINES and v.lower() not in seen_guards:
                    seen_guards.add(v.lower())
                    clues.backends_and_guards.append({"guard": v.lower(), "kind": "kwarg_backend", "span": span})

        # CamelCase or snake_case identifiers in prose (especially Title)
        for idm in IDENT_RE.finditer(line):
            tok = idm.group(1).strip(".")
            low = tok.lower()
            if low in KNOWN_BACKENDS_AND_ENGINES and low not in seen_guards:
                seen_guards.add(low)
                clues.backends_and_guards.append({"guard": low, "kind": "backend_token", "span": span})
            is_code_like = ("_" in tok or "." in tok or (any(c.isupper() for c in tok[1:]) and any(c.islower() for c in tok)))
            if is_code_like and len(tok) >= 4 and low not in STOPWORDS:
                if tok not in seen_syms:
                    seen_syms.add(tok)
                    clues.explicit_symbols.append({"symbol": tok, "source": "prose_code_token", "span": span})
            if len(low) >= 3 and low not in STOPWORDS and not low.isdigit():
                kw_freq[low] = kw_freq.get(low, 0) + (3 if lineno <= 14 else 1)

        for em in EXC_RE.finditer(line):
            exc = em.group(1)
            if exc not in seen_exc:
                seen_exc.add(exc)
                clues.exceptions_and_warnings.append({"name": exc, "span": span})

        for pid, desc, pat in PREDICATE_RULES:
            if pid not in seen_preds and pat.search(line):
                seen_preds.add(pid)
                clues.boundary_predicates.append({"predicate_id": pid, "description": desc, "span": span})

        for did, pat in RESULT_DIMENSION_RULES:
            if did not in seen_dims and pat.search(line):
                seen_dims.add(did)
                clues.result_dimensions.append({"dimension": did, "span": span})

        # Bullet items or numbered items as candidate sub-requirements (Category 10)
        if re.match(r"^([-*]|\d+\.)\s+\S+", line) and "[x]" not in line.lower() and "[ ]" not in line.lower():
            if len(line) >= 18 and not line.lower().startswith(("- **@", "- bugfix", "- feature", "- test pull")):
                if len(clues.sub_requirements) < 8:
                    clues.sub_requirements.append({"text": line[:140], "span": span})

    # Multi-line boundary predicate check across joined cleaned text (e.g. Title + Body)
    joined_text = "\n".join(line for _, line in cleaned)
    for pid, desc, pat in PREDICATE_RULES:
        if pid not in seen_preds:
            m = pat.search(joined_text)
            if m:
                seen_preds.add(pid)
                first_ln = cleaned[0][0] if cleaned else 1
                clues.boundary_predicates.append({
                    "predicate_id": pid,
                    "description": desc,
                    "span": {"line_start": first_ln, "line_end": first_ln, "quote": m.group(0)[:140]},
                })

    # Generate inferred stems separately from explicit symbols (Section 6.2 Rule 1)
    for item in clues.explicit_symbols:
        for st in _expand_camel_or_acronym_stems(item["symbol"]):
            if st not in seen_inferred:
                seen_inferred.add(st)
                clues.inferred_symbol_stems.append({
                    "stem": st,
                    "derived_from": item["symbol"],
                    "span": item["span"],
                })

    # Check skip / xfail / version guard mentions
    if re.search(r"\b(xfail|skip|skipif|importorskip|deprecated|version)\b", joined_text, re.IGNORECASE):
        for vm in VERSION_RE.finditer(joined_text):
            ver = vm.group(1)
            if ver not in seen_guards and len(clues.backends_and_guards) < 12:
                seen_guards.add(ver)
                first_ln = cleaned[0][0] if cleaned else 1
                clues.backends_and_guards.append({
                    "guard": ver,
                    "kind": "version_token",
                    "span": {"line_start": first_ln, "line_end": first_ln, "quote": vm.group(0)},
                })

    ranked_kws = sorted(kw_freq.items(), key=lambda kv: (-kv[1], kv[0]))
    clues.keywords = [k for k, _ in ranked_kws[:40]]
    return clues
