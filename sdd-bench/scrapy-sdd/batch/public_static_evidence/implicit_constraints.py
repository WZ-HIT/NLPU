"""Upstream Problem 1 (`BaseProdImplicitSpec`): Zero-oracle implicit production contract recovery.

Recovers missing implicit production contracts for terse `task.md` requirements (especially
`without_inlined_issue` PRs) strictly from public `task.md` text and the pre-task `base`
repository snapshot (`RepoSourceIndex` + base production `.py` ASTs).

Incorporates all Gate-A mandatory safeguards:
1. Full-length AST string & format-template (`f-string` / `%` / `.format()`) mining (`C2`)
   bypassing `source_index.py`'s 80-character `str_samples` cap without mutating cache schemas.
2. Boilerplate/URL de-noising and strict ambiguity/IDF bounds (`1 <= prod_defs <= 8` or
   module-path disambiguated; `<= 4` matching production files) on `repo_grounded_anchors`;
   non-`.py` paths used strictly as directory/module-stem disambiguators (`0` non-`.py` targets).
3. Hardened `C1` `net_new_api_veto` requiring `not has_kwarg` across MRO, explicit syntactic
   new-API evidence, and global absence across `prod_by_leaf_lower` + class/instance attributes.
4. Normalized ratios alongside bounded counts so downstream discriminators never leak PR length.
5. `<= 1,200 B` `Implicit Production Contract Card` renderer with programmatic zero-leakage
   audit (`0` test paths, `0` test function/class names, `100%` verified base production spans).
"""
from __future__ import annotations

import ast
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
import hashlib
import math
from pathlib import Path
import re
from typing import Any
import warnings

from .source_index import PORTABLE_TEST_RE, RepoSourceIndex, dotted_expr, safe_unparse
from .task_clues import KNOWN_BACKENDS_AND_ENGINES, STOPWORDS, TaskClues, extract_task_clues

IMPLICIT_SPEC_VERSION = "v53-base-prod-implicit-spec-v1.0"
DEFAULT_CONTRACT_CARD_MAX_BYTES = 1200
POOL_RRF_K = 60.0

_MD_LINK_URL_RE = re.compile(r"\]\(https?://[^\s)]+\)")
_BARE_URL_RE = re.compile(r"https?://\S+")
_NOISE_DOMAIN_OR_DOC_RE = re.compile(
    r"(?:^|\.)(?:org|com|io|net|edu|gov|html?|rst|md|txt|ya?ml|json|toml|cfg|ini|pdf|svg|png|jpe?g|gif)$",
    re.IGNORECASE,
)
_NON_LIBRARY_PROD_DIR_RE = re.compile(
    r"(?:^|/)(?:docs?|examples?|galleries|tutorials?|benchmarks?|hacking|scripts|tools|_?vendor|_?extern)/",
    re.IGNORECASE,
)
_NOISE_TOKEN_SET = {
    "xxxx", "0000", "github", "gitlab", "readthedocs",
    "peps", "cpython", "travis", "appveyor", "codecov", "flake8", "black",
    "type", "name", "summary", "api", "component",
}
_GENERIC_PROSE_WORDS = STOPWORDS | {
    "allow", "allowed", "allows", "also", "always", "another", "apply", "applied",
    "argument", "arguments", "attribute", "attributes", "author", "avoid", "backport",
    "base", "based", "because", "before", "behavior", "behaviour", "better", "block",
    "blocked", "body", "branch", "break", "broken", "build", "built", "call", "called",
    "calling", "calls", "case", "cases", "cause", "caused", "causes", "check", "checked",
    "checking", "checks", "class", "classes", "clean", "cleaner", "close", "code",
    "column", "columns", "command", "commands", "comment", "common", "complete",
    "completed", "completes", "config", "consistent", "consistently", "container",
    "containers", "convert", "converted", "converting", "correct", "correctly",
    "coverage", "create", "created", "current", "currently", "custom", "data",
    "default", "defaults", "define", "defined", "delete", "deleted", "deprecate",
    "deprecated", "deprecation", "deprecations", "description", "detail", "details",
    "different", "direct", "directly", "disable", "disabled", "discard", "docs",
    "document", "documentation", "does", "done", "dont", "down", "drop", "dropped",
    "empty", "enable", "enabled", "ensure", "ensures", "entry", "entries", "example",
    "existing", "expect", "expected", "explicit", "explicitly", "extra", "fail",
    "failed", "failing", "fails", "failure", "feature", "features", "field", "fields",
    "file", "files", "filter", "find", "first", "flag", "flags", "follow", "following",
    "format", "found", "from", "func", "function", "functions", "general", "generalize",
    "generate", "generated", "handle", "handled", "handler", "handlers", "handling",
    "have", "helper", "helpers", "high", "http", "https", "idea", "ignore", "ignored",
    "implement", "implemented", "import", "imports", "improve", "improved", "improves",
    "include", "includes", "including", "incorrect", "increase", "index", "info",
    "init", "initial", "input", "inputs", "instead", "internal", "internally",
    "introduce", "introduced", "invalid", "item", "items", "iter", "keep", "keeps",
    "keyword", "kind", "know", "kwarg", "kwargs", "large", "last", "later", "level",
    "library", "line", "lines", "link", "linked", "list", "lists", "load", "local",
    "loop", "make", "makes", "making", "manager", "many", "match", "matches", "mean",
    "means", "merge", "merged", "message", "messages", "method", "methods", "minor",
    "missing", "mode", "model", "models", "modify", "modified", "module", "modules",
    "more", "most", "move", "moved", "multi", "multiple", "name", "named", "names",
    "need", "needed", "needs", "never", "newer", "next", "normal", "note", "notes",
    "number", "numbers", "object", "objects", "obsolete", "occur", "occurs", "only",
    "open", "opening", "operation", "operations", "option", "optional", "options",
    "order", "origin", "original", "other", "others", "output", "outputs", "over",
    "package", "param", "parameter", "parameters", "params", "parse", "part", "pass",
    "passed", "passes", "patch", "patches", "path", "paths", "pattern", "patterns",
    "perf", "performance", "place", "places", "please", "point", "possible", "prefix",
    "prevent", "previous", "previously", "print", "problem", "process", "processes",
    "proper", "properly", "property", "proposed", "provide", "provides", "public",
    "pull", "query", "raise", "raised", "raises", "raising", "read", "real", "reason",
    "reduce", "reduction", "reductions", "refactor", "refactored", "reference",
    "referenced", "refs", "regression", "related", "release", "remove", "removed",
    "removes", "removing", "rename", "renamed", "replace", "replaced", "report",
    "reported", "reports", "repr", "request", "requests", "require", "required",
    "requires", "reset", "resolve", "result", "results", "retry", "retries", "retrying",
    "return", "returned", "returning", "returns", "reverse", "right", "root", "rule",
    "rules", "running", "runs", "safe", "same", "sample", "samples", "save", "saved",
    "second", "section", "select", "self", "send", "series", "server", "service",
    "setting", "settings", "setup", "short", "show", "shown", "side", "silent",
    "silently", "similar", "simple", "since", "single", "site", "size", "skip",
    "skipped", "skips", "slow", "slowdown", "small", "some", "something", "sometimes",
    "source", "specific", "speed", "split", "start", "state", "static", "status",
    "still", "stop", "store", "stored", "stores", "stream", "string", "strings",
    "style", "suite", "summary", "support", "supported", "supporting", "supports",
    "sure", "system", "table", "tables", "take", "taken", "target", "targets", "task",
    "tell", "temp", "template", "test", "tested", "testing", "tests", "text", "texts",
    "thank", "thanks", "that", "their", "them", "then", "there", "these", "they",
    "thing", "think", "third", "this", "those", "thread", "threads", "through",
    "ticket", "time", "timeout", "timeouts", "title", "todo", "token", "tokens",
    "tool", "tools", "total", "track", "tracking", "tree", "true", "type", "typed",
    "types", "typing", "under", "unexpected", "unintended", "unit", "units", "unknown",
    "until", "untyped", "update", "updated", "updates", "updating", "usage", "used",
    "useful", "user", "users", "uses", "using", "util", "utils", "valid", "validate",
    "validation", "value", "values", "variable", "variables", "various", "verify",
    "verification", "version", "versions", "view", "views", "wait", "warn", "warning",
    "warnings", "when", "where", "which", "while", "width", "will", "with", "without",
    "work", "workflow", "workaround", "working", "works", "write", "wrong", "zero",
    "debug", "debugging", "hash", "hashes", "register", "registered", "unified",
    "array", "cache", "color", "cookie", "date", "dtype", "error", "errors",
    "float", "font", "hatch", "integer", "linewidth", "norm", "normal",
    "sparse", "url", "urls",
}
_GENERIC_PATH_PARTS = {
    "src", "lib", "core", "base", "bases", "common", "util", "utils", "helpers",
    "test", "tests", "testing", "unit", "units", "integration", "targets",
    "__init__", "init", "models", "views", "fields", "methods", "array", "frame",
    "plugins", "contrib", "packages", "vendor", "_vendor", "ext", "extern",
    "exceptions", "errors", "warnings", "types", "typing", "compat", "constants",
    "decorators", "signals", "conf", "config", "settings", "logging",
}

_PLURAL_EXC_RE = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Warning))s\b")
_NON_PY_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])([A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_.-]+){1,8})\b"
)
_SLICE_OR_ITEM_SET_RE = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\s*\[[^\n\]]{1,48}\]\s*=(?!=)")
_WORD_TOK_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})\b")
_ACRONYM_RE = re.compile(r"\b([A-Z][A-Z0-9]{2,7})\b")
_RC_DOTTED_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*){1,3}$")
_PRINTF_SPEC_RE = re.compile(r"%(?:\([^)]+\))?[-+#0 ]*(?:\d+|\*)?(?:\.(?:\d+|\*))?[hlL]?[diouxXeEfFgGcrsab%]")
_FORMAT_BRACE_RE = re.compile(r"\{[^}]*\}")

_NEW_PARAM_OR_ATTR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:add(?:ed|s|ing)?|introduce[sd]?|implement[sd]?)\s+(?:a\s+|an\s+|new\s+)?`?([A-Za-z_][A-Za-z0-9_]*)`?\s+"
        r"(?:option|parameter|param|kwarg|keyword\s+argument|argument|attribute|property|method|hook)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:add(?:ed|s|ing)?)\s+`?([A-Za-z_][A-Za-z0-9_]*)`?\s+to\s+`?([A-Z][A-Za-z0-9_]*)`?\b"
    ),
)
_NEW_OPTION_VALUE_RE = re.compile(
    r"\b(?:add(?:ed|s|ing)?|support(?:s|ed|ing)?)\s+`?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*['\"]([A-Za-z0-9_.-]+)['\"]`?",
    re.IGNORECASE,
)
_RAISE_WARN_CALL_LEAVES = {
    "warn", "warning", "warn_explicit", "warn_deprecated", "deprecated", "deprecate",
    "error", "fail", "fail_json", "write", "writeln",
}
_PYTHON_BUILTINS = {
    "abs", "all", "any", "bool", "bytes", "callable", "chr", "classmethod", "dict",
    "dir", "divmod", "enumerate", "Exception", "filter", "float", "format", "frozenset",
    "getattr", "hasattr", "hash", "hex", "id", "int", "isinstance", "issubclass", "iter",
    "len", "list", "map", "max", "min", "next", "object", "oct", "open", "ord", "pow",
    "print", "property", "range", "repr", "reversed", "round", "set", "setattr", "slice",
    "sorted", "staticmethod", "str", "sum", "super", "tuple", "type", "vars", "zip",
}

# Per-tree lightweight structural index cache: tree_sha256 -> precomputed prod maps
_TREE_PROD_META_CACHE: dict[str, dict[str, Any]] = {}
# Per-file AST literal & call summary cache: (role, rel_path, file_sha256) -> dict
_FULL_AST_FILE_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


@dataclass
class BaseProdImplicitSpec:
    version: str
    tree_sha256: str
    has_inlined_issue: bool
    sanitized_symbols: list[str] = field(default_factory=list)
    repo_grounded_anchors: list[dict[str, Any]] = field(default_factory=list)
    grounded_prod_files: list[str] = field(default_factory=list)
    grounded_prod_defs: list[dict[str, Any]] = field(default_factory=list)
    module_bridge_tokens: list[str] = field(default_factory=list)
    implicit_exceptions_warnings: list[str] = field(default_factory=list)
    syntax_implied_dunders: list[str] = field(default_factory=list)
    c1_signature_defaults: list[dict[str, Any]] = field(default_factory=list)
    c2_warning_exception_literals: list[dict[str, Any]] = field(default_factory=list)
    c3_collaborator_side_effects: list[dict[str, Any]] = field(default_factory=list)
    c4_public_entrypoint_bridge: list[dict[str, Any]] = field(default_factory=list)
    net_new_api_veto: bool = False
    net_new_api_reason: str = ""
    # Normalized ratios safe for downstream consumption (zero PR-length scaling)
    grounded_symbol_precision_proxy: float = 0.0
    private_target_ratio: float = 0.0
    has_c2_literal_contract: bool = False
    has_c4_public_bridge: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_noise_symbol_token(sym: str) -> bool:
    s = sym.strip().strip(".")
    if not s or len(s) < 2:
        return True
    low = s.lower()
    if low in _NOISE_TOKEN_SET or low in STOPWORDS:
        return True
    if _NOISE_DOMAIN_OR_DOC_RE.search(low) and not low.endswith(".py"):
        return True
    if any(dom in low for dom in (".org", ".com", ".io", ".net", ".edu", ".gov", "github.", "gitlab.")):
        return True
    return False


def sanitize_task_markdown_for_grounding(task_markdown: str) -> tuple[str, str, bool]:
    """Return `(sanitized_title, sanitized_full_text, has_inlined_issue)` stripping URLs and PR checklist noise."""
    has_inlined_issue = False
    m_ref = re.search(r"^## Referenced[^\n]*\n(.*)\Z", task_markdown, flags=re.M | re.S)
    if m_ref and m_ref.group(1).strip():
        has_inlined_issue = True

    m_title = re.search(r"^## Title\s*\n(.*?)(?=^## |\Z)", task_markdown, flags=re.M | re.S)
    raw_title = m_title.group(1).strip() if m_title else ""

    cleaned_lines: list[str] = []
    in_comment = False
    for raw in task_markdown.splitlines():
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
        low = s.lower()
        # Drop markdown template headings (`##### ISSUE TYPE`, `## Body`, etc.)
        if s.startswith("#"):
            continue
        # Drop unchecked boilerplate checklist items & `#xxxx` / `#0000` placeholder lines
        if re.match(r"^[-*]\s*\[(?: |n/a)\]", low):
            continue
        if "#xxxx" in low or "#0000" in low or "replace xxxx with" in low:
            continue
        if "thanks for contributing a pull request" in low or "contribution guidelines" in low:
            continue
        s = _MD_LINK_URL_RE.sub("]", s)
        s = _BARE_URL_RE.sub("", s)
        if s.strip():
            cleaned_lines.append(s.strip())

    clean_title = _BARE_URL_RE.sub("", _MD_LINK_URL_RE.sub("]", raw_title)).strip()
    return clean_title, "\n".join(cleaned_lines), has_inlined_issue


def _camel_initials(name: str) -> str:
    caps = [ch for ch in name if ch.isupper()]
    return "".join(caps)


def _get_tree_prod_meta(index: RepoSourceIndex) -> dict[str, Any]:
    cached = _TREE_PROD_META_CACHE.get(index.tree_sha256)
    if cached is not None:
        return cached

    prod_files: list[str] = []
    prod_files_by_stem: dict[str, list[str]] = defaultdict(list)
    dir_seg_df: Counter[str] = Counter()

    for rel in sorted(index.file_hashes.keys()):
        if Path(rel).name == "conftest.py" or PORTABLE_TEST_RE.search(rel) or _NON_LIBRARY_PROD_DIR_RE.search(rel):
            continue
        prod_files.append(rel)
        p_obj = Path(rel)
        stem = p_obj.stem.lower().lstrip("_")
        if len(stem) >= 3 and stem not in _GENERIC_PATH_PARTS:
            prod_files_by_stem[stem].append(rel)
        seen_segs: set[str] = set()
        for part in p_obj.parts[:-1]:
            pl = part.lower().lstrip("_")
            if len(pl) >= 3 and pl not in _GENERIC_PATH_PARTS:
                seen_segs.add(pl)
        for sg in seen_segs:
            dir_seg_df[sg] += 1

    acronym_map: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for leaf_low, pdefs in index.prod_by_leaf_lower.items():
        if not pdefs:
            continue
        sample_leaf = str(pdefs[0].get("leaf") or "")
        inits = _camel_initials(sample_leaf)
        if 3 <= len(inits) <= 7:
            acronym_map[inits].extend(pdefs)

    # Also build test subclass -> base test class map for MRO inheritance bridge
    base_class_files: dict[str, set[str]] = defaultdict(set)
    subclass_files_by_base: dict[str, set[str]] = defaultdict(set)
    for t_rel, tf_meta in index.test_files.items():
        for cls_q, c_info in (tf_meta.get("classes") or {}).items():
            cls_leaf = cls_q.rsplit(".", 1)[-1]
            base_class_files[cls_leaf].add(t_rel)
            for b_expr in c_info.get("bases") or []:
                b_leaf = b_expr.rsplit(".", 1)[-1]
                if b_leaf:
                    subclass_files_by_base[b_leaf].add(t_rel)

    meta = {
        "prod_files": prod_files,
        "n_prod_files": max(1, len(prod_files)),
        "prod_files_by_stem": {k: sorted(set(v)) for k, v in prod_files_by_stem.items()},
        "dir_seg_df": dir_seg_df,
        "acronym_map": dict(acronym_map),
        "base_class_files": {k: sorted(v) for k, v in base_class_files.items()},
        "subclass_files_by_base": {k: sorted(v) for k, v in subclass_files_by_base.items()},
    }
    if len(_TREE_PROD_META_CACHE) < 64:
        _TREE_PROD_META_CACHE[index.tree_sha256] = meta
    return meta


def _extract_string_segments_from_expr(node: ast.AST) -> list[str]:
    """Extract raw string constants and constant segments of f-strings, `%`, and `.format()`."""
    segments: list[str] = []
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        segments.append(node.value)
    elif isinstance(node, ast.JoinedStr):
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                segments.append(v.value)
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            segments.extend(_PRINTF_SPEC_RE.split(node.left.value))
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        if isinstance(node.func.value, ast.Constant) and isinstance(node.func.value, str):
            segments.extend(_FORMAT_BRACE_RE.split(node.func.value))
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        segments.extend(_extract_string_segments_from_expr(node.left))
        segments.extend(_extract_string_segments_from_expr(node.right))
    return segments


def _normalize_distinctive_segment(raw_seg: str) -> str | None:
    cleaned = " ".join(_FORMAT_BRACE_RE.sub(" ", _PRINTF_SPEC_RE.sub(" ", raw_seg)).split()).strip(" :.,;\"'()[]{}")
    if len(cleaned) < 12:
        return None
    words = re.findall(r"[A-Za-z]{3,}", cleaned)
    if len(words) < 3:
        return None
    return cleaned[:160]


def _parse_prod_file_deep_contracts(index: RepoSourceIndex, rel_path: str) -> dict[str, Any] | None:
    fsha = index.file_hashes.get(rel_path)
    if not fsha:
        return None
    ckey = ("prod_deep_v3", rel_path, fsha)
    cached = _FULL_AST_FILE_CACHE.get(ckey)
    if cached is not None:
        return cached

    fpath = index.repo_root / rel_path
    if not fpath.is_file():
        return None
    try:
        raw = fpath.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(raw).hexdigest() != fsha:
        return None
    src = raw.decode("utf-8", errors="replace")
    n_lines = len(src.splitlines())
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
    except SyntaxError:
        return None

    funcs_by_qual: dict[str, dict[str, Any]] = {}
    class_bases_by_name: dict[str, list[str]] = {}
    self_attrs_all: set[str] = set()
    all_str_constants: set[str] = set()
    setting_keys: set[str] = set()
    deprecations: list[dict[str, Any]] = []
    file_c2_items: list[dict[str, Any]] = []
    callers_of_leaf: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for sub in ast.walk(tree):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
            sv = sub.value
            if 1 <= len(sv) <= 80:
                all_str_constants.add(sv)
            if re.fullmatch(r"[A-Z][A-Z0-9_]{5,}", sv) or _RC_DOTTED_KEY_RE.match(sv):
                setting_keys.add(sv)

    def inspect_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, qual: str, cls_name: str | None) -> None:
        l_start = max(1, min(fn.lineno, n_lines))
        l_end = max(l_start, min(fn.end_lineno or fn.lineno, n_lines))
        callees: set[str] = set()
        self_attrs: set[str] = set()
        c2_local: list[dict[str, Any]] = []

        for dec in fn.decorator_list:
            d_leaf = dotted_expr(dec.func if isinstance(dec, ast.Call) else dec).rsplit(".", 1)[-1].lower()
            if "deprecat" in d_leaf and isinstance(dec, ast.Call):
                d_strs: list[str] = []
                for a in [*dec.args, *(kw.value for kw in dec.keywords)]:
                    if isinstance(a, ast.Constant) and isinstance(a.value, str):
                        d_strs.append(a.value)
                deprecations.append({
                    "qual_name": qual,
                    "leaf": fn.name,
                    "class_name": cls_name,
                    "lineno": max(1, min(dec.lineno, n_lines)),
                    "end_lineno": l_end,
                    "args": d_strs[:4],
                })

        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id in {"self", "cls"}:
                        if len(tgt.attr) >= 3:
                            self_attrs.add(tgt.attr)
                            self_attrs_all.add(tgt.attr)
            elif isinstance(node, ast.AnnAssign):
                tgt = node.target
                if isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id in {"self", "cls"}:
                    if len(tgt.attr) >= 3:
                        self_attrs.add(tgt.attr)
                        self_attrs_all.add(tgt.attr)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in {"self", "cls"}:
                if len(node.attr) >= 4 and not node.attr.startswith("__"):
                    self_attrs.add(node.attr)
                    self_attrs_all.add(node.attr)
            elif isinstance(node, ast.Raise) and node.exc is not None:
                exc_call = node.exc
                exc_name = dotted_expr(exc_call.func if isinstance(exc_call, ast.Call) else exc_call).rsplit(".", 1)[-1]
                segs: list[str] = []
                if isinstance(exc_call, ast.Call):
                    for arg in exc_call.args:
                        for sg in _extract_string_segments_from_expr(arg):
                            ns = _normalize_distinctive_segment(sg)
                            if ns:
                                segs.append(ns)
                ln = max(1, min(getattr(node, "lineno", l_start), n_lines))
                rec = {
                    "kind": "raise",
                    "exc_or_fn": exc_name,
                    "segments": segs[:3],
                    "qual_name": qual,
                    "lineno": ln,
                    "end_lineno": max(ln, min(getattr(node, "end_lineno", ln) or ln, n_lines)),
                }
                if exc_name or segs:
                    c2_local.append(rec)
                    file_c2_items.append(rec)
            elif isinstance(node, ast.ExceptHandler) and node.type is not None:
                excs: list[str] = []
                if isinstance(node.type, ast.Tuple):
                    excs = [dotted_expr(e).rsplit(".", 1)[-1] for e in node.type.elts if dotted_expr(e)]
                else:
                    e1 = dotted_expr(node.type).rsplit(".", 1)[-1]
                    if e1:
                        excs = [e1]
                body_segs: list[str] = []
                for bsub in ast.walk(node):
                    if isinstance(bsub, ast.Call):
                        for arg in bsub.args:
                            for sg in _extract_string_segments_from_expr(arg):
                                ns = _normalize_distinctive_segment(sg)
                                if ns:
                                    body_segs.append(ns)
                ln = max(1, min(getattr(node, "lineno", l_start), n_lines))
                for exn in excs[:3]:
                    rec = {
                        "kind": "except",
                        "exc_or_fn": exn,
                        "segments": body_segs[:3],
                        "qual_name": qual,
                        "lineno": ln,
                        "end_lineno": max(ln, min(getattr(node, "end_lineno", ln) or ln, n_lines)),
                    }
                    c2_local.append(rec)
                    file_c2_items.append(rec)
            elif isinstance(node, ast.Call):
                cd = dotted_expr(node.func)
                lf = cd.rsplit(".", 1)[-1]
                if lf and lf not in _PYTHON_BUILTINS:
                    callees.add(lf)
                if lf.lower() in _RAISE_WARN_CALL_LEAVES:
                    segs = []
                    exc_cls = lf
                    for arg in [*node.args, *(kw.value for kw in node.keywords)]:
                        ad = dotted_expr(arg).rsplit(".", 1)[-1]
                        if ad.endswith(("Warning", "Error", "Exception")):
                            exc_cls = ad
                        for sg in _extract_string_segments_from_expr(arg):
                            ns = _normalize_distinctive_segment(sg)
                            if ns:
                                segs.append(ns)
                    if segs or exc_cls.endswith(("Warning", "Error", "Exception")):
                        ln = max(1, min(getattr(node, "lineno", l_start), n_lines))
                        rec = {
                            "kind": "warn_or_log",
                            "exc_or_fn": exc_cls,
                            "segments": segs[:3],
                            "qual_name": qual,
                            "lineno": ln,
                            "end_lineno": max(ln, min(getattr(node, "end_lineno", ln) or ln, n_lines)),
                        }
                        c2_local.append(rec)
                        file_c2_items.append(rec)

        fn_rec = {
            "rel_path": rel_path,
            "file_sha256": fsha,
            "qual_name": qual,
            "leaf": fn.name,
            "class_name": cls_name,
            "lineno": l_start,
            "end_lineno": l_end,
            "callees": sorted(callees)[:40],
            "self_attrs": sorted(self_attrs)[:24],
            "c2_items": c2_local[:10],
        }
        funcs_by_qual[qual] = fn_rec
        for cal in callees:
            callers_of_leaf[cal.lower()].append({
                "caller_leaf": fn.name,
                "caller_qual": qual,
                "class_name": cls_name,
                "rel_path": rel_path,
                "lineno": l_start,
                "end_lineno": l_end,
            })

    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            inspect_fn(top, top.name, None)
        elif isinstance(top, ast.ClassDef):
            class_bases_by_name[top.name] = [
                dotted_expr(b).rsplit(".", 1)[-1] for b in top.bases if dotted_expr(b)
            ]
            for item in top.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    inspect_fn(item, f"{top.name}.{item.name}", top.name)

    res = {
        "rel_path": rel_path,
        "file_sha256": fsha,
        "n_lines": n_lines,
        "funcs_by_qual": funcs_by_qual,
        "class_bases_by_name": class_bases_by_name,
        "self_attrs_all": sorted(self_attrs_all),
        "all_str_constants": all_str_constants,
        "setting_keys": sorted(setting_keys),
        "deprecations": deprecations,
        "file_c2_items": file_c2_items[:80],
        "callers_of_leaf": dict(callers_of_leaf),
    }
    if len(_FULL_AST_FILE_CACHE) < 16_000:
        _FULL_AST_FILE_CACHE[ckey] = res
    return res


def parse_test_file_full_literals_and_mocks(index: RepoSourceIndex, rel_path: str) -> dict[str, dict[str, Any]]:
    """Parse candidate test file once to recover full (>80-char) string literals & mock targets per `test_id`."""
    fsha = index.file_hashes.get(rel_path)
    if not fsha:
        return {}
    ckey = ("test_full_lit_v1", rel_path, fsha)
    cached = _FULL_AST_FILE_CACHE.get(ckey)
    if cached is not None:
        return cached

    fpath = index.repo_root / rel_path
    if not fpath.is_file():
        return {}
    try:
        raw = fpath.read_bytes()
    except OSError:
        return {}
    if hashlib.sha256(raw).hexdigest() != fsha:
        return {}
    src = raw.decode("utf-8", errors="replace")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
    except SyntaxError:
        return {}

    per_tid: dict[str, dict[str, Any]] = {}

    def walk_scope(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk_scope(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("test"):
                    q_fn = ".".join((*scope, node.name))
                    tid = f"{rel_path}::{q_fn}"
                    full_strs: list[str] = []
                    mock_targets: set[str] = set()
                    attr_accesses: set[str] = set()
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                            sv = sub.value.strip()
                            if len(sv) >= 4:
                                full_strs.append(sv[:240])
                                if "." in sv and re.match(r"^[A-Za-z_][A-Za-z0-9_.]*$", sv):
                                    mock_targets.add(sv.rsplit(".", 1)[-1].lower())
                        elif isinstance(sub, ast.Attribute):
                            if len(sub.attr) >= 4:
                                attr_accesses.add(sub.attr.lower())
                        elif isinstance(sub, ast.Call):
                            cd = dotted_expr(sub.func).lower()
                            lf = cd.rsplit(".", 1)[-1]
                            if lf in {"patch", "setattr", "object", "spy"}:
                                for arg in sub.args:
                                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                                        al = arg.value.rsplit(".", 1)[-1].strip().lower()
                                        if len(al) >= 3:
                                            mock_targets.add(al)
                    per_tid[tid] = {
                        "full_str_blob_lower": "\n".join(full_strs).lower(),
                        "mock_target_leaves": mock_targets,
                        "attr_accesses": attr_accesses,
                    }

    walk_scope(tree.body)
    if len(_FULL_AST_FILE_CACHE) < 16_000:
        _FULL_AST_FILE_CACHE[ckey] = per_tid
    return per_tid


def _verify_prod_span(index: RepoSourceIndex, rel_path: str, start_line: int, end_line: int) -> dict[str, Any] | None:
    if Path(rel_path).name == "conftest.py" or PORTABLE_TEST_RE.search(rel_path):
        return None
    fsha = index.file_hashes.get(rel_path)
    if not fsha:
        return None
    deep = _parse_prod_file_deep_contracts(index, rel_path)
    if deep is None:
        return None
    n_lines = int(deep["n_lines"])
    if n_lines <= 0 or start_line < 1 or end_line < start_line or end_line > n_lines:
        return None
    return {
        "path": rel_path,
        "start_line": int(start_line),
        "end_line": int(end_line),
        "file_sha256": fsha,
    }


def extract_base_prod_implicit_spec(
    task_markdown: str,
    index: RepoSourceIndex,
    clues: TaskClues | None = None,
) -> BaseProdImplicitSpec:
    """Deterministically infer implicit base-production contracts (`C1`–`C4`) from `task.md` + `index`."""
    if clues is None:
        clues = extract_task_clues(task_markdown)

    clean_title, clean_text, has_inlined_issue = sanitize_task_markdown_for_grounding(task_markdown)
    prod_meta = _get_tree_prod_meta(index)
    n_prod_files = prod_meta["n_prod_files"]
    prod_files_by_stem = prod_meta["prod_files_by_stem"]
    dir_seg_df = prod_meta["dir_seg_df"]
    acronym_map = prod_meta["acronym_map"]

    spec = BaseProdImplicitSpec(
        version=IMPLICIT_SPEC_VERSION,
        tree_sha256=index.tree_sha256,
        has_inlined_issue=has_inlined_issue,
    )

    # 1. Sanitize explicit symbols (remove URL/domain/template boilerplate pollution)
    clean_explicit_syms: list[str] = []
    for item in clues.explicit_symbols:
        sym = str(item.get("symbol") or "").strip(".")
        if not is_noise_symbol_token(sym):
            clean_explicit_syms.append(sym)
    spec.sanitized_symbols = list(dict.fromkeys(clean_explicit_syms))

    # 2. Extract pluralized exceptions/warnings & syntax-implied dunders
    exc_set = {str(x.get("name") or "") for x in clues.exceptions_and_warnings if x.get("name")}
    for m_pl in _PLURAL_EXC_RE.finditer(clean_text):
        exc_set.add(m_pl.group(1))
    spec.implicit_exceptions_warnings = sorted(x for x in exc_set if x)

    if _SLICE_OR_ITEM_SET_RE.search(clean_text):
        spec.syntax_implied_dunders.append("__setitem__")

    # 3. Extract module/directory disambiguator tokens from non-.py paths, explicit paths & prose
    disambig_dir_tokens: set[str] = set()
    for p_item in clues.explicit_paths:
        for part in Path(str(p_item["path"])).parts:
            st = Path(part).stem.lower().lstrip("_")
            if len(st) >= 3 and st not in _GENERIC_PATH_PARTS:
                disambig_dir_tokens.add(st)
    for m_np in _NON_PY_PATH_RE.finditer(clean_text):
        raw_p = m_np.group(1)
        if any(dom in raw_p.lower() for dom in (".org", ".com", ".io", "http")):
            continue
        for part in Path(raw_p).parts:
            st = Path(part).stem.lower().lstrip("_")
            if len(st) >= 3 and st not in _GENERIC_PATH_PARTS and not st.isdigit():
                if st in dir_seg_df or st in prod_files_by_stem:
                    disambig_dir_tokens.add(st)

    all_prose_words = [m.group(1) for m in _WORD_TOK_RE.finditer(f"{clean_title}\n{clean_text}")]
    for w in all_prose_words:
        wl = w.lower().lstrip("_")
        if len(wl) >= 3 and wl not in _GENERIC_PATH_PARTS:
            # Distinctive directory segment (< 8% of prod files) or rare module file stem (<= 4 files)
            if (0 < dir_seg_df.get(wl, 0) <= max(6, int(0.08 * n_prod_files))) or (
                1 <= len(prod_files_by_stem.get(wl) or []) <= 4
            ):
                disambig_dir_tokens.add(wl)

    # 4. Safeguard 2: Strictly bounded `repo_grounded_anchors`
    grounded_anchors: list[dict[str, Any]] = []
    seen_anchor_keys: set[str] = set()
    grounded_defs_map: dict[tuple[str, str, int], dict[str, Any]] = {}
    grounded_files_ordered: list[str] = []
    callee_verified_files: set[str] = set()

    def _register_prod_defs(pdefs: list[dict[str, Any]], anchor_token: str, kind: str) -> None:
        clean_pdefs = [
            d for d in pdefs
            if Path(str(d["rel_path"])).name != "conftest.py"
            and not PORTABLE_TEST_RE.search(str(d["rel_path"]))
            and not _NON_LIBRARY_PROD_DIR_RE.search(str(d["rel_path"]))
        ]
        if not clean_pdefs:
            return
        akey = f"{kind}:{anchor_token.lower()}"
        if akey not in seen_anchor_keys:
            seen_anchor_keys.add(akey)
            grounded_anchors.append({
                "token": anchor_token,
                "kind": kind,
                "prod_def_count": len(clean_pdefs),
                "sample_paths": sorted({str(d["rel_path"]) for d in clean_pdefs})[:4],
            })
        for d in clean_pdefs[:8]:
            rp = str(d["rel_path"])
            dkey = (rp, str(d["qual_name"]), int(d["lineno"]))
            grounded_defs_map.setdefault(dkey, d)
            if rp not in grounded_files_ordered:
                grounded_files_ordered.append(rp)

    def _try_ground_leaf(token: str, kind: str, max_unfiltered: int = 8) -> bool:
        leaf_low = token.rsplit(".", 1)[-1].lower()
        if len(leaf_low) < 3 or is_noise_symbol_token(leaf_low):
            return False
        raw_pdefs = index.prod_by_leaf_lower.get(leaf_low) or []
        pdefs = [d for d in raw_pdefs if not _NON_LIBRARY_PROD_DIR_RE.search(str(d["rel_path"]))]
        if 1 <= len(pdefs) <= max_unfiltered:
            _register_prod_defs(pdefs, token, kind)
            return True
        if len(pdefs) > max_unfiltered and disambig_dir_tokens:
            filt = [
                d for d in pdefs
                if any(
                    seg in {p.lower().lstrip("_") for p in Path(str(d["rel_path"])).parts}
                    or seg == Path(str(d["rel_path"])).stem.lower().lstrip("_")
                    for seg in disambig_dir_tokens
                )
            ]
            if 1 <= len(filt) <= 8:
                _register_prod_defs(filt, token, f"{kind}_module_disambiguated")
                return True
        return False

    # 4a. Ground sanitized explicit symbols & inferred stems first
    for sym in spec.sanitized_symbols:
        _try_ground_leaf(sym, "explicit_symbol", max_unfiltered=12)
    for inf in clues.inferred_symbol_stems:
        st = str(inf.get("stem") or "").lower()
        if len(st) >= 4 and not is_noise_symbol_token(st):
            for pleaf, pdefs in index.prod_by_leaf_lower.items():
                clean_pd = [d for d in pdefs if not _NON_LIBRARY_PROD_DIR_RE.search(str(d["rel_path"]))]
                if pleaf.startswith(st) and len(pleaf) <= len(st) + 4 and 1 <= len(clean_pd) <= 8:
                    _register_prod_defs(clean_pd, clean_pd[0]["leaf"], "inferred_stem")

    # 4a-compound: Adjacent 2-word `snake_case` / `_snake_case` compound symbol grounding (e.g. "cookie date" -> `cookie_date`)
    for i_w in range(len(all_prose_words) - 1):
        w1, w2 = all_prose_words[i_w].lower(), all_prose_words[i_w + 1].lower()
        if len(w1) < 3 or len(w2) < 3 or w1 in STOPWORDS or w2 in STOPWORDS:
            continue
        if is_noise_symbol_token(w1) or is_noise_symbol_token(w2):
            continue
        for cand_comp in (f"{w1}_{w2}", f"_{w1}_{w2}", f"{w1}{w2}"):
            raw_cp = index.prod_by_leaf_lower.get(cand_comp) or []
            clean_cp = [d for d in raw_cp if not _NON_LIBRARY_PROD_DIR_RE.search(str(d["rel_path"]))]
            if 1 <= len(clean_cp) <= 5:
                _register_prod_defs(clean_cp, clean_cp[0]["leaf"], "compound_prose_symbol")
                break

    # 4b. Explicit `.py` production paths
    for p_item in clues.explicit_paths:
        p_norm = str(p_item["path"]).lstrip("./")
        for rel in prod_meta["prod_files"]:
            if rel.endswith(p_norm) and rel not in grounded_files_ordered:
                grounded_files_ordered.append(rel)
                grounded_anchors.append({
                    "token": p_norm,
                    "kind": "explicit_prod_path",
                    "prod_def_count": 1,
                    "sample_paths": [rel],
                })

    # 4c. Single-word / TitleCase / ALL_CAPS identifiers in Title & Body with strict IDF bounds
    title_words = set(_WORD_TOK_RE.findall(clean_title))
    checked_words: set[str] = set()
    for w in all_prose_words:
        if w in checked_words or is_noise_symbol_token(w):
            continue
        checked_words.add(w)
        wl = w.lower()
        is_all_caps = w.isupper() and len(w) >= 3 and any(c.isalpha() for c in w)
        is_title_cls = w[0].isupper() and any(c.islower() for c in w[1:]) and len(w) >= 4
        if not is_all_caps and (len(wl) < 4 or wl in _GENERIC_PROSE_WORDS):
            # Allow TitleCase class names like `Request` ONLY if module-disambiguated!
            if is_title_cls and disambig_dir_tokens:
                pdefs_tc = index.prod_by_leaf_lower.get(wl) or []
                filt_tc = [
                    d for d in pdefs_tc
                    if any(
                        seg in {p.lower().lstrip("_") for p in Path(str(d["rel_path"])).parts}
                        or seg == Path(str(d["rel_path"])).stem.lower().lstrip("_")
                        for seg in disambig_dir_tokens
                    )
                ]
                if 1 <= len(filt_tc) <= 4:
                    _register_prod_defs(filt_tc, w, "titlecase_module_disambiguated")
            continue

        in_title = w in title_words
        if not (in_title or is_all_caps or is_title_cls) and len(wl) < 6:
            continue
        max_defs = 6 if (in_title or is_all_caps) else (4 if is_title_cls else 2)
        if _try_ground_leaf(w, "all_caps_symbol" if is_all_caps else "prose_grounded_symbol", max_unfiltered=max_defs):
            continue

        # Rare production file stem or directory match (`1 <= matching <= 5` in Title, `<= 2` in Body)
        m_files = prod_files_by_stem.get(wl.lstrip("_")) or []
        if not m_files and in_title and 1 <= dir_seg_df.get(wl.lstrip("_"), 0) <= 5:
            m_files = [
                rf for rf in prod_meta["prod_files"]
                if wl.lstrip("_") in {pt.lower().lstrip("_") for pt in Path(rf).parts[:-1]}
            ]
        max_mfiles = 5 if (in_title or is_all_caps or wl in KNOWN_BACKENDS_AND_ENGINES) else 2
        if 1 <= len(m_files) <= max_mfiles and (in_title or is_all_caps or wl in KNOWN_BACKENDS_AND_ENGINES or len(wl) >= 6):
            akey = f"module_stem:{wl}"
            if akey not in seen_anchor_keys:
                seen_anchor_keys.add(akey)
                grounded_anchors.append({
                    "token": w,
                    "kind": "rare_prod_module_stem",
                    "prod_def_count": len(m_files),
                    "sample_paths": m_files[:3],
                })
                for rf in m_files:
                    if rf not in grounded_files_ordered:
                        grounded_files_ordered.append(rf)

    # 4d. Exact multi-capital CamelCase initials matching (e.g., `GBR` -> `GradientBoostingRegressor`)
    for m_ac in _ACRONYM_RE.finditer(f"{clean_title}\n{clean_text}"):
        acr = m_ac.group(1)
        if is_noise_symbol_token(acr) or acr in {"MRG", "ENH", "BUG", "TST", "DOC", "MNT", "PERF", "API", "WIP", "URL", "HTTP", "HTTPS", "PEP"}:
            continue
        matched_ac = list(acronym_map.get(acr) or [])
        uniq_files = sorted({str(d["rel_path"]) for d in matched_ac})
        if 1 <= len(uniq_files) <= 3 and len(matched_ac) <= 8:
            _register_prod_defs(matched_ac, acr, "camelcase_acronym")

    # 4e. Co-occurring directory + module-stem pair (incl. Title path words like `static` + `views` -> `django/views/static.py`)
    title_path_toks = {
        w.lower().lstrip("_")
        for w in title_words
        if len(w) >= 4 and w.lower() not in STOPWORDS and not is_noise_symbol_token(w)
    }
    extended_dir_toks = disambig_dir_tokens | (title_path_toks - {"test", "tests", "testing", "unit", "units"})
    if len(extended_dir_toks) >= 2:
        for rel in prod_meta["prod_files"]:
            p_parts = {p.lower().lstrip("_") for p in Path(rel).parts[:-1]}
            p_stem = Path(rel).stem.lower().lstrip("_")
            if p_stem in extended_dir_toks and (p_parts & (extended_dir_toks - {p_stem})):
                if rel not in grounded_files_ordered and len(grounded_files_ordered) < 6:
                    grounded_files_ordered.append(rel)
                    grounded_anchors.append({
                        "token": f"{sorted(p_parts & extended_dir_toks)[0]}/{p_stem}",
                        "kind": "cooccurring_dir_stem",
                        "prod_def_count": 1,
                        "sample_paths": [rel],
                    })

    # 4e-callee: Callee-disambiguated grounding (e.g. `unquote()` inside `django/views/static.py::serve`,
    # `truncnorm` inside `sklearn/impute.py::IterativeImputer`, `enforce_content_length` inside `requests/models.py`)
    explicit_call_targets = {
        s.rsplit(".", 1)[-1].lower()
        for s in spec.sanitized_symbols
        if len(s.rsplit(".", 1)[-1]) >= 4 and s.rsplit(".", 1)[-1].lower() not in STOPWORDS
    }
    if explicit_call_targets:
        domain_cand_files: list[str] = list(grounded_files_ordered[:6])
        for rel in prod_meta["prod_files"]:
            if rel in domain_cand_files:
                continue
            p_all = {p.lower().lstrip("_") for p in Path(rel).parts} | {Path(rel).stem.lower().lstrip("_")}
            if (p_all & title_path_toks) or len(p_all & disambig_dir_tokens) >= 2:
                domain_cand_files.append(rel)
                if len(domain_cand_files) >= 18:
                    break
        for rel in domain_cand_files[:18]:
            dp_c = _parse_prod_file_deep_contracts(index, rel)
            if dp_c is None:
                continue
            for qn, frec in dp_c["funcs_by_qual"].items():
                cal_low = {c.lower() for c in frec["callees"]}
                if cal_low & explicit_call_targets:
                    callee_verified_files.add(rel)
                    if rel not in grounded_files_ordered:
                        grounded_files_ordered.insert(0, rel)
                    owner_key = (frec["class_name"] or frec["leaf"]).lower()
                    for pdef in index.prod_by_leaf_lower.get(owner_key) or index.prod_by_leaf_lower.get(frec["leaf"].lower()) or []:
                        if str(pdef["rel_path"]) == rel:
                            _register_prod_defs([pdef], pdef["leaf"], "callee_disambiguated_owner")
                            break

    # 4e-dep: Version-scoped deprecation scan (e.g. "Remove deprecated APIs from 3.10")
    ver_guards_all = [str(g["guard"]) for g in clues.backends_and_guards if g.get("kind") == "version_token"]
    if ver_guards_all and "deprecat" in f"{clean_title}\n{clean_text}".lower():
        dep_domain_toks = {
            w.lower() for w in title_words
            if len(w) >= 4 and w.lower() not in STOPWORDS and w.lower() not in {"remove", "removed", "deprecate", "deprecated", "deprecations"}
        }
        dep_cand_files = [
            rel for rel in prod_meta["prod_files"]
            if any(dt in rel.lower() for dt in dep_domain_toks)
        ][:24]
        for rel in dep_cand_files:
            dp_d = _parse_prod_file_deep_contracts(index, rel)
            if dp_d is None:
                continue
            matched_ver = any(
                any(vg in " ".join(dep["args"]) for vg in ver_guards_all)
                for dep in dp_d["deprecations"]
            ) or any(vg in s for vg in ver_guards_all for s in dp_d["all_str_constants"])
            if matched_ver:
                callee_verified_files.add(rel)
                if rel not in grounded_files_ordered:
                    grounded_files_ordered.insert(0, rel)
                grounded_anchors.append({
                    "token": f"deprecated_{ver_guards_all[0]}:{Path(rel).stem}",
                    "kind": "version_scoped_deprecation",
                    "prod_def_count": 1,
                    "sample_paths": [rel],
                })

    # 4f. Collaborator / ALL_CAPS-setting / deprecation-version fallback ONLY when 0 files grounded
    if not grounded_files_ordered:
        rare_search_terms: list[bytes] = []
        for sym in spec.sanitized_symbols:
            lf = sym.rsplit(".", 1)[-1]
            if len(lf) >= 5 and lf.lower() not in _GENERIC_PROSE_WORDS:
                rare_search_terms.append(lf.encode("utf-8"))
        for w in all_prose_words:
            if w.isupper() and len(w) >= 6 and "_" in w:
                rare_search_terms.append(w.encode("utf-8"))
            elif len(w) >= 6 and w.lower() not in _GENERIC_PROSE_WORDS:
                rare_search_terms.append(w.lower().encode("utf-8"))
        for g_item in clues.backends_and_guards:
            if g_item.get("kind") == "version_token" and "deprecat" in clean_text.lower():
                rare_search_terms.append(str(g_item["guard"]).encode("utf-8"))
        rare_search_terms = list(dict.fromkeys(rare_search_terms))[:8]

        if rare_search_terms:
            # Prefilter prod files in RAM using cached `index.prod_by_leaf_lower` + path tokens (<= 60 disk reads!)
            kw_path_toks = {w.lower() for w in all_prose_words if len(w) >= 4 and w.lower() not in _GENERIC_PROSE_WORDS}
            file_ram_score: Counter[str] = Counter()
            for rel in prod_meta["prod_files"]:
                rl = rel.lower()
                for kt in kw_path_toks:
                    if kt in rl:
                        file_ram_score[rel] += 3
            for lf_low, pdefs in index.prod_by_leaf_lower.items():
                if len(pdefs) <= 15 and any(kt in lf_low for kt in kw_path_toks):
                    for d in pdefs:
                        file_ram_score[str(d["rel_path"])] += 1
            if file_ram_score:
                cand_prod_files = [rf for rf, _ in file_ram_score.most_common(60)]
            elif len(prod_meta["prod_files"]) <= 120:
                cand_prod_files = list(prod_meta["prod_files"])
            else:
                cand_prod_files = []

            n_cand_pool = max(len(cand_prod_files), 1)
            term_df: Counter[bytes] = Counter()
            per_file_hits: list[tuple[str, list[bytes]]] = []
            for rel in cand_prod_files:
                fpath = index.repo_root / rel
                try:
                    raw_b = fpath.read_bytes()
                except OSError:
                    continue
                low_b = raw_b.lower()
                hits = [t for t in rare_search_terms if (t in raw_b if t.isupper() else t in low_b)]
                if hits:
                    per_file_hits.append((rel, hits))
                    for h_t in hits:
                        term_df[h_t] += 1
            scored_fallback: list[tuple[float, str, list[str]]] = []
            for rel, hits in per_file_hits:
                rare_h = [h for h in hits if term_df[h] <= max(8, int(0.20 * n_cand_pool))]
                has_rare_caps = any(h.isupper() and term_df[h] <= 6 for h in rare_h)
                if len(rare_h) >= 2 or has_rare_caps:
                    idf_sum = sum(math.log(1.0 + n_prod_files / max(1, term_df[h])) for h in rare_h)
                    scored_fallback.append((idf_sum, rel, [h.decode("utf-8", errors="ignore") for h in rare_h]))
            scored_fallback.sort(key=lambda x: (-x[0], x[1]))
            for _, rel, matched_toks in scored_fallback[:2]:
                grounded_files_ordered.append(rel)
                grounded_anchors.append({
                    "token": "+".join(matched_toks[:3]),
                    "kind": "collaborator_cooccurrence_fallback",
                    "prod_def_count": 1,
                    "sample_paths": [rel],
                })

    # Bind syntax-implied `__setitem__` on grounded classes if present
    if "__setitem__" in spec.syntax_implied_dunders and grounded_files_ordered:
        g_set = set(grounded_files_ordered[:6])
        for d in index.prod_by_leaf_lower.get("__setitem__") or []:
            if str(d["rel_path"]) in g_set:
                grounded_defs_map.setdefault((str(d["rel_path"]), str(d["qual_name"]), int(d["lineno"])), d)

    # Order `grounded_prod_defs` and `grounded_prod_files` strictly by Callee-Verification, Title priority & IDF specificity!
    title_low_set = {w.lower() for w in title_words} | {
        f"{all_prose_words[i].lower()}_{all_prose_words[i + 1].lower()}"
        for i in range(min(len(all_prose_words) - 1, 12))
    }
    ordered_gdefs = sorted(
        grounded_defs_map.values(),
        key=lambda d: (
            0 if str(d["rel_path"]) in callee_verified_files else 1,
            0 if str(d["leaf"]).lower() in title_low_set else 1,
            len(index.prod_by_leaf_lower.get(str(d["leaf"]).lower()) or [d]),
            str(d["rel_path"]),
            int(d["lineno"]),
        ),
    )
    anchor_cnt_by_file: dict[str, int] = {}
    for a in grounded_anchors:
        acnt = max(1, int(a.get("prod_def_count") or 1))
        for sp_f in a.get("sample_paths") or []:
            anchor_cnt_by_file[sp_f] = min(anchor_cnt_by_file.get(sp_f, 99), acnt)

    file_best_spec: dict[str, tuple[int, int, int, int]] = {}
    for idx_f, rf in enumerate(grounded_files_ordered):
        st_f = Path(rf).stem.lower().lstrip("_")
        in_cv = 0 if rf in callee_verified_files else 1
        in_t_f = 0 if (
            st_f in title_low_set
            or any(pt.lower().lstrip("_") in title_low_set for pt in Path(rf).parts)
        ) else 1
        file_best_spec[rf] = (in_cv, in_t_f, anchor_cnt_by_file.get(rf, 12), idx_f)
    for d in ordered_gdefs:
        rf = str(d["rel_path"])
        in_cv = 0 if rf in callee_verified_files else 1
        d_in_t = 0 if str(d["leaf"]).lower() in title_low_set else 1
        d_cnt = len(index.prod_by_leaf_lower.get(str(d["leaf"]).lower()) or [d])
        cur = file_best_spec.get(rf, (1, 1, 99, 999))
        file_best_spec[rf] = min(cur, (in_cv, d_in_t, d_cnt, cur[3]))

    sorted_gfiles = sorted(grounded_files_ordered, key=lambda rf: file_best_spec[rf])
    # Title-focus protection: when top grounded file is callee-verified or uniquely Title-grounded (<= 2 defs),
    # prevent unrelated body-noun files from diluting it!
    if sorted_gfiles and (file_best_spec[sorted_gfiles[0]][0] == 0 or (file_best_spec[sorted_gfiles[0]][1] == 0 and file_best_spec[sorted_gfiles[0]][2] <= 2)):
        focused_gfiles = [
            rf for rf in sorted_gfiles
            if file_best_spec[rf][0] == 0 or file_best_spec[rf][1] == 0
        ]
        if len(focused_gfiles) < 2 and len(sorted_gfiles) >= 2 and file_best_spec[sorted_gfiles[1]][2] <= 2:
            focused_gfiles.append(sorted_gfiles[1])
        sorted_gfiles = focused_gfiles[:4]

    focused_file_set = set(sorted_gfiles[:4])
    spec.repo_grounded_anchors = grounded_anchors[:12]
    spec.grounded_prod_files = sorted_gfiles[:6]
    spec.grounded_prod_defs = [
        d for d in ordered_gdefs if str(d["rel_path"]) in focused_file_set
    ][:8] or ordered_gdefs[:8]

    # 5. Build `Prod-to-Test` module bridge tokens from grounded production files
    bridge_toks: list[str] = []
    for rel in spec.grounded_prod_files:
        p_obj = Path(rel)
        st = p_obj.stem.lower().lstrip("_")
        if len(st) >= 3 and st not in _GENERIC_PATH_PARTS and st not in bridge_toks:
            bridge_toks.append(st)
        for part in p_obj.parts[:-1]:
            pl = part.lower().lstrip("_")
            if len(pl) >= 3 and pl not in _GENERIC_PATH_PARTS:
                if dir_seg_df.get(pl, 0) <= max(12, int(0.12 * n_prod_files)) and pl not in bridge_toks:
                    bridge_toks.append(pl)
    spec.module_bridge_tokens = bridge_toks[:10]

    # 6. Full AST Mining (`C1`, `C2`, `C3`, `C4`) on grounded production files
    deep_by_file: dict[str, dict[str, Any]] = {}
    for rel in spec.grounded_prod_files:
        dp = _parse_prod_file_deep_contracts(index, rel)
        if dp is not None:
            deep_by_file[rel] = dp

    # Also parse sibling package `.py` files (`<= 4` files) when needed for 1-2 hop C4 public callers
    sibling_callers_by_dir: dict[str, dict[str, list[dict[str, Any]]]] = {}

    all_grounded_self_attrs: set[str] = set()
    all_grounded_str_consts: set[str] = set()
    for dp in deep_by_file.values():
        all_grounded_self_attrs.update(s.lower() for s in dp["self_attrs_all"])
        all_grounded_str_consts.update(dp["all_str_constants"])

    # If a file was grounded by stem/co-occurrence without specific `grounded_prod_defs`, attach top matching/public defs
    target_defs_for_mining = list(spec.grounded_prod_defs)
    if not target_defs_for_mining and deep_by_file:
        kw_low = {w.lower() for w in all_prose_words if len(w) >= 4 and w.lower() not in _GENERIC_PROSE_WORDS}
        ver_guards = {str(g["guard"]) for g in clues.backends_and_guards if g.get("kind") == "version_token"}
        for rel, dp in deep_by_file.items():
            # Prefer deprecated functions matching version guard if task mentions deprecations
            for dep in dp["deprecations"]:
                if not ver_guards or any(vg in " ".join(dep["args"]) for vg in ver_guards):
                    sp = _verify_prod_span(index, rel, dep["lineno"], dep["end_lineno"])
                    if sp:
                        spec.c2_warning_exception_literals.append({
                            "kind": "deprecated_decorator",
                            "exc_or_fn": "DeprecationWarning",
                            "qual_name": dep["qual_name"],
                            "segments": [a for a in dep["args"] if len(a) >= 3][:2],
                            "span": sp,
                        })
                    for pdef in index.prod_by_leaf_lower.get(str(dep["leaf"]).lower()) or []:
                        if pdef["rel_path"] == rel and pdef not in target_defs_for_mining:
                            target_defs_for_mining.append(pdef)
            for qn, frec in dp["funcs_by_qual"].items():
                fn_toks = set(re.findall(r"[a-z0-9]{3,}", qn.lower())) | {c.lower() for c in frec["callees"]}
                if fn_toks & kw_low:
                    for pdef in index.prod_by_leaf_lower.get(frec["leaf"].lower()) or []:
                        if pdef["rel_path"] == rel and pdef["qual_name"] == qn and pdef not in target_defs_for_mining:
                            target_defs_for_mining.append(pdef)
                            break
            if len(target_defs_for_mining) >= 6:
                break
        # Fallback to primary public classes/functions in the top grounded file (1 <= test callers <= 50)
        if not target_defs_for_mining and spec.grounded_prod_files:
            top_rf = spec.grounded_prod_files[0]
            pub_cands: list[tuple[int, int, dict[str, Any]]] = []
            for lf_k, pd_list in index.prod_by_leaf_lower.items():
                if lf_k.startswith("_") or len(lf_k) < 4:
                    continue
                for pd in pd_list:
                    if str(pd["rel_path"]) == top_rf:
                        tc_n = len(index.tests_by_called_leaf_lower.get(lf_k) or [])
                        if 1 <= tc_n <= 50:
                            is_cls = 0 if pd.get("kind") == "class" else 1
                            pub_cands.append((is_cls, tc_n, pd))
            pub_cands.sort(key=lambda x: (x[0], x[1], str(x[2]["qual_name"])))
            target_defs_for_mining.extend(pd for _, _, pd in pub_cands[:4])
            spec.grounded_prod_defs = list(target_defs_for_mining[:6])

    seen_c2_keys: set[tuple[str, str, int]] = set()
    seen_c3_keys: set[tuple[str, str]] = set()
    seen_c4_keys: set[tuple[str, str]] = set()
    private_cnt = 0

    for pdef in target_defs_for_mining[:8]:
        rel = str(pdef["rel_path"])
        qn = str(pdef["qual_name"])
        lf = str(pdef["leaf"])
        if lf.startswith("_") and not lf.startswith("__"):
            private_cnt += 1
        sp = _verify_prod_span(index, rel, int(pdef["lineno"]), int(pdef["end_lineno"]))
        if sp is None:
            continue

        # C1: Signature & default contract
        spec.c1_signature_defaults.append({
            "qual_name": qn,
            "pos_params": list(pdef.get("pos_params") or [])[:12],
            "kwonly_params": list(pdef.get("kwonly_params") or [])[:12],
            "defaults": dict(list((pdef.get("defaults") or {}).items())[:8]),
            "has_vararg": bool(pdef.get("has_vararg")),
            "has_kwarg": bool(pdef.get("has_kwarg")),
            "span": sp,
        })

        dp = deep_by_file.get(rel)
        if dp is None:
            continue
        frec = dp["funcs_by_qual"].get(qn)
        task_c2_vocab = {w.lower() for w in all_prose_words if len(w) >= 4 and w.lower() not in STOPWORDS}
        raw_c2_list = list(frec["c2_items"]) if frec else list(dp["file_c2_items"])
        c2_candidates = sorted(
            raw_c2_list,
            key=lambda item: (
                -len(
                    set(re.findall(r"[a-z0-9]{4,}", (" ".join(item.get("segments") or []) + " " + str(item.get("qual_name") or "")).lower()))
                    & task_c2_vocab
                ),
                int(item.get("lineno") or 0),
            ),
        )[:8]
        for c2 in c2_candidates:
            c2_sp = _verify_prod_span(index, rel, int(c2["lineno"]), int(c2["end_lineno"]))
            if c2_sp is None:
                continue
            k2 = (rel, str(c2["exc_or_fn"]), int(c2["lineno"]))
            if k2 not in seen_c2_keys and len(spec.c2_warning_exception_literals) < 10:
                seen_c2_keys.add(k2)
                spec.c2_warning_exception_literals.append({
                    "kind": c2["kind"],
                    "exc_or_fn": c2["exc_or_fn"],
                    "qual_name": c2["qual_name"],
                    "segments": list(c2["segments"]),
                    "span": c2_sp,
                })

        # C3: Collaborators, settings, and mutated attributes
        if frec:
            for cal in frec["callees"][:12]:
                if len(cal) >= 4 and (rel, cal) not in seen_c3_keys and len(spec.c3_collaborator_side_effects) < 12:
                    seen_c3_keys.add((rel, cal))
                    spec.c3_collaborator_side_effects.append({
                        "kind": "callee",
                        "target": cal,
                        "owner": qn,
                        "span": sp,
                    })
            for sattr in frec["self_attrs"][:8]:
                if (rel, f"self.{sattr}") not in seen_c3_keys and len(spec.c3_collaborator_side_effects) < 14:
                    seen_c3_keys.add((rel, f"self.{sattr}"))
                    spec.c3_collaborator_side_effects.append({
                        "kind": "mutated_attr",
                        "target": sattr,
                        "owner": qn,
                        "span": sp,
                    })

        # C4: 1–2 hop public entrypoint bridge for private/internal production functions
        direct_test_callers = len(index.tests_by_called_leaf_lower.get(lf.lower()) or [])
        if (lf.startswith("_") and not lf.startswith("__")) or direct_test_callers <= 2:
            dir_key = str(Path(rel).parent)
            if dir_key not in sibling_callers_by_dir:
                merged_callers: dict[str, list[dict[str, Any]]] = defaultdict(list)
                sib_files = [
                    rf for rf in prod_meta["prod_files"]
                    if str(Path(rf).parent) == dir_key and rf != rel
                ][:4]
                for rf in [rel, *sib_files]:
                    sdp = deep_by_file.get(rf) or _parse_prod_file_deep_contracts(index, rf)
                    if sdp:
                        for c_lf, c_list in sdp["callers_of_leaf"].items():
                            merged_callers[c_lf].extend(c_list)
                sibling_callers_by_dir[dir_key] = dict(merged_callers)

            cmap = sibling_callers_by_dir[dir_key]
            frontier = [(lf.lower(), 1)]
            visited_leaves = {lf.lower()}
            while frontier and len(spec.c4_public_entrypoint_bridge) < 8:
                cur_lf, hop = frontier.pop(0)
                for caller in cmap.get(cur_lf) or []:
                    c_leaf = str(caller["caller_leaf"])
                    c_low = c_leaf.lower()
                    if not c_leaf.startswith("_"):
                        t_cnt = len(index.tests_by_called_leaf_lower.get(c_low) or [])
                        if 1 <= t_cnt <= 160 and (lf, c_leaf) not in seen_c4_keys:
                            c_sp = _verify_prod_span(
                                index, str(caller["rel_path"]), int(caller["lineno"]), int(caller["end_lineno"])
                            )
                            if c_sp:
                                seen_c4_keys.add((lf, c_leaf))
                                spec.c4_public_entrypoint_bridge.append({
                                    "private_target": lf,
                                    "public_entrypoint": c_leaf,
                                    "public_qual_name": caller["caller_qual"],
                                    "hops": hop,
                                    "test_caller_count": t_cnt,
                                    "span": c_sp,
                                })
                    elif hop < 2 and c_low not in visited_leaves and not c_leaf.startswith("__"):
                        visited_leaves.add(c_low)
                        frontier.append((c_low, hop + 1))

    # Include file-level C2 & C3 setting keys when grounded at file level (sorted by task-prose relevance!)
    task_c2_vocab_file = {w.lower() for w in all_prose_words if len(w) >= 4 and w.lower() not in STOPWORDS}
    for rel, dp in deep_by_file.items():
        if len(spec.c2_warning_exception_literals) < 8:
            sorted_fc2 = sorted(
                dp["file_c2_items"],
                key=lambda item: (
                    -len(
                        set(re.findall(r"[a-z0-9]{4,}", (" ".join(item.get("segments") or []) + " " + str(item.get("qual_name") or "")).lower()))
                        & task_c2_vocab_file
                    ),
                    int(item.get("lineno") or 0),
                ),
            )
            for c2 in sorted_fc2[:8]:
                c2_sp = _verify_prod_span(index, rel, int(c2["lineno"]), int(c2["end_lineno"]))
                k2 = (rel, str(c2["exc_or_fn"]), int(c2["lineno"]))
                if c2_sp and k2 not in seen_c2_keys:
                    seen_c2_keys.add(k2)
                    spec.c2_warning_exception_literals.append({
                        "kind": c2["kind"],
                        "exc_or_fn": c2["exc_or_fn"],
                        "qual_name": c2["qual_name"],
                        "segments": list(c2["segments"]),
                        "span": c2_sp,
                    })
                    if len(spec.c2_warning_exception_literals) >= 8:
                        break
        task_up_low = clean_text.lower()
        for sk in dp["setting_keys"]:
            if sk.lower() in task_up_low or any(part in task_up_low for part in sk.lower().split(".") if len(part) >= 5):
                sp0 = _verify_prod_span(index, rel, 1, min(20, int(dp["n_lines"])))
                if sp0 and (rel, sk) not in seen_c3_keys and len(spec.c3_collaborator_side_effects) < 14:
                    seen_c3_keys.add((rel, sk))
                    spec.c3_collaborator_side_effects.append({
                        "kind": "setting_key",
                        "target": sk,
                        "owner": Path(rel).stem,
                        "span": sp0,
                    })

    # 7. Safeguard 3: Hardened `net_new_api_veto` (checks MRO base classes, `not has_kwarg`, target members, and `self.<attr>`)
    if target_defs_for_mining:
        all_params_and_mro: set[str] = set()
        all_target_members_and_mro: set[str] = set()
        any_has_kwarg = False

        # Collect grounded class names and walk up to 2 MRO base-class hops
        mro_classes_low: set[str] = set()
        for pdef in target_defs_for_mining:
            all_target_members_and_mro.add(str(pdef["leaf"]).lower())
            qn_parts = str(pdef["qual_name"]).split(".")
            if len(qn_parts) >= 2 or pdef.get("kind") == "class":
                mro_classes_low.add(qn_parts[0].lower())
        for dp in deep_by_file.values():
            for fn_r in dp["funcs_by_qual"].values():
                all_target_members_and_mro.add(str(fn_r["leaf"]).lower())
            for cname, bases in (dp.get("class_bases_by_name") or {}).items():
                if cname.lower() in mro_classes_low:
                    for b in bases:
                        mro_classes_low.add(b.lower())

        # Second MRO hop via `index.prod_by_leaf_lower`
        for clow in list(mro_classes_low):
            for cdef in index.prod_by_leaf_lower.get(clow) or []:
                crel = str(cdef["rel_path"])
                cdp = deep_by_file.get(crel) or _parse_prod_file_deep_contracts(index, crel)
                if cdp:
                    all_grounded_self_attrs.update(s.lower() for s in cdp["self_attrs_all"])
                    for fn_r in cdp["funcs_by_qual"].values():
                        if (fn_r.get("class_name") or "").lower() == clow:
                            all_target_members_and_mro.add(str(fn_r["leaf"]).lower())
                    for b2 in (cdp.get("class_bases_by_name") or {}).get(str(cdef["leaf"]), []):
                        mro_classes_low.add(b2.lower())

        for pdef in target_defs_for_mining:
            if pdef.get("has_kwarg"):
                any_has_kwarg = True
            for p in (*(pdef.get("pos_params") or []), *(pdef.get("kwonly_params") or [])):
                all_params_and_mro.add(str(p).lower())
        for clow in mro_classes_low:
            for cdef in index.prod_by_leaf_lower.get(clow) or []:
                if cdef.get("has_kwarg"):
                    any_has_kwarg = True
                for p in (*(cdef.get("pos_params") or []), *(cdef.get("kwonly_params") or [])):
                    all_params_and_mro.add(str(p).lower())

        _NEW_API_NON_IDENT = STOPWORDS | {
            "new", "extra", "optional", "custom", "missing", "another", "additional", "proper",
        }
        if not any_has_kwarg:
            for pat_idx, pat in enumerate(_NEW_PARAM_OR_ATTR_PATTERNS):
                for m_new in pat.finditer(f"{clean_title}\n{clean_text}"):
                    cand_new = m_new.group(1).strip()
                    cand_low = cand_new.lower()
                    if len(cand_low) < 3 or cand_low in _NEW_API_NON_IDENT:
                        continue
                    # Pattern 0 explicitly names a parameter/kwarg/option/attribute/method on the grounded target;
                    # Pattern 1 (`Added <X> to <ClassName>`) checks `<ClassName>` MRO members, params, and self_attrs.
                    absent_on_target_and_mro = (
                        cand_low not in all_params_and_mro
                        and cand_low not in all_grounded_self_attrs
                        and cand_low not in all_target_members_and_mro
                    )
                    if absent_on_target_and_mro and (pat_idx == 0 or len(mro_classes_low) > 0):
                        spec.net_new_api_veto = True
                        spec.net_new_api_reason = f"net_new_api_absent_on_target_mro:{cand_new}"
                        break
                if spec.net_new_api_veto:
                    break

            if not spec.net_new_api_veto:
                for m_opt in _NEW_OPTION_VALUE_RE.finditer(f"{clean_title}\n{clean_text}"):
                    p_nm, opt_val = m_opt.group(1).lower(), m_opt.group(2)
                    owner_files = {
                        str(pd["rel_path"])
                        for pd in target_defs_for_mining
                        if p_nm in {str(x).lower() for x in (*(pd.get("pos_params") or []), *(pd.get("kwonly_params") or []))}
                    }
                    if owner_files:
                        owner_consts = set().union(*(deep_by_file[rf]["all_str_constants"] for rf in owner_files if rf in deep_by_file))
                        if opt_val not in owner_consts:
                            spec.net_new_api_veto = True
                            spec.net_new_api_reason = f"net_new_enum_option_absent_in_prod:{p_nm}={opt_val}"
                            break

    n_cand_syms = max(1, len(spec.sanitized_symbols))
    spec.grounded_symbol_precision_proxy = round(min(1.0, len(spec.repo_grounded_anchors) / n_cand_syms), 4)
    spec.private_target_ratio = round(private_cnt / max(1, len(target_defs_for_mining[:8])), 4)
    spec.has_c2_literal_contract = any(bool(x.get("segments")) for x in spec.c2_warning_exception_literals)
    spec.has_c4_public_bridge = bool(spec.c4_public_entrypoint_bridge)
    return spec


def audit_contract_card_hygiene(
    card_text: str,
    index: RepoSourceIndex,
    max_bytes: int = DEFAULT_CONTRACT_CARD_MAX_BYTES,
) -> list[str]:
    """Safeguard 6: Programmatically verify `<= 1,200 B`, `100%` valid prod spans, and `0` test leaks."""
    errors: list[str] = []
    b_len = len(card_text.encode("utf-8"))
    if b_len > max_bytes:
        errors.append(f"byte_budget_exceeded:{b_len}>{max_bytes}")

    # Verify every `[path:Lstart-Lend]` citation in the card
    for m_sp in re.finditer(r"\[([A-Za-z0-9_./-]+\.py):L(\d+)-L(\d+)\]", card_text):
        rp, ls, le = m_sp.group(1), int(m_sp.group(2)), int(m_sp.group(3))
        if Path(rp).name == "conftest.py" or PORTABLE_TEST_RE.search(rp):
            errors.append(f"test_path_leak_in_span:{rp}")
            continue
        if _verify_prod_span(index, rp, ls, le) is None:
            errors.append(f"unverified_prod_span:{rp}:L{ls}-L{le}")

    # Check for any test file path or test function/class identifier leakage
    for t_rel in index.test_files:
        if t_rel in card_text:
            errors.append(f"test_file_leak:{t_rel}")
            break
    for m_tok in re.finditer(r"\b(test_[A-Za-z0-9_]+|Test[A-Z][A-Za-z0-9_]*)\b", card_text):
        tok = m_tok.group(1)
        # Flag if it is NOT a verified production symbol in `prod_by_leaf_lower`
        pdefs = index.prod_by_leaf_lower.get(tok.lower()) or []
        if not pdefs:
            errors.append(f"test_identifier_leak:{tok}")
            break
    return errors


def _strip_test_like_tokens(text: str, index: RepoSourceIndex) -> str:
    def _repl(m: re.Match[str]) -> str:
        tok = m.group(1)
        if index.prod_by_leaf_lower.get(tok.lower()):
            return tok
        return "<redacted>"

    return re.sub(r"\b(test_[A-Za-z0-9_]+|Test[A-Z][A-Za-z0-9_]*)\b", _repl, text)


def enrich_task_clues_with_implicit_spec(
    clues: TaskClues,
    spec: BaseProdImplicitSpec,
    index: RepoSourceIndex | None = None,
) -> TaskClues:
    """Return a clean `TaskClues` instance enriched with `BaseProdImplicitSpec` grounded anchors & C4 entrypoints.

    Does not mutate `clues` or `extract_task_clues`; preserves full backward compatibility when
    `spec.has_inlined_issue` is True.
    """
    if spec.has_inlined_issue:
        return clues

    default_span = (
        clues.explicit_symbols[0]["span"]
        if clues.explicit_symbols
        else {"line_start": 1, "line_end": 1, "quote": "implicit_base_prod_contract"}
    )
    new_syms: list[dict[str, Any]] = []
    seen_s: set[str] = set()
    for item in clues.explicit_symbols:
        s = str(item.get("symbol") or "").strip(".")
        if not is_noise_symbol_token(s) and s.lower() not in seen_s:
            seen_s.add(s.lower())
            new_syms.append(dict(item))

    for pdef in spec.grounded_prod_defs[:8]:
        lf = str(pdef["leaf"])
        if len(lf) >= 3 and not lf.startswith("__") and lf.lower() not in seen_s:
            seen_s.add(lf.lower())
            new_syms.append({"symbol": lf, "source": "backtick_ident", "span": default_span})

    for c4 in spec.c4_public_entrypoint_bridge[:6]:
        pub = str(c4["public_entrypoint"])
        if pub.lower() not in seen_s:
            seen_s.add(pub.lower())
            new_syms.append({"symbol": pub, "source": "backtick_call", "span": default_span})

    # Include same-module C3 helper callees defined inside grounded prod files (e.g. `_initialize_nmf` in `nmf.py`)
    if index is not None:
        grounded_file_set = set(spec.grounded_prod_files[:3])
        for c3 in spec.c3_collaborator_side_effects:
            if c3.get("kind") == "callee":
                cal_nm = str(c3["target"])
                cal_low = cal_nm.lower()
                if cal_low not in seen_s:
                    c_pdefs = [
                        d for d in (index.prod_by_leaf_lower.get(cal_low) or [])
                        if str(d["rel_path"]) in grounded_file_set
                    ]
                    if c_pdefs:
                        new_syms.append({"symbol": cal_nm, "source": "backtick_call", "span": default_span})
                        seen_s.add(cal_low)

    # Keep `explicit_paths` strictly to genuine explicit paths in `task.md` (zero file-wide flooding!)
    new_paths = [dict(p) for p in clues.explicit_paths]

    new_excs = [dict(e) for e in clues.exceptions_and_warnings]
    seen_e = {str(e.get("name") or "").lower() for e in new_excs}
    for ex_nm in spec.implicit_exceptions_warnings:
        if ex_nm.lower() not in seen_e:
            seen_e.add(ex_nm.lower())
            new_excs.append({"name": ex_nm, "span": default_span})
    for c2 in spec.c2_warning_exception_literals[:6]:
        enm = str(c2.get("exc_or_fn") or "")
        if enm.endswith(("Error", "Exception", "Warning")) and enm.lower() not in seen_e:
            seen_e.add(enm.lower())
            new_excs.append({"name": enm, "span": default_span})

    clean_kws = [k for k in clues.keywords if not is_noise_symbol_token(k)]
    for bt in spec.module_bridge_tokens:
        if bt not in clean_kws:
            clean_kws.append(bt)

    return TaskClues(
        explicit_paths=new_paths,
        explicit_symbols=new_syms,
        inferred_symbol_stems=[dict(x) for x in clues.inferred_symbol_stems if not is_noise_symbol_token(str(x.get("stem") or ""))],
        explicit_kwargs=[dict(x) for x in clues.explicit_kwargs],
        exceptions_and_warnings=new_excs,
        backends_and_guards=[dict(x) for x in clues.backends_and_guards],
        boundary_predicates=[dict(x) for x in clues.boundary_predicates],
        result_dimensions=[dict(x) for x in clues.result_dimensions],
        sub_requirements=[dict(x) for x in clues.sub_requirements],
        keywords=clean_kws[:40],
    )


def render_implicit_production_contract_card(
    spec: BaseProdImplicitSpec,
    index: RepoSourceIndex,
    max_bytes: int = DEFAULT_CONTRACT_CARD_MAX_BYTES,
) -> str:
    """Render deterministic `<= 1,200 B` `Implicit Production Contract Card` with zero test leakage."""
    header = "### Implicit Base Production Contract (`BaseProdImplicitSpec`)"
    bullets: list[str] = []

    for c1 in spec.c1_signature_defaults[:3]:
        sp = c1["span"]
        params = ", ".join([*c1["pos_params"][:5], *(f"*{k}" for k in c1["kwonly_params"][:3])])
        defs = ", ".join(f"{k}={v}" for k, v in list(c1["defaults"].items())[:3])
        sig_txt = f"{c1['qual_name']}({params})" + (f" defaults[{defs}]" if defs else "")
        bullets.append(
            f"- C1 Signature [{sp['path']}:L{sp['start_line']}-L{sp['end_line']}]: "
            f"{_strip_test_like_tokens(sig_txt, index)}"
        )

    if spec.net_new_api_veto:
        bullets.append(f"- C1 New-API Check: {_strip_test_like_tokens(spec.net_new_api_reason, index)}")

    for c4 in spec.c4_public_entrypoint_bridge[:3]:
        sp = c4["span"]
        bullets.append(
            f"- C4 Entrypoint [{sp['path']}:L{sp['start_line']}-L{sp['end_line']}]: "
            f"`{c4['private_target']}` -> public `{c4['public_qual_name']}` ({c4['hops']}h)"
        )

    for c2 in spec.c2_warning_exception_literals[:3]:
        sp = c2["span"]
        seg = f' "{c2["segments"][0][:68]}"' if c2["segments"] else ""
        line = (
            f"- C2 Raise/Warn [{sp['path']}:L{sp['start_line']}-L{sp['end_line']}]: "
            f"{c2['exc_or_fn']} in `{c2['qual_name']}`{seg}"
        )
        bullets.append(_strip_test_like_tokens(line, index))

    for c3 in spec.c3_collaborator_side_effects[:3]:
        sp = c3["span"]
        line = (
            f"- C3 SideEffect [{sp['path']}:L{sp['start_line']}-L{sp['end_line']}]: "
            f"{c3['kind']} `{c3['target']}` in `{c3['owner']}`"
        )
        bullets.append(_strip_test_like_tokens(line, index))

    if not bullets:
        bullets.append("- No uniquely grounded base production contract spans (<= 8-def ambiguity gate).")

    kept: list[str] = [header]
    for b in bullets:
        trial = "\n".join([*kept, b])
        if len(trial.encode("utf-8")) <= max_bytes:
            kept.append(b)
        else:
            break
    card = "\n".join(kept)
    errs = audit_contract_card_hygiene(card, index, max_bytes=max_bytes)
    if errs:
        raise ValueError(f"Contract card hygiene check failed: {errs}")
    return card


def compute_implicit_enriched_eqrrf_ranks(
    index: RepoSourceIndex,
    task_markdown: str,
    clues: TaskClues | None = None,
    canonical_p0: list[str] | None = None,
    spec: BaseProdImplicitSpec | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, list[dict[str, Any]]], BaseProdImplicitSpec]:
    """Compute implicit-contract-enriched 5-channel `EqRRF` over `index.all_tests`.

    Preserves exact frozen `compute_eqrrf_5channel_ranks` behavior when `task.md` already
    carries an inlined Issue (`spec.has_inlined_issue == True`), guaranteeing strict
    non-degradation on `Pos-WithIss` while activating `BaseProdImplicitSpec` across all
    issue-free PRs (`Pos-NoIss` and `Neg-40` alike).
    """
    from .analyzers import _bm25_tokens

    if clues is None:
        clues = extract_task_clues(task_markdown)
    if spec is None:
        spec = extract_base_prod_implicit_spec(task_markdown, index, clues=clues)
    p0_list = list(canonical_p0 or [])

    from experiment.openspec_routed.v52_w6_ranker import compute_eqrrf_5channel_ranks

    base_rmeta, base_mdefs = compute_eqrrf_5channel_ranks(index, clues, [])
    if spec.has_inlined_issue:
        return compute_eqrrf_5channel_ranks(index, clues, p0_list)[0], base_mdefs, spec

    prod_meta = _get_tree_prod_meta(index)
    clean_title, clean_text, _ = sanitize_task_markdown_for_grounding(task_markdown)

    # 1. Build clean + grounded leaf map & matched_prod_defs
    explicit_leaves: dict[str, dict[str, Any]] = {}
    matched_prod_defs: dict[str, list[dict[str, Any]]] = {}
    has_callee_disambig = any(a.get("kind") == "callee_disambiguated_owner" for a in spec.repo_grounded_anchors)
    grounded_file_set_all = set(spec.grounded_prod_files[:4])

    for pdef in spec.grounded_prod_defs:
        lf_low = str(pdef["leaf"]).lower()
        if len(lf_low) >= 3 and not lf_low.startswith("__"):
            all_pdefs = index.prod_by_leaf_lower.get(lf_low) or [pdef]
            t_callers = index.tests_by_called_leaf_lower.get(lf_low) or []
            if len(all_pdefs) <= 8 and len(t_callers) <= 180:
                matched_prod_defs.setdefault(lf_low, []).append(pdef)
                explicit_leaves.setdefault(lf_low, {"symbol": pdef["leaf"], "source": "grounded_prod_def"})

    for sym in spec.sanitized_symbols:
        leaf = sym.rsplit(".", 1)[-1].lower()
        if len(leaf) >= 3:
            pdefs = index.prod_by_leaf_lower.get(leaf) or []
            if has_callee_disambig and pdefs and grounded_file_set_all:
                in_dom = [d for d in pdefs if str(d["rel_path"]) in grounded_file_set_all]
                if not in_dom:
                    continue
                pdefs = in_dom
            t_callers = index.tests_by_called_leaf_lower.get(leaf) or []
            if len(t_callers) > 200 and spec.grounded_prod_defs:
                continue
            explicit_leaves.setdefault(leaf, {"symbol": sym, "source": "clean_explicit"})
            if pdefs:
                matched_prod_defs.setdefault(leaf, pdefs[:8])

    for inf in clues.inferred_symbol_stems:
        st = str(inf["stem"]).lower()
        if not is_noise_symbol_token(st):
            for pleaf, pdefs in index.prod_by_leaf_lower.items():
                if pleaf.startswith(st) and len(pleaf) <= len(st) + 4:
                    matched_prod_defs.setdefault(pleaf, pdefs[:6])
                    explicit_leaves.setdefault(pleaf, {"symbol": pdefs[0]["leaf"], "source": "inferred_stem"})

    if p0_list:
        p0_prod_freq: Counter[str] = Counter()
        for pid in p0_list:
            t_m = index.tests_by_id.get(pid)
            if not t_m:
                continue
            for lf in t_m.get("called_leaves") or []:
                lf_low = lf.lower()
                if len(lf_low) >= 4 and lf_low in index.prod_by_leaf_lower:
                    callers_cnt = len(index.tests_by_called_leaf_lower.get(lf_low) or [])
                    if 1 <= callers_cnt <= 180:
                        p0_prod_freq[lf_low] += 1
        for lf_low, _cnt in p0_prod_freq.most_common(6):
            pdefs = index.prod_by_leaf_lower.get(lf_low) or []
            if pdefs and lf_low not in explicit_leaves:
                matched_prod_defs.setdefault(lf_low, pdefs[:6])
                explicit_leaves[lf_low] = {"symbol": pdefs[0]["leaf"], "source": "p0_inferred_anchor"}

    # Channel 1: `ch_call` (direct callers + C4 public entrypoint bridge, zero sibling-function flooding!)
    has_primary_anchor = any(m.get("source") != "p0_inferred_anchor" for m in explicit_leaves.values()) or bool(
        spec.c4_public_entrypoint_bridge
    )
    ch_call_sc: dict[str, float] = defaultdict(float)
    for leaf_low, clue_meta in explicit_leaves.items():
        src_kind = clue_meta.get("source")
        if src_kind == "p0_inferred_anchor":
            weight = 1.5 if has_primary_anchor else 4.5
        elif src_kind == "inferred_stem":
            weight = 4.8
        elif src_kind == "grounded_prod_def":
            weight = 6.2
        else:
            weight = 6.5 if leaf_low in matched_prod_defs else 4.0
        callers = index.tests_by_called_leaf_lower.get(leaf_low) or []
        idf = 1.0 if len(callers) <= 25 else (0.55 if len(callers) <= 120 else 0.18)
        for tid in callers:
            ch_call_sc[tid] += weight * idf

    for c4 in spec.c4_public_entrypoint_bridge:
        pub_low = str(c4["public_entrypoint"]).lower()
        callers = index.tests_by_called_leaf_lower.get(pub_low) or []
        idf = 1.0 if len(callers) <= 25 else (0.55 if len(callers) <= 120 else 0.22)
        hop_decay = 1.0 if int(c4["hops"]) == 1 else 0.78
        for tid in callers:
            ch_call_sc[tid] += 4.6 * idf * hop_decay

    # Same-module C3 internal helper callees defined in grounded prod files (e.g. `_initialize_nmf` in `nmf.py`)
    grounded_fset_top = set(spec.grounded_prod_files[:2])
    for c3 in spec.c3_collaborator_side_effects:
        if c3.get("kind") == "callee":
            cal_low = str(c3["target"]).lower()
            c_pdefs = [d for d in (index.prod_by_leaf_lower.get(cal_low) or []) if str(d["rel_path"]) in grounded_fset_top]
            if c_pdefs:
                callers = index.tests_by_called_leaf_lower.get(cal_low) or []
                if 1 <= len(callers) <= 25:
                    for tid in callers:
                        ch_call_sc[tid] += 4.4

    # Channel 2: `ch_path` (explicit paths + high-IDF Prod-to-Test module mirror incl. `tests/<mod>/tests.py` + MRO base class)
    explicit_file_stems: set[str] = set()
    for p_item in clues.explicit_paths:
        stem = re.sub(r"^test_|_test$", "", Path(p_item["path"]).stem.lower())
        if len(stem) >= 3 and stem not in _GENERIC_PATH_PARTS:
            explicit_file_stems.add(stem)

    n_pfiles = prod_meta["n_prod_files"]
    dir_seg_df = prod_meta["dir_seg_df"]
    grounded_file_stems: set[str] = set()
    grounded_dir_pairs: list[set[str]] = []
    for rel in spec.grounded_prod_files[:4]:
        p_obj = Path(rel)
        st = p_obj.stem.lower().lstrip("_")
        if len(st) >= 3 and st not in _GENERIC_PATH_PARTS:
            if len(prod_meta["prod_files_by_stem"].get(st) or []) <= 4:
                grounded_file_stems.add(st)
        # Only keep distinctive leaf directory segments (<= 6% of prod files, excluding top-level repo packages!)
        d_segs = {
            part.lower().lstrip("_")
            for part in p_obj.parts[:-1]
            if len(part.lower().lstrip("_")) >= 3
            and part.lower().lstrip("_") not in _GENERIC_PATH_PARTS
            and 0 < dir_seg_df.get(part.lower().lstrip("_"), 0) <= max(8, int(0.06 * n_pfiles))
        }
        if d_segs:
            grounded_dir_pairs.append(d_segs)

    # Identify base test class files whose subclasses live in test files matching grounded module stems
    mro_boosted_test_files: set[str] = set()
    if grounded_file_stems or grounded_dir_pairs:
        matched_sub_test_files: set[str] = set()
        for t_rel in index.test_files:
            tl = t_rel.lower()
            t_stem = re.sub(r"^test_|_test$", "", Path(tl).stem)
            if any(gs in t_stem for gs in grounded_file_stems) or any(
                len(ds) >= 2 and all(seg in tl for seg in ds) for ds in grounded_dir_pairs
            ):
                matched_sub_test_files.add(t_rel)
        for t_rel in matched_sub_test_files:
            tf_meta = index.test_files.get(t_rel) or {}
            for c_info in (tf_meta.get("classes") or {}).values():
                for b_expr in c_info.get("bases") or []:
                    b_leaf = b_expr.rsplit(".", 1)[-1]
                    for b_file in prod_meta["base_class_files"].get(b_leaf) or []:
                        if b_file != t_rel:
                            mro_boosted_test_files.add(b_file)

    clean_kws = [
        k for k in clues.keywords[:28]
        if not is_noise_symbol_token(k) and k not in _NOISE_TOKEN_SET
    ][:24]
    kw_set = set(clean_kws)
    kwarg_names = {x["param"].lower() for x in clues.explicit_kwargs}
    # Bridge `C1_signature_defaults` parameter names into `ch_kwarg` when explicit kwargs are absent!
    c1_sig_param_names: set[str] = set()
    for c1 in spec.c1_signature_defaults[:6]:
        for p_nm in (*(c1.get("pos_params") or []), *(c1.get("kwonly_params") or [])):
            pl = str(p_nm).lower()
            if len(pl) >= 4 and pl not in {"self", "args", "kwargs", "data", "name", "value", "path", "text"}:
                c1_sig_param_names.add(pl)
    kwarg_vals = {x["value"].lower() for x in clues.explicit_kwargs if len(x["value"]) >= 2}
    c3_setting_keys = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "setting_key"
    } | {
        str(s).lower() for s in spec.sanitized_symbols if s.isupper() and len(s) >= 6 and "_" in s
    } | {
        str(x["param"]).lower() for x in clues.explicit_kwargs if str(x["param"]).isupper() and len(str(x["param"])) >= 6
    }
    c3_attrs = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "mutated_attr"
    }
    c3_mockable_leaves = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "callee"
    } | {
        str(d["leaf"]).lower() for d in spec.grounded_prod_defs if str(d["leaf"]).startswith("_")
    }

    explicit_exc_names = {e.lower() for e in spec.implicit_exceptions_warnings}
    c2_inferred_exc_names = {
        str(c2["exc_or_fn"]).lower()
        for c2 in spec.c2_warning_exception_literals
        if str(c2["exc_or_fn"]).endswith(("Error", "Exception", "Warning"))
    } - explicit_exc_names
    raw_prose_toks_low = {
        m.group(1).lower()
        for m in _WORD_TOK_RE.finditer(f"{clean_title}\n{clean_text}")
        if len(m.group(1)) >= 4 and m.group(1).lower() not in STOPWORDS
    }
    c2_distinctive_segs = [
        seg.lower()
        for c2 in spec.c2_warning_exception_literals
        for seg in c2.get("segments") or []
        if len(seg) >= 12
    ][:12]

    guard_tokens = {x["guard"].lower() for x in clues.backends_and_guards}
    pred_ids = {p["predicate_id"] for p in clues.boundary_predicates}
    want_ns = any(k in kw_set for k in ("__lazy_modules__", "lazy", "import", "serializable", "__all__"))
    want_exc_contract = any(
        d["dimension"] == "EXCEPTION_OR_WARNING_CONTRACT" for d in clues.result_dimensions
    ) or bool(re.search(r"\b(?:error\s+messages?|warnings?|deprecat\w+|raises?)\b", clean_title, re.IGNORECASE))
    title_kw_toks = {t.lower() for t in re.findall(r"[A-Za-z0-9]{4,}", clean_title) if not is_noise_symbol_token(t)}

    ch_path_sc: dict[str, float] = defaultdict(float)
    ch_kw_sc: dict[str, float] = defaultdict(float)
    ch_guard_sc: dict[str, float] = defaultdict(float)
    candidate_test_files_for_deep_scan: Counter[str] = Counter()

    for t in index.all_tests:
        tid = t["test_id"]
        rel_p = t["rel_path"]
        rel_low = rel_p.lower()
        q_low = t["qual_name"].lower()
        raw_t_stem = Path(rel_low).stem
        if raw_t_stem in {"tests", "test"} and len(Path(rel_low).parts) >= 2:
            t_stem = re.sub(r"_tests$|^test_", "", Path(rel_low).parent.name)
        else:
            t_stem = re.sub(r"^test_|_test$", "", raw_t_stem)

        p_sc = 0.0
        for p_item in clues.explicit_paths:
            if rel_low.endswith(p_item["path"].lower()):
                p_sc += 10.0
        for st in explicit_file_stems:
            if st in rel_low:
                p_sc += 3.5
        for gst in grounded_file_stems:
            if gst == t_stem or f"_{gst}" in t_stem or f"{gst}_" in t_stem:
                p_sc += 4.8
        for d_segs in grounded_dir_pairs:
            t_parts = {re.sub(r"_tests$", "", pt.lower().lstrip("_")) for pt in Path(rel_low).parts[:-1]}
            ov_d = d_segs & t_parts
            if len(ov_d) >= 2:
                p_sc += 4.8
            elif len(ov_d) == 1 and len(d_segs) == 1:
                p_sc += 3.2
        if rel_p in mro_boosted_test_files:
            p_sc += 3.8
            if title_kw_toks and (title_kw_toks & set(re.findall(r"[a-z0-9]{4,}", q_low))):
                ch_call_sc[tid] += 3.6
        for leaf_low, c_meta in explicit_leaves.items():
            if len(leaf_low) >= 4 and (leaf_low in q_low or leaf_low in rel_low):
                src_m = c_meta.get("source")
                if src_m == "p0_inferred_anchor" and has_primary_anchor:
                    p_sc += 0.9
                else:
                    p_sc += 4.5 if src_m == "clean_explicit" else 2.8
        if ch_call_sc.get(tid, 0.0) >= 5.5:
            p_sc += 2.8
        if kw_set:
            toks = set(re.findall(r"[a-z0-9]{3,}", f"{rel_low} {q_low}"))
            ov = kw_set & toks
            if ov:
                p_sc += 1.0 * min(5, len(ov))
        if p_sc > 0.0:
            ch_path_sc[tid] = p_sc
            candidate_test_files_for_deep_scan[rel_p] += 1

        k_sc = 0.0
        if "SINGLE_LINE_NO_TRAILING_NEWLINE" in pred_ids and t.get("has_single_line_no_nl_str"):
            k_sc += 4.8
        if "DUPLICATE_OR_MANGLED_KEYS" in pred_ids and t.get("has_dup_csv_or_mangled_key"):
            k_sc += 3.5
        if "NUMERIC_TYPE_OR_SCALAR_VALIDATION" in pred_ids and t.get("has_float_int_literal"):
            k_sc += 4.2
        t_kws = {k.lower() for k in t["kw_names"]}
        kw_ov = kwarg_names & t_kws
        if kw_ov:
            k_sc += 2.6 * len(kw_ov)
        if c1_sig_param_names and (p_sc >= 2.5 or tid in ch_call_sc):
            c1_ov = c1_sig_param_names & t_kws
            if c1_ov:
                k_sc += 2.2 * min(3, len(c1_ov))
        if c3_attrs and (p_sc >= 2.5 or tid in ch_call_sc):
            if any(at in q_low for at in c3_attrs):
                k_sc += 2.4
            c3_kw_ov = c3_attrs & t_kws
            if c3_kw_ov:
                k_sc += 3.8 * min(2, len(c3_kw_ov))
                ch_call_sc[tid] += 2.6
        if title_kw_toks and (p_sc >= 3.0 or tid in ch_call_sc):
            t_q_ov = title_kw_toks & set(re.findall(r"[a-z0-9]{4,}", q_low))
            if t_q_ov:
                k_sc += 1.6 * min(3, len(t_q_ov))
        t_strs_low = " ".join(t["str_samples"]).lower()
        # Expand 1-hop test-file helper calls & string samples (e.g. shared helper in `test_module.py`)
        tf_helpers = (index.test_files.get(rel_p) or {}).get("helpers") or {}
        t_cls = str(t.get("class_name") or "")
        helper_calls_low: set[str] = set()
        helper_strs_parts: list[str] = []
        for lf_c in t.get("called_leaves") or []:
            h_rec = tf_helpers.get(lf_c) or (tf_helpers.get(f"{t_cls}.{lf_c}") if t_cls else None)
            if h_rec:
                helper_calls_low.update(str(x).lower() for x in (h_rec.get("called_leaves") or []))
                helper_strs_parts.extend(str(s).lower() for s in (h_rec.get("str_samples") or [])[:6])
        if helper_calls_low:
            ov_hc = helper_calls_low & set(explicit_leaves.keys())
            if ov_hc:
                ch_call_sc[tid] += 3.2 * min(2, len(ov_hc))
        if helper_strs_parts:
            t_strs_low = f"{t_strs_low} {' '.join(helper_strs_parts)}"

        if kwarg_vals and any(v in t_strs_low for v in kwarg_vals):
            k_sc += 2.0
        if c3_setting_keys and any(sk in t_strs_low for sk in c3_setting_keys):
            k_sc += 4.2
        # Within-grounded-module umbrella host & conciseness tie-breaker (`pytest` parametrize / `unittest` subTest parity)
        if p_sc >= 4.0 or tid in ch_call_sc:
            decs_j = " ".join(t["decorators"]).lower()
            calls_j = {str(x).lower() for x in (t.get("called_leaves") or [])}
            is_umbrella_host = "parametrize" in decs_j or "subtest" in calls_j
            if is_umbrella_host:
                p_sc += 0.45
                k_sc += 0.85
            fn_quals = [q for q in str(t["leaf"]).lower().split("_") if q and q != "test"]
            p_sc += 0.15 / max(1.0, float(len(fn_quals)))
            ch_path_sc[tid] = p_sc
        if k_sc > 0.0:
            ch_kw_sc[tid] = k_sc

        g_sc = 0.0
        t_raises_low = {x.lower() for x in t["raises_warns"]}
        if explicit_exc_names and (explicit_exc_names & t_raises_low):
            g_sc += 3.2
        elif c2_inferred_exc_names and (p_sc >= 2.5 or tid in ch_call_sc) and (c2_inferred_exc_names & t_raises_low):
            g_sc += 3.0
        if want_exc_contract and (p_sc >= 2.5 or tid in ch_call_sc) and t["raises_warns"]:
            g_sc += 2.8
        if guard_tokens:
            decs_low = " ".join(t["decorators"]).lower()
            args_low = " ".join([*t["direct_usefixtures"], *t["arg_names"]]).lower()
            if any(gt in decs_low or gt in args_low for gt in guard_tokens):
                g_sc += 4.0
        if want_ns and t.get("has_namespace_dict"):
            g_sc += 4.8
        if g_sc > 0.0:
            ch_guard_sc[tid] = g_sc

        if tid in ch_call_sc:
            candidate_test_files_for_deep_scan[rel_p] += 2

    # Safeguard 1: Full-AST (>80-char) C2 literal, C3 mock-string, setting-key, and self.<attr> scan on top candidate test files
    if (c2_distinctive_segs or c3_mockable_leaves or c3_setting_keys or c3_attrs) and candidate_test_files_for_deep_scan:
        top_tfiles = [tf for tf, _ in candidate_test_files_for_deep_scan.most_common(32)]
        for tf in top_tfiles:
            per_tid_full = parse_test_file_full_literals_and_mocks(index, tf)
            for tid, fmeta in per_tid_full.items():
                fblob = fmeta["full_str_blob_lower"]
                if c2_distinctive_segs and any(seg in fblob for seg in c2_distinctive_segs):
                    ch_guard_sc[tid] += 5.5
                if c3_mockable_leaves and (fmeta["mock_target_leaves"] & c3_mockable_leaves):
                    ch_call_sc[tid] += 4.8
                if c3_setting_keys and any(sk in fblob for sk in c3_setting_keys):
                    ch_kw_sc[tid] += 4.0
                if c3_attrs and (fmeta["attr_accesses"] & c3_attrs):
                    ch_kw_sc[tid] += 3.2

    # Channel 5: Enriched BM25 prose channel (de-noised + grounded anchors + C4 public entrypoints + module bridge)
    q_terms = _bm25_tokens(
        " ".join(
            spec.sanitized_symbols
            + [a["token"] for a in spec.repo_grounded_anchors]
            + [c4["public_entrypoint"] for c4 in spec.c4_public_entrypoint_bridge]
            + spec.module_bridge_tokens
            + [x["param"] + " " + x["value"] for x in clues.explicit_kwargs]
            + clean_kws
        )
    )
    ch_bm25_sc: dict[str, float] = {}
    if q_terms and index.all_tests:
        q_counts = Counter(q_terms)
        q_vocab = set(q_counts)
        docs_tf: list[Counter[str]] = []
        doc_lens: list[int] = []
        df: Counter[str] = Counter()
        for t in index.all_tests:
            blob = f"{t['rel_path']} {t['qual_name']} {' '.join(t['called_leaves'])} {' '.join(t['kw_names'])} {' '.join(t['str_samples'])}"
            toks = _bm25_tokens(blob)
            doc_lens.append(max(1, len(toks)))
            tf = Counter(tok for tok in toks if tok in q_vocab)
            docs_tf.append(tf)
            for tok in tf:
                df[tok] += 1
        n_docs = len(index.all_tests)
        avgdl = sum(doc_lens) / max(1, n_docs)
        k1, b_param = 1.5, 0.75
        scored_bm25: list[tuple[float, str]] = []
        for t, tf, dl in zip(index.all_tests, docs_tf, doc_lens):
            if not tf:
                continue
            sc = 0.0
            for tok, qf in q_counts.items():
                f = tf.get(tok, 0)
                if f == 0:
                    continue
                idf = math.log(1.0 + (n_docs - df[tok] + 0.5) / (df[tok] + 0.5))
                sc += idf * ((f * (k1 + 1.0)) / (f + k1 * (1.0 - b_param + b_param * (dl / avgdl)))) * (1.0 + 0.15 * min(4, qf))
            if sc > 0.0:
                scored_bm25.append((sc, t["test_id"]))
        scored_bm25.sort(key=lambda x: (-x[0], x[1]))
        ch_bm25_sc = {tid: float(sc) for sc, tid in scored_bm25[:150]}

    def _to_ranks(sc_map: dict[str, float], cap: int = 200) -> dict[str, int]:
        ordered = sorted(sc_map.items(), key=lambda kv: (-kv[1], kv[0]))[:cap]
        return {tid: r_idx for r_idx, (tid, _) in enumerate(ordered, start=1)}

    r_call_e = _to_ranks(ch_call_sc, 200)
    r_path_e = _to_ranks(ch_path_sc, 200)
    r_kw_e = _to_ranks(ch_kw_sc, 200)
    r_guard_e = _to_ranks(ch_guard_sc, 200)
    r_bm25_e = _to_ranks(ch_bm25_sc, 150)

    # Non-degrading score-level RRF fusion: prevents 1-for-1 rank doubling (`k -> 2*k`) on baseline explicit hits
    # while promoting 3-4 channel implicit contract discoveries straight into Top-8!
    direct_callable_explicit = [
        s for s in spec.sanitized_symbols
        if 1 <= len(index.tests_by_called_leaf_lower.get(s.rsplit(".", 1)[-1].lower()) or []) <= 60
        and s.rsplit(".", 1)[-1].lower() in index.prod_by_leaf_lower
    ]
    top2_base = [m for m in base_rmeta.values() if int(m.get("eqrrf_full_rank", 999)) <= 2]
    has_strong_base_anchor = any(int(m.get("eqrrf_channels_hit", 0)) >= 3 for m in top2_base) or (
        bool(direct_callable_explicit)
        and any(int(m.get("ch_call_rank", 999)) <= 6 and int(m.get("ch_path_rank", 999)) <= 12 for m in top2_base)
    )

    all_hit_tids = set(base_rmeta) | set(r_call_e) | set(r_path_e) | set(r_kw_e) | set(r_guard_e) | set(r_bm25_e)
    rrf_entries: list[tuple[float, int, str]] = []
    per_tid_meta: dict[str, dict[str, Any]] = {}

    for tid in all_hit_tids:
        b_info = base_rmeta.get(tid) or {}
        b_rrf = float(b_info.get("eqrrf_score") or 0.0)
        e_rrf = 0.0
        e_hit = 0
        for rmap in (r_call_e, r_path_e, r_kw_e, r_guard_e, r_bm25_e):
            rk = rmap.get(tid)
            if rk is not None:
                e_rrf += 1.0 / (POOL_RRF_K + rk)
                e_hit += 1

        if has_strong_base_anchor:
            if e_hit >= 3:
                fused_rrf = max(b_rrf, e_rrf, 0.30 * b_rrf + 0.80 * e_rrf)
            elif b_rrf > 0.0:
                fused_rrf = max(b_rrf, 0.50 * b_rrf + 0.55 * e_rrf)
            else:
                fused_rrf = 0.55 * e_rrf
        else:
            fused_rrf = max(e_rrf, 0.92 * b_rrf, 0.20 * b_rrf + 0.88 * e_rrf) if e_hit >= 3 else max(0.92 * b_rrf, 0.25 * b_rrf + 0.85 * e_rrf)

        rc_best = min(r_call_e.get(tid, 999), int(b_info.get("ch_call_rank", 999)))
        rp_best = min(r_path_e.get(tid, 999), int(b_info.get("ch_path_rank", 999)))
        rk_best = min(r_kw_e.get(tid, 999), int(b_info.get("ch_kwarg_rank", 999)))
        rg_best = min(r_guard_e.get(tid, 999), int(b_info.get("ch_guard_rank", 999)))
        rb_best = min(r_bm25_e.get(tid, 999), int(b_info.get("ch_bm25_rank", 999)))
        n_hit = sum(1 for r_v in (rc_best, rp_best, rk_best, rg_best, rb_best) if r_v < 999)

        rrf_entries.append((fused_rrf, n_hit, tid))
        per_tid_meta[tid] = {
            "eqrrf_score": round(fused_rrf, 8),
            "eqrrf_channels_hit": n_hit,
            "ch_call_rank": rc_best,
            "ch_path_rank": rp_best,
            "ch_kwarg_rank": rk_best,
            "ch_guard_rank": rg_best,
            "ch_bm25_rank": rb_best,
        }

    rrf_entries.sort(key=lambda x: (-x[0], -x[1], x[2]))
    for full_rk, (_, _, tid) in enumerate(rrf_entries, start=1):
        per_tid_meta[tid]["eqrrf_full_rank"] = full_rk
    return per_tid_meta, matched_prod_defs, spec
