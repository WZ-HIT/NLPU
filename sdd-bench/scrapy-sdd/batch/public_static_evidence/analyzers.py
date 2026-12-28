"""Zero-oracle dual-path entry discovery and P0 bounded static analyzers (01-04).

All facts carry strict provenance (`fact_id`, `task_span`, `test_id`, `source_spans`,
`relation`, `resolution`, `alternatives`, `limitations`) and validate line bounds
and SHA-256 against the base repository snapshot before emission.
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

from .source_index import RepoSourceIndex, dotted_expr, safe_unparse
from .task_clues import TaskClues, extract_task_clues

MAX_CALL_HOPS = 2
MAX_ENUM_VALUES = 16
MAX_DEEP_CANDIDATES = 84

VALID_RESOLUTIONS = {"resolved", "ambiguous", "external", "unresolved"}
NON_DATA_SINK_LEAVES = {
    "raises", "warns", "assertRaises", "assertRaisesRegex", "assertWarns",
    "assertWarnsRegex", "deprecated_call", "skip", "skipif", "xfail",
    "assertEqual", "assertIn", "assertTrue", "assertFalse",
}
OUTPUT_EXPECTATION_VAR_PREFIXES = ("expected", "expect_", "want", "exp_", "ref_")
BM25_TOK_RE = re.compile(r"[A-Za-z0-9_]{3,}")


def _bm25_tokens(text: str) -> list[str]:
    out: list[str] = []
    for raw in BM25_TOK_RE.findall(text):
        low = raw.lower()
        out.append(low)
        if "_" in raw:
            out.extend(p.lower() for p in raw.split("_") if len(p) >= 3)
        else:
            camel = re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z][a-z]|\b)", raw)
            if len(camel) >= 2:
                out.extend(p.lower() for p in camel if len(p) >= 3)
    return out


def _bm25_prose_top_k(index: RepoSourceIndex, clues: TaskClues, top_k: int = 30) -> list[tuple[str, float]]:
    """Zero-oracle lexical BM25 channel to ensure pure-prose tasks without backticked symbols enter candidate pool."""
    q_terms = _bm25_tokens(
        " ".join(
            [x["symbol"] for x in clues.explicit_symbols]
            + [x["param"] + " " + x["value"] for x in clues.explicit_kwargs]
            + clues.keywords[:24]
        )
    )
    if not q_terms or not index.all_tests:
        return []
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
    scored: list[tuple[float, str]] = []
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
        if sc > 0:
            scored.append((sc, t["test_id"]))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [(tid, sc) for sc, tid in scored[:top_k]]


@dataclass
class StaticFact:
    fact_id: str
    category: str  # 01_CALL_ARGS | 02_RESULT_ASSERTION | 03_BOUNDARY_INPUT | 04_BYPASS_ENV_GUARD
    task_span: dict[str, Any]
    test_id: str
    source_spans: list[dict[str, Any]]
    relation: dict[str, Any]
    resolution: str
    alternatives: list[str] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CandidateEvidenceGroup:
    test_id: str
    rel_path: str
    qual_name: str
    lineno: int
    end_lineno: int
    decorator_start_line: int
    entry_paths: list[str]
    score: float
    matched_categories: list[str]
    matched_sub_requirements: list[str]
    facts: list[StaticFact] = field(default_factory=list)
    contrastive_sibling: dict[str, Any] | None = None
    mock_interception_warning: str | None = None
    mock_interception_line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["facts"] = [f.to_dict() for f in self.facts]
        return d


@dataclass
class TaskEvidenceBundle:
    task_id: str
    tree_sha256: str
    analyzer_version: str
    clues: dict[str, Any]
    candidate_pool_ids: list[str]  # Full C ranked list
    groups: list[CandidateEvidenceGroup]  # Deep-analyzed ranked groups
    diagnostics: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "tree_sha256": self.tree_sha256,
            "analyzer_version": self.analyzer_version,
            "clues": self.clues,
            "candidate_pool_ids": self.candidate_pool_ids,
            "groups": [g.to_dict() for g in self.groups],
            "diagnostics": self.diagnostics,
        }


def _make_verified_span(
    index: RepoSourceIndex,
    file_lines_cache: dict[str, list[str]],
    rel_path: str,
    start_line: int,
    end_line: int,
    role: str = "primary",
) -> dict[str, Any] | None:
    """Validate file existence, SHA-256 match, and line bounds. Invalid spans return None."""
    expected_sha = index.file_hashes.get(rel_path)
    if not expected_sha:
        return None
    lines = file_lines_cache.get(rel_path)
    if lines is None:
        fpath = index.repo_root / rel_path
        if not fpath.is_file():
            return None
        raw = fpath.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            return None
        lines = raw.decode("utf-8", errors="replace").splitlines()
        file_lines_cache[rel_path] = lines
    n_lines = len(lines)
    if n_lines == 0 or start_line < 1 or end_line < start_line or end_line > n_lines:
        return None
    return {
        "path": rel_path,
        "start_line": start_line,
        "end_line": end_line,
        "file_sha256": expected_sha,
        "role": role,
    }


def _make_fact(
    *,
    category: str,
    task_span: dict[str, Any],
    test_id: str,
    source_spans: list[dict[str, Any] | None],
    relation: dict[str, Any],
    resolution: str,
    alternatives: list[str] | None = None,
    limitations: list[str] | None = None,
) -> StaticFact | None:
    valid_spans = [s for s in source_spans if s is not None]
    if not valid_spans or resolution not in VALID_RESOLUTIONS:
        return None
    seed = f"{category}::{test_id}::{valid_spans[0]['path']}:{valid_spans[0]['start_line']}::{repr(sorted(relation.items()))}"
    fid = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:20]
    return StaticFact(
        fact_id=fid,
        category=category,
        task_span=task_span,
        test_id=test_id,
        source_spans=valid_spans,
        relation=relation,
        resolution=resolution,
        alternatives=list(alternatives or []),
        limitations=list(limitations or []),
    )


def _discover_dual_path_candidates(
    index: RepoSourceIndex,
    clues: TaskClues,
    *,
    canonical_p0: list[str] | None = None,
) -> tuple[list[tuple[str, float, list[str]]], dict[str, list[dict[str, Any]]]]:
    """Run Path A (symbol/P0-anchor -> prod -> test callsites), Path B (condition/guard/literal -> test AST), and Path C (BM25 prose fallback)."""
    scores: dict[str, float] = defaultdict(float)
    paths_by_tid: dict[str, set[str]] = defaultdict(set)
    matched_prod_defs: dict[str, list[dict[str, Any]]] = {}

    # 1. Resolve task symbols against production index
    explicit_leaves: dict[str, dict[str, Any]] = {}
    for item in clues.explicit_symbols:
        sym = item["symbol"]
        leaf = sym.rsplit(".", 1)[-1].lower()
        if len(leaf) >= 3:
            explicit_leaves.setdefault(leaf, item)
            pdefs = index.prod_by_leaf_lower.get(leaf)
            if pdefs:
                matched_prod_defs[leaf] = pdefs[:8]

    for inf in clues.inferred_symbol_stems:
        st = inf["stem"].lower()
        for pleaf, pdefs in index.prod_by_leaf_lower.items():
            if pleaf.startswith(st) and len(pleaf) <= len(st) + 4:
                matched_prod_defs.setdefault(pleaf, pdefs[:6])
                explicit_leaves.setdefault(pleaf, {"symbol": pdefs[0]["leaf"], "source": "inferred_stem", "span": inf["span"]})

    # Optional Stage-2 P0-conditioned reverse anchor expansion (strictly from P0 + base AST, zero oracle)
    if canonical_p0:
        default_sp = clues.explicit_symbols[0]["span"] if clues.explicit_symbols else {"line_start": 1, "line_end": 1, "quote": ""}
        p0_prod_freq: Counter[str] = Counter()
        for pid in canonical_p0:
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
            if pdefs:
                matched_prod_defs.setdefault(lf_low, pdefs[:6])
                explicit_leaves.setdefault(lf_low, {"symbol": pdefs[0]["leaf"], "source": "p0_inferred_anchor", "span": default_sp})

    # Path A: production symbols & explicit file stems -> test callsites (direct + 1-hop helper)
    for leaf_low, clue_meta in explicit_leaves.items():
        weight = 6.5 if leaf_low in matched_prod_defs else 4.0
        if clue_meta.get("source") == "inferred_stem":
            weight *= 0.8
        callers = index.tests_by_called_leaf_lower.get(leaf_low) or []
        # IDF dampening so ubiquitous calls like `get` or `DataFrame` don't drown specific ones
        idf = 1.0 if len(callers) <= 25 else (0.55 if len(callers) <= 120 else 0.22)
        for tid in callers:
            scores[tid] += weight * idf
            paths_by_tid[tid].add("path_a_symbol_call")

    explicit_file_stems: set[str] = set()
    for p_item in clues.explicit_paths:
        p_str = p_item["path"]
        stem = re.sub(r"^test_|_test$", "", Path(p_str).stem.lower())
        if len(stem) >= 3 and stem not in {"init", "__init__", "base", "common", "utils", "tests"}:
            explicit_file_stems.add(stem)

    kw_set = set(clues.keywords[:24])
    kwarg_names = {x["param"].lower() for x in clues.explicit_kwargs}
    kwarg_vals = {x["value"].lower() for x in clues.explicit_kwargs if len(x["value"]) >= 2}
    exc_names = {x["name"].lower() for x in clues.exceptions_and_warnings}
    guard_tokens = {x["guard"].lower() for x in clues.backends_and_guards}
    want_namespace_dict = any(
        k in kw_set for k in ("__lazy_modules__", "lazy", "import", "serializable", "__all__")
    )

    # Pre-identify guard-matching fixtures & decorator aliases for Path B
    # Distinguish explicit skip/xfail bypass guards from generic optional-dependency `importorskip` fixtures
    guard_matched_fixtures: set[str] = set()
    importorskip_only_fixtures: set[str] = set()
    guard_matched_aliases: set[str] = set()
    if guard_tokens:
        for fx_name, fx_defs in index.fixtures_by_name.items():
            fx_low = fx_name.lower()
            for fd in fx_defs:
                guards_list = fd.get("guards") or []
                cond_blob = " ".join(g["condition"].lower() + " " + g.get("reason", "").lower() for g in guards_list)
                if any(gt in fx_low or gt in cond_blob for gt in guard_tokens):
                    if any(g["guard_kind"] in {"skip", "xfail"} for g in guards_list):
                        guard_matched_fixtures.add(fx_name)
                    else:
                        importorskip_only_fixtures.add(fx_name)
        for c_meta in (*index.conftest_files.values(), *index.test_files.values()):
            for ma_name, ma in (c_meta.get("mark_aliases") or {}).items():
                blob = f"{ma_name} {ma.get('expr', '')} {' '.join(ma.get('usefixtures') or [])}".lower()
                if any(gt in blob for gt in guard_tokens):
                    guard_matched_aliases.add(ma_name)

    pred_ids = {p["predicate_id"] for p in clues.boundary_predicates}

    # Path B: direct scan over lightweight test descriptors for conditions, guards, kwargs, literals, names
    for t in index.all_tests:
        tid = t["test_id"]
        rel_low = t["rel_path"].lower()
        q_low = t["qual_name"].lower()
        has_api_call = "path_a_symbol_call" in paths_by_tid[tid]

        # Explicit path match
        for p_item in clues.explicit_paths:
            if rel_low.endswith(p_item["path"].lower()):
                scores[tid] += 10.0
                paths_by_tid[tid].add("path_a_explicit_file")
        for st in explicit_file_stems:
            if st in rel_low:
                scores[tid] += 3.5
                paths_by_tid[tid].add("path_a_module_stem")

        # Direct symbol name appearance in test method/class/path
        for leaf_low, c_meta in explicit_leaves.items():
            if len(leaf_low) >= 4 and (leaf_low in q_low or leaf_low in rel_low):
                w_name = 4.5 if c_meta.get("source") in {"backtick_call", "call_expr", "backtick_ident"} else 2.6
                scores[tid] += w_name
                paths_by_tid[tid].add("path_a_symbol_name")

        # Boundary input feature match in lightweight AST index (Category 03)
        has_boundary_hit = False
        if "SINGLE_LINE_NO_TRAILING_NEWLINE" in pred_ids and t.get("has_single_line_no_nl_str"):
            scores[tid] += 4.8
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")
        if "DUPLICATE_OR_MANGLED_KEYS" in pred_ids and t.get("has_dup_csv_or_mangled_key"):
            scores[tid] += 3.5
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")
        if "NUMERIC_TYPE_OR_SCALAR_VALIDATION" in pred_ids and t.get("has_float_int_literal"):
            scores[tid] += 4.2
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")

        # Kwarg name / literal match
        t_kws = {k.lower() for k in t["kw_names"]}
        kw_overlap = kwarg_names & t_kws
        if kw_overlap:
            scores[tid] += 2.2 * len(kw_overlap)
            paths_by_tid[tid].add("path_b_kwarg")

        t_strs_low = " ".join(t["str_samples"]).lower()
        if kwarg_vals and any(v in t_strs_low for v in kwarg_vals):
            scores[tid] += 2.0
            paths_by_tid[tid].add("path_b_literal")

        # Guard / decorator / fixture match (Category 04)
        has_guard_hit = False
        if guard_tokens:
            decs_set = set(t["decorators"])
            ufx_set = set(t["direct_usefixtures"]) | set(t["arg_names"])
            if (decs_set & guard_matched_aliases) or (ufx_set & guard_matched_fixtures):
                scores[tid] += 6.8
                has_guard_hit = True
                paths_by_tid[tid].add("path_b_env_guard")
            elif ufx_set & importorskip_only_fixtures:
                scores[tid] += 1.2
                paths_by_tid[tid].add("path_b_importorskip_fixture")
            elif any(gt in d.lower() for d in decs_set for gt in guard_tokens) or any(gt in rel_low or gt in q_low for gt in guard_tokens):
                scores[tid] += 2.2
                paths_by_tid[tid].add("path_b_env_guard")

        # Conjunction bonus: API call + (environment guard OR boundary literal)
        if has_api_call and (has_guard_hit or has_boundary_hit):
            scores[tid] += 5.5
            if has_guard_hit and has_boundary_hit:
                scores[tid] += 4.5

        # Exception / warning match (Category 07 / 02)
        if exc_names:
            rw_low = {x.lower() for x in t["raises_warns"]}
            if exc_names & rw_low:
                scores[tid] += 2.4
                paths_by_tid[tid].add("path_b_exception")

        # Module namespace introspection (`pd.__dict__`) when lazy/top-level import clues appear
        if want_namespace_dict and t.get("has_namespace_dict"):
            scores[tid] += 4.8
            paths_by_tid[tid].add("path_b_namespace_introspection")

        # Keyword overlap with test qualified name & path
        if kw_set:
            toks = set(re.findall(r"[a-z0-9]{3,}", f"{rel_low} {q_low}"))
            ov = kw_set & toks
            if ov:
                scores[tid] += 1.0 * min(5, len(ov))
                if len(ov) >= 2:
                    paths_by_tid[tid].add("path_b_lexical")

    # Path C: Hybrid BM25 Top-30 prose lexical channel (ensures pure-prose tasks without backticked symbols enter pool)
    bm25_top = _bm25_prose_top_k(index, clues, top_k=30)
    if bm25_top:
        max_bm25 = max(sc for _, sc in bm25_top) or 1.0
        for rank_idx, (tid, bsc) in enumerate(bm25_top):
            # Normalized modest lexical floor (2.4..5.6) so prose tasks enter deep AST without overriding strong 4-category structural coupling
            norm_boost = 2.4 + 3.2 * (bsc / max_bm25) * (1.0 - rank_idx / 45.0)
            scores[tid] += norm_boost
            paths_by_tid[tid].add("path_c_bm25_lexical")

    ranked = sorted(
        ((tid, sc, sorted(paths_by_tid[tid])) for tid, sc in scores.items() if sc >= 2.2),
        key=lambda x: (-x[1], x[0]),
    )
    return ranked, matched_prod_defs


def _analyze_literal_node(node: ast.AST) -> dict[str, Any]:
    """Deterministically inspect constant / container AST node properties (Category 01 & 03)."""
    if isinstance(node, ast.Constant):
        v = node.value
        if isinstance(v, float):
            raw_is_int_val = v.is_integer()
            return {
                "syntactic_type": "float",
                "repr": repr(v),
                "is_float_with_integral_value": raw_is_int_val,
            }
        if isinstance(v, int) and not isinstance(v, bool):
            return {"syntactic_type": "int", "repr": repr(v)}
        if isinstance(v, (str, bytes)):
            s = v.decode("utf-8", errors="replace") if isinstance(v, bytes) else v
            lines = s.splitlines()
            endswith_nl = s.endswith(("\n", "\r"))
            first_tokens = [x.strip() for x in lines[0].split(",")] if lines and "," in lines[0] else []
            has_dup_csv = len(first_tokens) >= 2 and len(set(first_tokens)) < len(first_tokens)
            has_quoted_nl = ('"' in s and "\n" in s and len(lines) >= 2)
            return {
                "syntactic_type": "bytes" if isinstance(v, bytes) else "str",
                "char_len": len(s),
                "line_count": len(lines) if s else 0,
                "endswith_newline": endswith_nl,
                "is_single_line_no_trailing_newline": (len(s) > 0 and len(lines) == 1 and not endswith_nl),
                "is_empty": len(s) == 0,
                "has_duplicate_csv_tokens": has_dup_csv,
                "has_quoted_multiline": has_quoted_nl,
                "has_regex_whitespace_escape": (r"\s" in s or r"\S" in s),
                "has_percent_escape": bool(re.search(r"%[0-9A-Fa-f]{2}", s)),
                "preview": repr(s[:64]),
            }
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        return {
            "syntactic_type": type(node).__name__.lower(),
            "element_count": len(node.elts),
            "is_empty": len(node.elts) == 0,
        }
    if isinstance(node, ast.Dict):
        keys_str = [k.value for k in node.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)]
        return {
            "syntactic_type": "dict",
            "element_count": len(node.keys),
            "is_empty": len(node.keys) == 0,
            "static_keys": keys_str[:12],
            "has_mangled_dup_key": any("." in k and k.split(".", 1)[0] in keys_str for k in keys_str),
        }
    return {"syntactic_type": "expr", "preview": safe_unparse(node, 70)}


def _extract_parametrize_bindings(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[dict[str, list[dict[str, Any]]], bool]:
    """Extract statically enumerable @parametrize rows up to MAX_ENUM_VALUES (16)."""
    param_values: dict[str, list[dict[str, Any]]] = defaultdict(list)
    capped = False
    for dec in fn.decorator_list:
        if not isinstance(dec, ast.Call):
            continue
        leaf = dotted_expr(dec.func).rsplit(".", 1)[-1]
        if leaf != "parametrize" or len(dec.args) < 2:
            continue
        a0, a1 = dec.args[0], dec.args[1]
        names: list[str] = []
        if isinstance(a0, ast.Constant) and isinstance(a0.value, str):
            names = [x.strip() for x in a0.value.split(",") if x.strip()]
        elif isinstance(a0, (ast.List, ast.Tuple)):
            names = [e.value.strip() for e in a0.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if not names or not isinstance(a1, (ast.List, ast.Tuple)):
            continue
        elts = a1.elts
        if len(elts) > MAX_ENUM_VALUES:
            capped = True
            elts = elts[:MAX_ENUM_VALUES]
        for row in elts:
            # Unwrap pytest.param(...)
            row_vals: list[ast.AST] = []
            if isinstance(row, ast.Call) and dotted_expr(row.func).endswith("param"):
                row_vals = list(row.args)
            elif len(names) > 1 and isinstance(row, (ast.Tuple, ast.List)):
                row_vals = list(row.elts)
            else:
                row_vals = [row]
            for nm, val_node in zip(names, row_vals):
                param_values[nm].append({
                    "lineno": getattr(val_node, "lineno", dec.lineno),
                    "dec_lineno": dec.lineno,
                    "dec_end_lineno": dec.end_lineno or dec.lineno,
                    "props": _analyze_literal_node(val_node),
                    "node": val_node,
                })
    return dict(param_values), capped


def _find_ast_test_node(tree: ast.Module, qual_name: str) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef | None, ast.ClassDef | None]:
    parts = qual_name.split(".")
    cur: list[ast.stmt] = tree.body
    enclosing_cls: ast.ClassDef | None = None
    for idx, p in enumerate(parts):
        found = None
        for n in cur:
            if isinstance(n, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == p:
                found = n
                break
        if found is None:
            return None, None
        if idx == len(parts) - 1 and isinstance(found, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return found, enclosing_cls
        if isinstance(found, ast.ClassDef):
            enclosing_cls = found
            cur = found.body
        else:
            return None, None
    return None, None


def _bind_call_to_signature(
    call: ast.Call,
    prod_defs: list[dict[str, Any]],
    var_env: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Bind callsite arguments against matched production signature(s), preserving literal types & omitted defaults."""
    explicit_pos: list[dict[str, Any]] = []
    star_args: list[str] = []
    for idx, a in enumerate(call.args):
        if isinstance(a, ast.Starred):
            star_args.append(safe_unparse(a.value, 40))
        else:
            p = _analyze_literal_node(a)
            if isinstance(a, ast.Name) and a.id in var_env and not var_env[a.id].get("ambiguous"):
                p = {**var_env[a.id]["props"], "via_var": a.id, "var_line": var_env[a.id]["lineno"]}
            explicit_pos.append({"index": idx, "expr": safe_unparse(a, 55), "type": p.get("syntactic_type"), "props": p})

    explicit_kw: dict[str, dict[str, Any]] = {}
    star_kwargs: list[dict[str, Any]] = []
    for kw in call.keywords:
        if kw.arg is None:
            # **params unpack! Check if `kw.value` is a local dict in var_env!
            unpacked_keys: list[str] = []
            nested_calls: list[str] = []
            res = "unresolved"
            if isinstance(kw.value, ast.Name) and kw.value.id in var_env:
                ve = var_env[kw.value.id]
                unpacked_keys = list(ve["props"].get("static_keys") or [])
                nested_calls = list(ve.get("nested_calls") or [])
                res = "resolved" if not ve.get("ambiguous") and unpacked_keys else "ambiguous"
            star_kwargs.append({
                "expr": safe_unparse(kw.value, 50),
                "resolution": res,
                "unpacked_keys": unpacked_keys,
                "nested_calls": nested_calls,
            })
        else:
            p = _analyze_literal_node(kw.value)
            if isinstance(kw.value, ast.Name) and kw.value.id in var_env and not var_env[kw.value.id].get("ambiguous"):
                p = {**var_env[kw.value.id]["props"], "via_var": kw.value.id, "var_line": var_env[kw.value.id]["lineno"]}
            explicit_kw[kw.arg] = {"expr": safe_unparse(kw.value, 55), "type": p.get("syntactic_type"), "props": p}

    if not prod_defs:
        fallback_bindings = {f"arg{p['index']}": f"{p['expr']} ({p['type']})" for p in explicit_pos}
        typed_bindings = [
            {"param": f"arg{p['index']}", "mode": "positional", "value_type": str(p["type"] or "expr")}
            for p in explicit_pos
        ]
        for k, v in explicit_kw.items():
            fallback_bindings[k] = f"{v['expr']} ({v['type']})"
            typed_bindings.append({"param": k, "mode": "keyword", "value_type": str(v["type"] or "expr")})
        return {
            "signature_resolution": "unresolved",
            "param_bindings": fallback_bindings,
            "typed_bindings": typed_bindings,
            "omitted_default_names": [],
            "explicit_positional": explicit_pos,
            "explicit_keywords": explicit_kw,
            "star_kwargs": star_kwargs,
            "omitted_defaults": {},
        }

    sig = prod_defs[0]
    resolution = "resolved" if len(prod_defs) == 1 else "ambiguous"
    if star_args or any(sk["resolution"] != "resolved" for sk in star_kwargs):
        resolution = "ambiguous"

    pos_params = sig.get("pos_params") or []
    bound_names: set[str] = set()
    param_bindings: dict[str, str] = {}
    typed_bindings: list[dict[str, Any]] = []
    for idx, pos_item in enumerate(explicit_pos):
        if idx < len(pos_params):
            pname = pos_params[idx]
            bound_names.add(pname)
            param_bindings[pname] = f"{pos_item['expr']} ({pos_item['type']})"
            typed_bindings.append({"param": pname, "mode": "positional", "value_type": str(pos_item["type"] or "expr")})
    for k, v in explicit_kw.items():
        bound_names.add(k)
        param_bindings[k] = f"{v['expr']} ({v['type']})"
        typed_bindings.append({"param": k, "mode": "keyword", "value_type": str(v["type"] or "expr")})
    for sk in star_kwargs:
        for uk in sk["unpacked_keys"]:
            bound_names.add(uk)
            param_bindings[uk] = f"via **{sk['expr']}"
            typed_bindings.append({"param": uk, "mode": "star_kwargs", "value_type": "unpacked"})

    omitted_defaults = {
        k: dval for k, dval in (sig.get("defaults") or {}).items() if k not in bound_names
    }
    return {
        "signature_resolution": resolution,
        "matched_prod_def": f"{sig['rel_path']}::{sig['qual_name']}:{sig['lineno']}",
        "alternatives": [f"{s['rel_path']}::{s['qual_name']}:{s['lineno']}" for s in prod_defs[1:4]],
        "param_bindings": param_bindings,
        "typed_bindings": typed_bindings,
        "omitted_default_names": sorted(omitted_defaults.keys()),
        "explicit_positional": explicit_pos,
        "explicit_keywords": explicit_kw,
        "star_kwargs": star_kwargs,
        "omitted_defaults": omitted_defaults,
    }


def _deep_inspect_test_method(
    index: RepoSourceIndex,
    clues: TaskClues,
    t_meta: dict[str, Any],
    tree: ast.Module,
    file_lines_cache: dict[str, list[str]],
    matched_prod_defs: dict[str, list[dict[str, Any]]],
    entry_paths: list[str],
    base_score: float,
) -> CandidateEvidenceGroup:
    rel_path = t_meta["rel_path"]
    tid = t_meta["test_id"]
    fn_node, cls_node = _find_ast_test_node(tree, t_meta["qual_name"])
    group = CandidateEvidenceGroup(
        test_id=tid,
        rel_path=rel_path,
        qual_name=t_meta["qual_name"],
        lineno=t_meta["lineno"],
        end_lineno=t_meta["end_lineno"],
        decorator_start_line=t_meta["decorator_start_line"],
        entry_paths=entry_paths,
        score=base_score,
        matched_categories=[],
        matched_sub_requirements=[],
    )
    if fn_node is None:
        return group

    default_task_span = (
        clues.explicit_symbols[0]["span"]
        if clues.explicit_symbols
        else (clues.boundary_predicates[0]["span"] if clues.boundary_predicates else {"line_start": 1, "line_end": 1, "quote": ""})
    )
    test_span = _make_verified_span(
        index, file_lines_cache, rel_path, t_meta["decorator_start_line"], t_meta["end_lineno"], role="test_definition"
    )
    if test_span is None:
        return group

    param_table, param_capped = _extract_parametrize_bindings(fn_node)
    limitations_base = ["enumerated_values_capped_at_16"] if param_capped else []

    # 1. Build lexical variable provenance + local callback functions + mock interceptions
    var_env: dict[str, dict[str, Any]] = {}
    local_callbacks: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    mocked_targets: list[tuple[str, int]] = []

    for pname, p_rows in param_table.items():
        if p_rows:
            nested_in_param: list[tuple[ast.Call, int]] = []
            for r in p_rows:
                for sub in ast.walk(r["node"]):
                    if isinstance(sub, ast.Call):
                        nested_in_param.append((sub, getattr(sub, "lineno", fn_node.lineno)))
            var_env[pname] = {
                "lineno": p_rows[0].get("dec_lineno", p_rows[0]["lineno"]),
                "end_lineno": p_rows[0].get("dec_end_lineno", p_rows[0]["lineno"]),
                "props": p_rows[0]["props"],
                "all_param_rows": p_rows,
                "nested_call_nodes": nested_in_param,
                "nested_calls": [
                    f"{dotted_expr(c.func)}({safe_unparse(c, 50)})@L{ln}" for c, ln in nested_in_param[:6]
                ],
                "ambiguous": False,
                "producer_calls": [],
            }

    for st in fn_node.body:
        if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
            local_callbacks[st.name] = st
        elif isinstance(st, ast.Assign):
            val = st.value
            val_calls = [
                dotted_expr(c.func).rsplit(".", 1)[-1]
                for c in ast.walk(val)
                if isinstance(c, ast.Call) and dotted_expr(c.func)
            ]
            # Detect `conn._bare_run = MagicMock()`
            if any(c in {"Mock", "MagicMock", "AsyncMock"} for c in val_calls):
                for tgt in st.targets:
                    td = dotted_expr(tgt)
                    if td:
                        mocked_targets.append((td, st.lineno))
            nested_nodes = [(c, getattr(c, "lineno", st.lineno)) for c in ast.walk(val) if isinstance(c, ast.Call)]
            props = _analyze_literal_node(val)
            # Propagate wrapped input variable (`buf = StringIO(data)`)
            upstream_vars = [n.id for n in ast.walk(val) if isinstance(n, ast.Name) and n.id in var_env]
            for tgt in st.targets:
                if isinstance(tgt, ast.Name):
                    if tgt.id in var_env and var_env[tgt.id].get("from_body"):
                        # Overwritten in top-level sequential flow: update latest binding
                        pass
                    var_env[tgt.id] = {
                        "lineno": st.lineno,
                        "props": props,
                        "upstream_vars": upstream_vars,
                        "nested_call_nodes": nested_nodes,
                        "nested_calls": [f"{dotted_expr(c.func)}@L{ln}" for c, ln in nested_nodes[:6]],
                        "producer_calls": val_calls,
                        "ambiguous": False,
                        "from_body": True,
                    }
        elif isinstance(st, (ast.If, ast.For, ast.While, ast.With)):
            # Branch writes never overwrite unconditional values; mark newly branched names ambiguous
            for sub in ast.walk(st):
                if isinstance(sub, ast.Assign):
                    for tgt in sub.targets:
                        if isinstance(tgt, ast.Name) and tgt.id not in var_env:
                            var_env[tgt.id] = {
                                "lineno": sub.lineno,
                                "props": {"syntactic_type": "branch_dependent"},
                                "upstream_vars": [],
                                "nested_call_nodes": [],
                                "nested_calls": [],
                                "producer_calls": [],
                                "ambiguous": True,
                            }
                elif isinstance(sub, ast.Call):
                    cd = dotted_expr(sub.func)
                    if cd.endswith(("monkeypatch.setattr", "patch", "patch.object")) and len(sub.args) >= 2:
                        mocked_targets.append((f"{safe_unparse(sub.args[0], 30)}.{safe_unparse(sub.args[1], 30)}", sub.lineno))

    if mocked_targets:
        for sym_item in clues.explicit_symbols:
            s_leaf = sym_item["symbol"].rsplit(".", 1)[-1]
            for m_tgt, m_ln in mocked_targets:
                if s_leaf and len(s_leaf) >= 4 and s_leaf in m_tgt:
                    group.mock_interception_warning = f"L{m_ln} 处 `{m_tgt}` 已被 Mock/monkeypatch 替身拦截"
                    group.mock_interception_line = m_ln

    # ---------------- Category 01: Per-callsite argument & container binding ----------------
    target_leaves_low = set(matched_prod_defs.keys()) | {
        x["symbol"].rsplit(".", 1)[-1].lower() for x in clues.explicit_symbols if len(x["symbol"]) >= 3
    }
    kwarg_clue_names = {x["param"] for x in clues.explicit_kwargs}
    tf_helpers = (index.test_files.get(rel_path) or {}).get("helpers") or {}

    all_calls_in_method: list[ast.Call] = []
    # Include calls in @parametrize tables AND method body in source order!
    for dec in fn_node.decorator_list:
        for sub in ast.walk(dec):
            if isinstance(sub, ast.Call):
                all_calls_in_method.append(sub)
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            all_calls_in_method.append(sub)
    all_calls_in_method.sort(key=lambda c: (getattr(c, "lineno", fn_node.lineno), getattr(c, "col_offset", 0)))

    vars_flowing_into_calls: dict[str, list[tuple[str, int]]] = defaultdict(list)
    for c in all_calls_in_method:
        cd = dotted_expr(c.func)
        leaf = cd.rsplit(".", 1)[-1]
        if not leaf:
            continue
        # Record variable dataflow into non-assertion/non-guard operations (including 1-hop wrapper like StringIO(data) -> read_csv)
        if leaf not in NON_DATA_SINK_LEAVES and not leaf.startswith("assert"):
            for arg_node in [*c.args, *(kw.value for kw in c.keywords)]:
                for nm_node in ast.walk(arg_node):
                    if isinstance(nm_node, ast.Name) and nm_node.id in var_env:
                        vars_flowing_into_calls[nm_node.id].append((cd or leaf, getattr(c, "lineno", fn_node.lineno)))
                        for up in var_env[nm_node.id].get("upstream_vars") or []:
                            vars_flowing_into_calls[up].append((f"{nm_node.id} -> {cd or leaf}", getattr(c, "lineno", fn_node.lineno)))

        leaf_low = leaf.lower()
        call_kws = {kw.arg for kw in c.keywords if kw.arg}
        has_float_int_arg = any(
            isinstance(a, ast.Constant) and isinstance(a.value, float) and a.value.is_integer()
            for a in [*c.args, *(kw.value for kw in c.keywords)]
        )
        is_target_call = (
            leaf_low in target_leaves_low
            or bool(call_kws & kwarg_clue_names)
            or (has_float_int_arg and any(p["predicate_id"] == "NUMERIC_TYPE_OR_SCALAR_VALIDATION" for p in clues.boundary_predicates))
        )

        # Also check 1-hop helper forwarding (e.g. test calls `create_figure()` which calls `fill_between(hatch='//')`)
        h_rec = tf_helpers.get(leaf) or (tf_helpers.get(f"{t_meta['class_name']}.{leaf}") if t_meta["class_name"] else None)
        if h_rec and not is_target_call:
            h_leaves_low = {x.lower() for x in (h_rec.get("called_leaves") or [])}
            h_kws = {k for k, _, _ in (h_rec.get("kw_pairs") or [])}
            if (h_leaves_low & target_leaves_low) or (h_kws & kwarg_clue_names) or any(
                k.lower() in clues.keywords[:12] for k in h_kws
            ):
                h_span = _make_verified_span(
                    index, file_lines_cache, h_rec["rel_path"], h_rec["lineno"], h_rec["end_lineno"], role="helper_definition"
                )
                call_span = _make_verified_span(
                    index, file_lines_cache, rel_path, getattr(c, "lineno", fn_node.lineno), getattr(c, "end_lineno", fn_node.lineno), role="callsite"
                )
                fact = _make_fact(
                    category="01_CALL_ARGS",
                    task_span=default_task_span,
                    test_id=tid,
                    source_spans=[call_span, h_span],
                    relation={
                        "callee": cd or leaf,
                        "call_line": getattr(c, "lineno", fn_node.lineno),
                        "helper_forwarding": f"{h_rec['qual_name']} (L{h_rec['lineno']}-{h_rec['end_lineno']})",
                        "helper_qual_name": h_rec["qual_name"],
                        "helper_param_names": sorted({k for k, _, _ in (h_rec.get("kw_pairs") or [])})[:6],
                        "helper_internal_kwargs": [f"{k}={v}@L{ln}" for k, v, ln in (h_rec.get("kw_pairs") or [])[:6]],
                        "required_ref_roles": ["callsite", "helper_definition"],
                    },
                    resolution="resolved",
                    limitations=limitations_base,
                )
                if fact:
                    group.facts.append(fact)
                continue

        if not is_target_call:
            continue

        pdefs = matched_prod_defs.get(leaf_low) or index.prod_by_leaf_lower.get(leaf_low) or []
        bind = _bind_call_to_signature(c, pdefs, var_env)
        spans: list[dict[str, Any] | None] = [
            _make_verified_span(
                index, file_lines_cache, rel_path, getattr(c, "lineno", fn_node.lineno), getattr(c, "end_lineno", fn_node.lineno), role="callsite"
            )
        ]
        if pdefs:
            pd0 = pdefs[0]
            spans.append(
                _make_verified_span(
                    index, file_lines_cache, pd0["rel_path"], pd0["lineno"], min(pd0["end_lineno"], pd0["lineno"] + 25), role="prod_signature"
                )
            )
        fact = _make_fact(
            category="01_CALL_ARGS",
            task_span=default_task_span,
            test_id=tid,
            source_spans=spans,
            relation={
                "callee": cd or leaf,
                "call_line": getattr(c, "lineno", fn_node.lineno),
                "param_bindings": bind["param_bindings"],
                "typed_bindings": bind["typed_bindings"][:8],
                "omitted_defaults": dict(list(bind["omitted_defaults"].items())[:6]),
                "omitted_default_names": bind["omitted_default_names"][:6],
                "star_kwargs": bind["star_kwargs"],
                "has_star_kwargs": bool(bind["star_kwargs"]),
                "has_float_for_integral_literal": has_float_int_arg,
                "mock_intercepted": group.mock_interception_warning is not None,
                "required_ref_roles": ["callsite", "prod_signature"] if pdefs else ["callsite"],
            },
            resolution=bind["signature_resolution"] if pdefs else "resolved",
            alternatives=bind.get("alternatives") or [],
            limitations=limitations_base,
        )
        if fact:
            group.facts.append(fact)

    # ---------------- Category 03: Deterministic Boundary Input Predicates ----------------
    active_pred_ids = {p["predicate_id"]: p for p in clues.boundary_predicates}
    for vname, vinfo in var_env.items():
        flows = vars_flowing_into_calls.get(vname) or []
        rows_to_check = vinfo.get("all_param_rows") or [{"lineno": vinfo["lineno"], "props": vinfo["props"]}]
        matched_rows: list[str] = []
        non_matched_rows: list[str] = []
        triggered_pred: dict[str, Any] | None = None

        for r in rows_to_check:
            pr = r["props"]
            ln = r["lineno"]
            is_payload_line = (
                pr.get("is_single_line_no_trailing_newline")
                and (
                    any(k in callee.lower() for callee, _ in flows for k in ("stringio", "bytesio", "write_text", "write_bytes"))
                    or any(ch in pr.get("preview", "") for ch in (",", ";", "\t", " "))
                )
            )
            if "SINGLE_LINE_NO_TRAILING_NEWLINE" in active_pred_ids and pr.get("syntactic_type") in {"str", "bytes"}:
                if is_payload_line:
                    triggered_pred = active_pred_ids["SINGLE_LINE_NO_TRAILING_NEWLINE"]
                    matched_rows.append(f"L{ln} {pr.get('preview')} (1行, 末尾无换行)")
                elif pr.get("line_count", 0) >= 2 or pr.get("endswith_newline"):
                    non_matched_rows.append(f"L{ln} ({pr.get('line_count')}行, endswith_nl={pr.get('endswith_newline')})")
            if "DUPLICATE_OR_MANGLED_KEYS" in active_pred_ids or pr.get("has_duplicate_csv_tokens") or pr.get("has_mangled_dup_key"):
                is_output_var = vname.lower().startswith(OUTPUT_EXPECTATION_VAR_PREFIXES) and not flows
                if (pr.get("has_duplicate_csv_tokens") or pr.get("has_mangled_dup_key")) and not is_output_var:
                    triggered_pred = triggered_pred or active_pred_ids.get("DUPLICATE_OR_MANGLED_KEYS") or {"predicate_id": "DUPLICATE_OR_MANGLED_KEYS", "span": default_task_span}
                    matched_rows.append(f"L{ln} 重复列/键特征 ({pr.get('preview') or pr.get('static_keys')})")
            if "NUMERIC_TYPE_OR_SCALAR_VALIDATION" in active_pred_ids and pr.get("is_float_with_integral_value"):
                triggered_pred = active_pred_ids["NUMERIC_TYPE_OR_SCALAR_VALIDATION"]
                matched_rows.append(f"L{ln} 浮点科学计数法字面量 {pr.get('repr')} (语法类型为 float)")
            if "EMPTY_OR_ZERO_LENGTH" in active_pred_ids and pr.get("is_empty"):
                triggered_pred = active_pred_ids["EMPTY_OR_ZERO_LENGTH"]
                matched_rows.append(f"L{ln} 空输入 ({pr.get('syntactic_type')})")
            if "REGEX_WHITESPACE_OR_URL_ESCAPE" in active_pred_ids and (
                pr.get("has_regex_whitespace_escape") or pr.get("has_percent_escape")
            ):
                triggered_pred = active_pred_ids["REGEX_WHITESPACE_OR_URL_ESCAPE"]
                matched_rows.append(f"L{ln} 转义特征字面量 {pr.get('preview')}")
            if "QUOTED_OR_MULTILINE_NEWLINE" in active_pred_ids and pr.get("has_quoted_multiline"):
                triggered_pred = active_pred_ids["QUOTED_OR_MULTILINE_NEWLINE"]
                matched_rows.append(f"L{ln} 引号内多行换行输入 {pr.get('preview')}")

        if matched_rows and triggered_pred is not None:
            v_span = _make_verified_span(
                index, file_lines_cache, rel_path, vinfo["lineno"], vinfo.get("end_lineno", vinfo["lineno"]), role="boundary_input"
            )
            flow_desc = [f"L{ln} {callee}" for callee, ln in flows[:4]] if flows else ["未发现流入受测调用（仅局部常量）"]
            fact = _make_fact(
                category="03_BOUNDARY_INPUT",
                task_span=triggered_pred["span"],
                test_id=tid,
                source_spans=[v_span, test_span],
                relation={
                    "variable": vname,
                    "predicate": triggered_pred["predicate_id"],
                    "match": True if not non_matched_rows else "unknown",
                    "satisfying_inputs": matched_rows[:6],
                    "non_satisfying_inputs": non_matched_rows[:4],
                    "dataflow_to_calls": flow_desc,
                    "actually_flows_to_call": bool(flows),
                    "required_ref_roles": ["boundary_input"],
                },
                resolution="resolved" if flows else "ambiguous",
                limitations=limitations_base,
            )
            if fact:
                group.facts.append(fact)

    # ---------------- Category 04: Bypass, Fixture & Environment Guards ----------------
    all_decs = [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
    checked_fixtures: set[str] = set()

    for dec in all_decs:
        dec_target = dec.func if isinstance(dec, ast.Call) else dec
        dec_name = dotted_expr(dec_target).rsplit(".", 1)[-1]
        if not dec_name or dec_name == "parametrize":
            continue
        dec_span = _make_verified_span(
            index, file_lines_cache, rel_path, getattr(dec, "lineno", fn_node.lineno), getattr(dec, "end_lineno", fn_node.lineno), role="decorator"
        )

        # Direct skip/xfail/backend/image_comparison decorator
        if dec_name in {"skip", "skipif", "xfail", "skipIf", "skipUnless", "skipUnlessDBFeature", "backend"} or "image_comparison" in dec_name:
            cond_txt = safe_unparse(dec.args[0], 110) if isinstance(dec, ast.Call) and dec.args else safe_unparse(dec, 110)
            g_kind = (
                "xfail" if dec_name == "xfail"
                else ("backend" if dec_name == "backend"
                      else ("visual_comparison" if "image_comparison" in dec_name else "skip"))
            )
            g_dir = (
                "unconditional_skip" if dec_name == "skip"
                else ("skip_unless" if dec_name in {"skipUnless", "skipUnlessDBFeature"}
                      else ("xfail" if dec_name == "xfail"
                            else ("skip_if" if dec_name in {"skipif", "skipIf"} else "env_constraint")))
            )
            g_dim = (
                "db_feature" if dec_name == "skipUnlessDBFeature"
                else ("visual_comparison" if "image_comparison" in dec_name
                      else ("backend" if dec_name == "backend" else "decorator_guard"))
            )
            fact = _make_fact(
                category="04_BYPASS_ENV_GUARD",
                task_span=clues.backends_and_guards[0]["span"] if clues.backends_and_guards else default_task_span,
                test_id=tid,
                source_spans=[dec_span],
                relation={
                    "guard_source": f"@{dec_name}",
                    "guard_condition": cond_txt,
                    "guard_kind": g_kind,
                    "guard_direction": g_dir,
                    "guard_dimension": g_dim,
                    "associated_fixtures": list(t_meta["arg_names"][:6]),
                    "required_ref_roles": ["decorator"],
                },
                resolution="resolved",
            )
            if fact:
                group.facts.append(fact)
            continue

        # Direct `@pytest.mark.usefixtures("...")`
        if dec_name == "usefixtures" and isinstance(dec, ast.Call):
            for a in dec.args:
                if isinstance(a, ast.Constant) and isinstance(a.value, str):
                    checked_fixtures.add(a.value)
            continue

        # Module-level or imported decorator alias (e.g. `@skip_pyarrow`)
        ma_res, ma_list = index.resolve_mark_alias(rel_path, dec_name)
        if ma_list:
            ma0 = ma_list[0]
            ma_span = _make_verified_span(index, file_lines_cache, ma0["rel_path"], ma0["lineno"], ma0["end_lineno"], role="mark_alias")
            ufx_list = list(ma0.get("usefixtures") or [])
            for ufx in ufx_list:
                checked_fixtures.add(ufx)
                fx_res, fx_defs = index.resolve_fixture_for_test_file(rel_path, ufx)
                if fx_defs:
                    fx0 = fx_defs[0]
                    fx_span = _make_verified_span(index, file_lines_cache, fx0["rel_path"], fx0["lineno"], fx0["end_lineno"], role="fixture_guard")
                    comb_res = "resolved" if (ma_res == "resolved" and fx_res == "resolved") else "ambiguous"
                    alts = [f"{d['rel_path']}:{d['lineno']}" for d in fx_defs[1:4]]
                    fx_guards = fx0.get("guards") or []
                    fx_g_kinds = {g.get("guard_kind") for g in fx_guards}
                    g_kind = "fixture_xfail" if "xfail" in fx_g_kinds else ("fixture_skip" if "skip" in fx_g_kinds else "fixture_guard")
                    g_dir = "xfail" if g_kind == "fixture_xfail" else ("skip_if" if g_kind == "fixture_skip" else "env_constraint")
                    fact = _make_fact(
                        category="04_BYPASS_ENV_GUARD",
                        task_span=clues.backends_and_guards[0]["span"] if clues.backends_and_guards else default_task_span,
                        test_id=tid,
                        source_spans=[dec_span, ma_span, fx_span],
                        relation={
                            "decorator": f"@{dec_name} (L{getattr(dec, 'lineno', fn_node.lineno)})",
                            "mark_alias": f"{ma0['rel_path']}:L{ma0['lineno']} `{ma0['expr']}`",
                            "fixture_definition": f"{fx0['rel_path']}:L{fx0['lineno']}-{fx0['end_lineno']} `{ufx}`",
                            "requested_fixtures": fx0.get("requested_fixtures") or [],
                            "fixture_guards": fx_guards,
                            "guard_kind": g_kind,
                            "guard_direction": g_dir,
                            "guard_dimension": "fixture_env_guard",
                            "required_ref_roles": ["decorator", "mark_alias", "fixture_guard"],
                        },
                        resolution=comb_res,
                        alternatives=alts,
                    )
                    if fact:
                        group.facts.append(fact)
            if not ufx_list:
                fact = _make_fact(
                    category="04_BYPASS_ENV_GUARD",
                    task_span=clues.backends_and_guards[0]["span"] if clues.backends_and_guards else default_task_span,
                    test_id=tid,
                    source_spans=[dec_span, ma_span],
                    relation={
                        "decorator": f"@{dec_name}",
                        "mark_alias": f"{ma0['rel_path']}:L{ma0['lineno']} `{ma0['expr']}`",
                        "guard_condition": ma0.get("condition") or ma0["expr"],
                        "guard_kind": "mark_alias_guard",
                        "guard_direction": "env_constraint",
                        "guard_dimension": "mark_alias",
                        "required_ref_roles": ["decorator", "mark_alias"],
                    },
                    resolution=ma_res,
                    alternatives=[f"{m['rel_path']}:{m['lineno']}" for m in ma_list[1:4]],
                )
                if fact:
                    group.facts.append(fact)

    # Also check fixture arguments & direct usefixtures that contain explicit skip/xfail guards (not mere optional dependency importorskip)
    for fx_arg in [*t_meta["direct_usefixtures"], *t_meta["arg_names"]]:
        if fx_arg in checked_fixtures:
            continue
        fx_res, fx_defs = index.resolve_fixture_for_test_file(rel_path, fx_arg)
        if fx_defs and any(
            any(g["guard_kind"] in {"skip", "xfail"} for g in (d.get("guards") or []))
            for d in fx_defs
        ):
            fx0 = fx_defs[0]
            fx_span = _make_verified_span(index, file_lines_cache, fx0["rel_path"], fx0["lineno"], fx0["end_lineno"], role="fixture_guard")
            fx_guards = fx0.get("guards") or []
            fx_g_kinds = {g.get("guard_kind") for g in fx_guards}
            g_kind = "fixture_xfail" if "xfail" in fx_g_kinds else ("fixture_skip" if "skip" in fx_g_kinds else "fixture_guard")
            g_dir = "xfail" if g_kind == "fixture_xfail" else ("skip_if" if g_kind == "fixture_skip" else "env_constraint")
            fact = _make_fact(
                category="04_BYPASS_ENV_GUARD",
                task_span=clues.backends_and_guards[0]["span"] if clues.backends_and_guards else default_task_span,
                test_id=tid,
                source_spans=[test_span, fx_span],
                relation={
                    "fixture_argument": fx_arg,
                    "fixture_definition": f"{fx0['rel_path']}:L{fx0['lineno']}-{fx0['end_lineno']}",
                    "fixture_guards": fx_guards,
                    "guard_kind": g_kind,
                    "guard_direction": g_dir,
                    "guard_dimension": "fixture_env_guard",
                    "required_ref_roles": ["test_definition", "fixture_guard"],
                },
                resolution=fx_res,
                alternatives=[f"{d['rel_path']}:{d['lineno']}" for d in fx_defs[1:4]],
            )
            if fact:
                group.facts.append(fact)

    # Check inline `pytest.importorskip` / `pytest.skip` inside test body
    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            leaf = dotted_expr(sub.func).rsplit(".", 1)[-1]
            if leaf in {"importorskip", "skip"} and sub.args:
                sp = _make_verified_span(index, file_lines_cache, rel_path, sub.lineno, sub.end_lineno or sub.lineno, role="inline_guard")
                fact = _make_fact(
                    category="04_BYPASS_ENV_GUARD",
                    task_span=clues.backends_and_guards[0]["span"] if clues.backends_and_guards else default_task_span,
                    test_id=tid,
                    source_spans=[sp],
                    relation={
                        "guard_source": f"inline `{dotted_expr(sub.func)}`",
                        "guard_condition": safe_unparse(sub, 110),
                        "guard_kind": "importorskip" if leaf == "importorskip" else "inline_skip",
                        "guard_direction": "skip_if" if leaf == "importorskip" else "unconditional_skip",
                        "guard_dimension": "optional_dependency" if leaf == "importorskip" else "inline_guard",
                        "required_ref_roles": ["inline_guard"],
                    },
                    resolution="resolved",
                )
                if fact:
                    group.facts.append(fact)

    # ---------------- Category 02: Result & Assertion Backward Dataflow ----------------
    assertion_records: list[dict[str, Any]] = []
    extra_spans_02: list[dict[str, Any] | None] = []

    def classify_assertion_expr(expr_txt: str, extra_Helper_ordered: bool = False) -> str:
        low = expr_txt.lower()
        if extra_Helper_ordered or any(k in low for k in ("operations[", "[0]", "[1]", "[2]", "assertlistequal", "assertsequenceequal")):
            return "ORDER_OR_INDEX_SENSITIVE"
        if any(k in low for k in ("dtype", "isinstance(", "type(", "precision", "check_dtype", "decimal")):
            return "TYPE_DTYPE_OR_PRECISION"
        if any(k in low for k in ("perf_counter", "monotonic", "elapsed", "time.time", "benchmark(")):
            return "TIMING_OR_PERFORMANCE_ONLY"
        if any(k in low for k in ("compare_figure", "image_comparison", "check_figures_equal")):
            return "VISUAL_BASELINE_COMPARISON"
        return "VALUE_OR_CONTENT_ASSERTION"

    for st in ast.walk(fn_node):
        if isinstance(st, ast.Assert):
            etxt = safe_unparse(st.test, 120)
            upstream_calls: list[str] = []
            for nm in ast.walk(st.test):
                if isinstance(nm, ast.Name) and nm.id in var_env:
                    for pc in var_env[nm.id].get("producer_calls") or []:
                        upstream_calls.append(f"{nm.id} <- {pc}@L{var_env[nm.id]['lineno']}")
            assertion_records.append({
                "lineno": st.lineno,
                "dimension": classify_assertion_expr(etxt),
                "assert_kind": "assert",
                "traces_to_call": bool(upstream_calls),
                "exception_types": [],
                "expr": etxt,
                "upstream_calls": upstream_calls[:4],
            })
        elif isinstance(st, ast.With):
            for item in st.items:
                if isinstance(item.context_expr, ast.Call):
                    cd = dotted_expr(item.context_expr.func)
                    leaf = cd.rsplit(".", 1)[-1]
                    if leaf in {"raises", "warns", "assertRaises", "assertWarns", "deprecated_call"}:
                        body_calls = [
                            f"{dotted_expr(bc.func)}@L{bc.lineno}"
                            for bc in ast.walk(ast.Module(body=st.body, type_ignores=[]))
                            if isinstance(bc, ast.Call) and dotted_expr(bc.func)
                        ]
                        exc_types: list[str] = []
                        if item.context_expr.args:
                            a0 = item.context_expr.args[0]
                            a0_nodes = list(a0.elts) if isinstance(a0, (ast.Tuple, ast.List)) else [a0]
                            for en in a0_nodes:
                                ed = dotted_expr(en)
                                if ed and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", ed):
                                    exc_types.append(ed.rsplit(".", 1)[-1])
                        assertion_records.append({
                            "lineno": st.lineno,
                            "dimension": "EXCEPTION_OR_WARNING_SCOPE",
                            "assert_kind": "raises_or_warns",
                            "traces_to_call": bool(body_calls),
                            "exception_types": sorted(set(exc_types))[:4],
                            "expr": safe_unparse(item.context_expr, 100),
                            "covered_calls": body_calls[:5],
                        })
        elif isinstance(st, ast.Call):
            cd = dotted_expr(st.func)
            leaf = cd.rsplit(".", 1)[-1]
            # 1-hop assertion helper expansion (e.g. `self.assertOperationTypes(...)` or `compare_figure(...)`)
            h_rec = tf_helpers.get(leaf) or (tf_helpers.get(f"{t_meta['class_name']}.{leaf}") if t_meta["class_name"] else None)
            if h_rec and h_rec.get("has_assert"):
                extra_spans_02.append(
                    _make_verified_span(index, file_lines_cache, h_rec["rel_path"], h_rec["lineno"], h_rec["end_lineno"], role="assertion_helper")
                )
                assertion_records.append({
                    "lineno": st.lineno,
                    "dimension": classify_assertion_expr(safe_unparse(st, 110), extra_Helper_ordered=bool(h_rec.get("ordered_list_assert"))),
                    "assert_kind": "helper_assert",
                    "traces_to_call": True,
                    "exception_types": [],
                    "expr": safe_unparse(st, 110),
                    "expanded_helper": f"{h_rec['qual_name']} (L{h_rec['lineno']}-{h_rec['end_lineno']})",
                })
            elif leaf.startswith("assert") or leaf in {"compare_figure", "check_figures_equal"}:
                assertion_records.append({
                    "lineno": st.lineno,
                    "dimension": classify_assertion_expr(safe_unparse(st, 110)),
                    "assert_kind": "assert_call",
                    "traces_to_call": False,
                    "exception_types": [],
                    "expr": safe_unparse(st, 110),
                })
            # Check if a local callback function is passed into this call (e.g. `_openfunc=callback` or `benchmark(run)`)
            for arg_n in [*st.args, *(kw.value for kw in st.keywords)]:
                if isinstance(arg_n, ast.Name) and arg_n.id in local_callbacks:
                    cb = local_callbacks[arg_n.id]
                    cb_asserts = [
                        safe_unparse(sub.test if isinstance(sub, ast.Assert) else sub, 95)
                        for sub in ast.walk(cb)
                        if isinstance(sub, ast.Assert)
                        or (isinstance(sub, ast.Call) and dotted_expr(sub.func).rsplit(".", 1)[-1].startswith("assert"))
                    ]
                    cb_calls = [
                        dotted_expr(sub.func).rsplit(".", 1)[-1]
                        for sub in ast.walk(cb)
                        if isinstance(sub, ast.Call) and dotted_expr(sub.func)
                    ]
                    assertion_records.append({
                        "lineno": cb.lineno,
                        "dimension": "CALLBACK_OUTPUT_ASSERTION" if cb_asserts else "CALLBACK_NO_ASSERTION_STUB",
                        "assert_kind": "callback",
                        "traces_to_call": bool(cb_calls),
                        "exception_types": [],
                        "callback_passed_to": f"{cd or leaf}@L{st.lineno}",
                        "callback_name": cb.name,
                        "callback_calls": cb_calls[:6],
                        "callback_assertions": cb_asserts[:4],
                    })

    if assertion_records:
        first_ln = min(r["lineno"] for r in assertion_records)
        last_ln = max(r["lineno"] for r in assertion_records)
        a_span = _make_verified_span(index, file_lines_cache, rel_path, first_ln, max(first_ln, min(last_ln, t_meta["end_lineno"])), role="assertions")
        has_helper_assert = any(r.get("assert_kind") == "helper_assert" for r in assertion_records)
        fact = _make_fact(
            category="02_RESULT_ASSERTION",
            task_span=clues.result_dimensions[0]["span"] if clues.result_dimensions else default_task_span,
            test_id=tid,
            source_spans=[a_span, *extra_spans_02[:2]],
            relation={
                "observed_dimensions": sorted({r["dimension"] for r in assertion_records}),
                "assert_kinds": sorted({str(r.get("assert_kind") or "assert") for r in assertion_records}),
                "exception_types": sorted({et for r in assertion_records for et in (r.get("exception_types") or [])})[:6],
                "traces_to_call": any(bool(r.get("traces_to_call")) for r in assertion_records),
                "required_ref_roles": ["assertions", "assertion_helper"] if has_helper_assert else ["assertions"],
                "assertions": assertion_records[:6],
            },
            resolution="resolved",
        )
        if fact:
            group.facts.append(fact)

    # Compute final evidence-coupled score boost (Section 6.2 Rule 6 & Section 6.3 coupling rule)
    cats = sorted({f.category for f in group.facts})
    group.matched_categories = cats

    # Couple categories: 2+ distinct verified fact categories (or flowing boundary input + target call/guard) earn strong priority
    has_flowing_boundary = any(
        f.category == "03_BOUNDARY_INPUT" and f.relation.get("actually_flows_to_call")
        for f in group.facts
    )
    has_guard = "04_BYPASS_ENV_GUARD" in cats
    has_call = "01_CALL_ARGS" in cats
    has_assert = "02_RESULT_ASSERTION" in cats
    only_timing = all(
        d in {"TIMING_OR_PERFORMANCE_ONLY", "CALLBACK_NO_ASSERTION_STUB"}
        for f in group.facts if f.category == "02_RESULT_ASSERTION"
        for d in (f.relation.get("observed_dimensions") or [])
    ) and any(f.category == "02_RESULT_ASSERTION" for f in group.facts)

    bonus = 0.0
    if has_flowing_boundary:
        bonus += 6.5
    elif "path_b_boundary_literal" in entry_paths:
        # Stage-1 lexical/constant pre-filter saw a literal, but deep AST proved it does NOT flow as boundary input
        bonus -= 8.5
    if has_guard and clues.backends_and_guards:
        bonus += 4.5
    elif "path_b_env_guard" in entry_paths and not has_guard:
        bonus -= 5.0
    if has_call:
        bonus += 3.0
    if has_assert and not only_timing:
        bonus += 2.0
    if len(cats) >= 2:
        bonus += 3.5
    if len(cats) >= 3:
        bonus += 2.5
    if group.mock_interception_warning:
        bonus -= 4.0
    if only_timing and not any("perf" in k or "speed" in k or "benchmark" in k for k in clues.keywords[:10]):
        bonus -= 3.5

    group.score = round(base_score + bonus, 3)

    # Sub-requirement matching
    t_blob = f"{tid} {' '.join(t_meta['called_leaves'])} {' '.join(t_meta['str_samples'])}".lower()
    for sr in clues.sub_requirements:
        sr_toks = [w for w in re.findall(r"[a-z0-9_]{4,}", sr["text"].lower()) if w in set(clues.keywords)]
        if sr_toks and any(w in t_blob for w in sr_toks[:4]):
            group.matched_sub_requirements.append(sr["text"][:80])

    return group


def _attach_contrastive_siblings(groups: list[CandidateEvidenceGroup]) -> None:
    """Pair top candidate groups with a same-file/same-API contrastive sibling differing in static behavior."""
    by_file: dict[str, list[CandidateEvidenceGroup]] = defaultdict(list)
    for g in groups:
        by_file[g.rel_path].append(g)

    def group_callees(grp: CandidateEvidenceGroup) -> set[str]:
        return {
            str(f.relation.get("callee", "")).rsplit(".", 1)[-1].lower()
            for f in grp.facts
            if f.category == "01_CALL_ARGS" and f.relation.get("callee")
        }

    for g in groups[:16]:
        sibs = [s for s in by_file[g.rel_path] if s.test_id != g.test_id]
        if not sibs:
            continue
        g_callees = group_callees(g)
        # Prioritize siblings sharing at least one target callee with g
        sibs.sort(key=lambda s: (0 if (g_callees and (g_callees & group_callees(s))) else 1, -s.score, s.test_id))
        g_dims = {
            d for f in g.facts if f.category == "02_RESULT_ASSERTION"
            for d in (f.relation.get("observed_dimensions") or [])
        }
        g_has_boundary = any(f.category == "03_BOUNDARY_INPUT" for f in g.facts)

        best_contrast: dict[str, Any] | None = None
        for s in sibs:
            if s.mock_interception_warning and not g.mock_interception_warning:
                best_contrast = {
                    "sibling_test_id": s.test_id,
                    "lines": f"{s.decorator_start_line}-{s.end_lineno}",
                    "difference": s.mock_interception_warning,
                    "contrast_kind": "mock_vs_unmocked",
                }
                break
            s_dims = {
                d for f in s.facts if f.category == "02_RESULT_ASSERTION"
                for d in (f.relation.get("observed_dimensions") or [])
            }
            s_has_boundary = any(f.category == "03_BOUNDARY_INPUT" for f in s.facts)
            if g_has_boundary and not s_has_boundary:
                best_contrast = {
                    "sibling_test_id": s.test_id,
                    "lines": f"{s.decorator_start_line}-{s.end_lineno}",
                    "difference": "同文件调用相近入口，但输入字面量不满足该边界条件",
                    "contrast_kind": "boundary_vs_non_boundary",
                }
                break
            if g_dims and s_dims and g_dims != s_dims:
                best_contrast = {
                    "sibling_test_id": s.test_id,
                    "lines": f"{s.decorator_start_line}-{s.end_lineno}",
                    "difference": f"观察维度不同：该兄弟方法断言 {sorted(s_dims)}，而当前候选断言 {sorted(g_dims)}",
                    "contrast_kind": "assertion_dimension_diff",
                }
                break
        g.contrastive_sibling = best_contrast


def extract_task_evidence(
    *,
    task_id: str,
    task_markdown: str,
    index: RepoSourceIndex,
    canonical_p0: list[str] | None = None,
    max_deep_candidates: int = MAX_DEEP_CANDIDATES,
    clues_override: TaskClues | None = None,
) -> TaskEvidenceBundle:
    """Zero-oracle forward static evidence extraction from public `task.md` + `RepoSourceIndex` (+ optional Stage-2 `P0`)."""
    clues = clues_override if clues_override is not None else extract_task_clues(task_markdown)
    ranked_pool, matched_prod_defs = _discover_dual_path_candidates(index, clues, canonical_p0=canonical_p0)

    # Select top candidates + up to 2 same-file siblings of top-12 candidates for contrastive pairing
    selected_for_deep: dict[str, tuple[float, list[str]]] = {}
    for tid, sc, epaths in ranked_pool[:max_deep_candidates]:
        selected_for_deep[tid] = (sc, epaths)

    top_files = {tid.split("::", 1)[0] for tid, _, _ in ranked_pool[:12]}
    for t in index.all_tests:
        if len(selected_for_deep) >= max_deep_candidates + 24:
            break
        if t["rel_path"] in top_files and t["test_id"] not in selected_for_deep:
            selected_for_deep[t["test_id"]] = (1.0, ["contrastive_sibling_probe"])

    # Parse AST once per distinct candidate test file
    ast_by_file: dict[str, ast.Module] = {}
    file_lines_cache: dict[str, list[str]] = {}
    for tid in selected_for_deep:
        rel = tid.split("::", 1)[0]
        if rel in ast_by_file:
            continue
        fpath = index.repo_root / rel
        if not fpath.is_file():
            continue
        raw = fpath.read_bytes()
        if hashlib.sha256(raw).hexdigest() != index.file_hashes.get(rel):
            continue
        src = raw.decode("utf-8", errors="replace")
        file_lines_cache[rel] = src.splitlines()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast_by_file[rel] = ast.parse(src)
        except SyntaxError:
            continue

    groups: list[CandidateEvidenceGroup] = []
    for tid, (sc, epaths) in selected_for_deep.items():
        rel = tid.split("::", 1)[0]
        tree = ast_by_file.get(rel)
        t_meta = index.tests_by_id.get(tid)
        if tree is None or t_meta is None:
            continue
        grp = _deep_inspect_test_method(
            index, clues, t_meta, tree, file_lines_cache, matched_prod_defs, epaths, sc
        )
        if epaths != ["contrastive_sibling_probe"] or grp.facts:
            groups.append(grp)

    # Sort primarily by sub-requirement diversity + coupled score (Section 6.2 Rule 6)
    groups.sort(key=lambda g: (-g.score, g.test_id))
    _attach_contrastive_siblings(groups)

    # Re-order full candidate pool so deep-scored items lead consistently
    deep_order = [g.test_id for g in groups if g.entry_paths != ["contrastive_sibling_probe"]]
    deep_set = set(deep_order)
    rest_order = [tid for tid, _, _ in ranked_pool if tid not in deep_set]
    full_pool_ids = deep_order + rest_order

    diag = {
        "total_repo_tests": len(index.all_tests),
        "raw_dual_path_pool_size": len(ranked_pool),
        "deep_inspected_count": len(groups),
        "matched_prod_symbol_count": len(matched_prod_defs),
        "boundary_predicate_count": len(clues.boundary_predicates),
        "backend_guard_clue_count": len(clues.backends_and_guards),
        "fact_counts_by_category": {
            cat: sum(1 for g in groups for f in g.facts if f.category == cat)
            for cat in ("01_CALL_ARGS", "02_RESULT_ASSERTION", "03_BOUNDARY_INPUT", "04_BYPASS_ENV_GUARD")
        },
    }
    return TaskEvidenceBundle(
        task_id=task_id,
        tree_sha256=index.tree_sha256,
        analyzer_version=index.analyzer_version,
        clues=clues.to_dict(),
        candidate_pool_ids=full_pool_ids,
        groups=[g for g in groups if g.entry_paths != ["contrastive_sibling_probe"]],
        diagnostics=diag,
    )


def ensure_bundle_covers_candidates(
    *,
    bundle: TaskEvidenceBundle,
    task_markdown: str,
    index: RepoSourceIndex,
    candidate_ids: list[str] | tuple[str, ...],
    canonical_p0: list[str] | None = None,
) -> TaskEvidenceBundle:
    """On-demand `StaticFact` projection bridge for out-of-`D` Top-N candidates (e.g. `W6@8` / `W6@6`).

    Inspects only those IDs in `candidate_ids` that are present in `index.tests_by_id`
    but missing from `bundle.groups`, preserving every original `D` group and rank.
    Returns `bundle` unchanged when all requested IDs are already covered.
    """
    existing_ids = {g.test_id for g in bundle.groups}
    needed_ids = [
        cid
        for cid in dict.fromkeys(candidate_ids)
        if cid not in existing_ids and cid in index.tests_by_id
    ]
    if not needed_ids:
        return bundle

    clues = extract_task_clues(task_markdown)
    _, matched_prod_defs = _discover_dual_path_candidates(index, clues, canonical_p0=canonical_p0)

    ast_by_file: dict[str, ast.Module] = {}
    file_lines_cache: dict[str, list[str]] = {}
    extra_groups: list[CandidateEvidenceGroup] = []

    for cid in needed_ids:
        t_meta = index.tests_by_id[cid]
        rel = t_meta["rel_path"]
        if rel not in ast_by_file:
            fpath = index.repo_root / rel
            if not fpath.is_file():
                continue
            raw = fpath.read_bytes()
            if hashlib.sha256(raw).hexdigest() != index.file_hashes.get(rel):
                continue
            src = raw.decode("utf-8", errors="replace")
            file_lines_cache[rel] = src.splitlines()
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", SyntaxWarning)
                    ast_by_file[rel] = ast.parse(src)
            except SyntaxError:
                continue
        tree = ast_by_file.get(rel)
        if tree is None:
            continue
        grp = _deep_inspect_test_method(
            index,
            clues,
            t_meta,
            tree,
            file_lines_cache,
            matched_prod_defs,
            ["w6_out_of_d_projection"],
            0.0,
        )
        extra_groups.append(grp)

    if not extra_groups:
        return bundle

    merged_groups = [
        CandidateEvidenceGroup(**{**g.__dict__}) for g in bundle.groups
    ] + extra_groups
    _attach_contrastive_siblings(merged_groups)

    pool_seen = set(bundle.candidate_pool_ids)
    merged_pool_ids = list(bundle.candidate_pool_ids) + [
        g.test_id for g in extra_groups if g.test_id not in pool_seen
    ]
    merged_diag = dict(bundle.diagnostics)
    merged_diag["out_of_d_projected_count"] = len(extra_groups)

    return TaskEvidenceBundle(
        task_id=bundle.task_id,
        tree_sha256=bundle.tree_sha256,
        analyzer_version=bundle.analyzer_version,
        clues=bundle.clues,
        candidate_pool_ids=merged_pool_ids,
        groups=merged_groups,
        diagnostics=merged_diag,
    )


UNIFIED_RRF_K: float = 60.0


def discover_unified_single_pool_candidates(
    index: RepoSourceIndex,
    clues: TaskClues,
    *,
    canonical_p0: list[str] | tuple[str, ...] | None = None,
) -> tuple[list[tuple[str, float, list[str], dict[str, Any]]], dict[str, list[dict[str, Any]]]]:
    """Single-pass unified 5-channel RRF + structural coupling retriever over `index.all_tests`.

    Eliminates the legacy `D_old` vs `EqRRF` two-pool split by unifying:
    - Channel 1 (`ch_call`): direct & 1-hop test-helper production symbol callsites;
    - Channel 2 (`ch_path`): explicit paths, module stems, symbol names, and lexical identifiers;
    - Channel 3 (`ch_kwarg`): boundary predicates, keyword arguments, and string literals;
    - Channel 4 (`ch_guard`): exception/warning contracts, `conftest.py` fixture `skip`/`xfail`
      penetration, mark aliases, decorators, and module namespace introspection;
    - Channel 5 (`ch_bm25`): full-prose BM25 Top-150 lexical channel;
    alongside the structural conjunction rank (`r_struct`) and all 10 `ep_*` entry-path tags in one pass.
    """
    p0_list = list(canonical_p0 or [])
    paths_by_tid: dict[str, set[str]] = defaultdict(set)
    matched_prod_defs: dict[str, list[dict[str, Any]]] = {}
    explicit_leaves: dict[str, dict[str, Any]] = {}

    for item in clues.explicit_symbols:
        sym = item["symbol"]
        leaf = sym.rsplit(".", 1)[-1].lower()
        if len(leaf) >= 3:
            explicit_leaves.setdefault(leaf, item)
            pdefs = index.prod_by_leaf_lower.get(leaf)
            if pdefs:
                matched_prod_defs[leaf] = pdefs[:8]

    for inf in clues.inferred_symbol_stems:
        st = inf["stem"].lower()
        for pleaf, pdefs in index.prod_by_leaf_lower.items():
            if pleaf.startswith(st) and len(pleaf) <= len(st) + 4:
                matched_prod_defs.setdefault(pleaf, pdefs[:6])
                explicit_leaves.setdefault(
                    pleaf, {"symbol": pdefs[0]["leaf"], "source": "inferred_stem", "span": inf["span"]}
                )

    if p0_list:
        default_sp = (
            clues.explicit_symbols[0]["span"]
            if clues.explicit_symbols
            else {"line_start": 1, "line_end": 1, "quote": ""}
        )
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
            if pdefs:
                matched_prod_defs.setdefault(lf_low, pdefs[:6])
                explicit_leaves.setdefault(
                    lf_low, {"symbol": pdefs[0]["leaf"], "source": "p0_inferred_anchor", "span": default_sp}
                )

    ch_call_sc: dict[str, float] = defaultdict(float)
    for leaf_low, clue_meta in explicit_leaves.items():
        weight = 6.5 if leaf_low in matched_prod_defs else 4.0
        if clue_meta.get("source") == "inferred_stem":
            weight *= 0.8
        callers = index.tests_by_called_leaf_lower.get(leaf_low) or []
        idf = 1.0 if len(callers) <= 25 else (0.55 if len(callers) <= 120 else 0.22)
        for tid in callers:
            ch_call_sc[tid] += weight * idf
            paths_by_tid[tid].add("path_a_symbol_call")

    explicit_file_stems: set[str] = set()
    for p_item in clues.explicit_paths:
        stem = re.sub(r"^test_|_test$", "", Path(p_item["path"]).stem.lower())
        if len(stem) >= 3 and stem not in {"init", "__init__", "base", "common", "utils", "tests"}:
            explicit_file_stems.add(stem)

    kw_set = set(clues.keywords[:24])
    kwarg_names = {x["param"].lower() for x in clues.explicit_kwargs}
    kwarg_vals = {x["value"].lower() for x in clues.explicit_kwargs if len(x["value"]) >= 2}
    exc_names = {x["name"].lower() for x in clues.exceptions_and_warnings}
    guard_tokens = {x["guard"].lower() for x in clues.backends_and_guards}
    pred_ids = {p["predicate_id"] for p in clues.boundary_predicates}
    want_ns = any(k in kw_set for k in ("__lazy_modules__", "lazy", "import", "serializable", "__all__"))

    guard_matched_fixtures: set[str] = set()
    importorskip_only_fixtures: set[str] = set()
    guard_matched_aliases: set[str] = set()
    if guard_tokens:
        for fx_name, fx_defs in index.fixtures_by_name.items():
            fx_low = fx_name.lower()
            for fd in fx_defs:
                guards_list = fd.get("guards") or []
                cond_blob = " ".join(
                    g["condition"].lower() + " " + g.get("reason", "").lower() for g in guards_list
                )
                if any(gt in fx_low or gt in cond_blob for gt in guard_tokens):
                    if any(g["guard_kind"] in {"skip", "xfail"} for g in guards_list):
                        guard_matched_fixtures.add(fx_name)
                    else:
                        importorskip_only_fixtures.add(fx_name)
        for c_meta in (*index.conftest_files.values(), *index.test_files.values()):
            for ma_name, ma in (c_meta.get("mark_aliases") or {}).items():
                blob = f"{ma_name} {ma.get('expr', '')} {' '.join(ma.get('usefixtures') or [])}".lower()
                if any(gt in blob for gt in guard_tokens):
                    guard_matched_aliases.add(ma_name)

    ch_path_sc: dict[str, float] = defaultdict(float)
    ch_kw_sc: dict[str, float] = defaultdict(float)
    ch_guard_sc: dict[str, float] = defaultdict(float)
    raw_linear_sc: dict[str, float] = defaultdict(float)
    for tid, csc in ch_call_sc.items():
        raw_linear_sc[tid] += csc

    for t in index.all_tests:
        tid = t["test_id"]
        rel_low = t["rel_path"].lower()
        q_low = t["qual_name"].lower()
        has_api_call = "path_a_symbol_call" in paths_by_tid[tid]

        p_sc = 0.0
        for p_item in clues.explicit_paths:
            if rel_low.endswith(p_item["path"].lower()):
                p_sc += 10.0
                paths_by_tid[tid].add("path_a_explicit_file")
        for st in explicit_file_stems:
            if st in rel_low:
                p_sc += 3.5
                paths_by_tid[tid].add("path_a_module_stem")
        for leaf_low, c_meta in explicit_leaves.items():
            if len(leaf_low) >= 4 and (leaf_low in q_low or leaf_low in rel_low):
                p_sc += 4.5 if c_meta.get("source") in {"backtick_call", "call_expr", "backtick_ident"} else 2.6
                paths_by_tid[tid].add("path_a_symbol_name")
        if kw_set:
            toks = set(re.findall(r"[a-z0-9]{3,}", f"{rel_low} {q_low}"))
            ov = kw_set & toks
            if ov:
                p_sc += 1.0 * min(5, len(ov))
                if len(ov) >= 2:
                    paths_by_tid[tid].add("path_b_lexical")
        if p_sc > 0.0:
            ch_path_sc[tid] = p_sc
            raw_linear_sc[tid] += p_sc

        k_sc = 0.0
        has_boundary_hit = False
        if "SINGLE_LINE_NO_TRAILING_NEWLINE" in pred_ids and t.get("has_single_line_no_nl_str"):
            k_sc += 4.8
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")
        if "DUPLICATE_OR_MANGLED_KEYS" in pred_ids and t.get("has_dup_csv_or_mangled_key"):
            k_sc += 3.5
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")
        if "NUMERIC_TYPE_OR_SCALAR_VALIDATION" in pred_ids and t.get("has_float_int_literal"):
            k_sc += 4.2
            has_boundary_hit = True
            paths_by_tid[tid].add("path_b_boundary_literal")
        t_kws = {k.lower() for k in t["kw_names"]}
        kw_ov = kwarg_names & t_kws
        if kw_ov:
            k_sc += 2.2 * len(kw_ov)
            paths_by_tid[tid].add("path_b_kwarg")
        if kwarg_vals:
            t_strs_low = " ".join(t["str_samples"]).lower()
            if any(v in t_strs_low for v in kwarg_vals):
                k_sc += 2.0
                paths_by_tid[tid].add("path_b_literal")
        if k_sc > 0.0:
            ch_kw_sc[tid] = k_sc
            raw_linear_sc[tid] += k_sc

        g_sc = 0.0
        has_guard_hit = False
        if guard_tokens:
            decs_set = set(t["decorators"])
            ufx_set = set(t["direct_usefixtures"]) | set(t["arg_names"])
            if (decs_set & guard_matched_aliases) or (ufx_set & guard_matched_fixtures):
                g_sc += 6.8
                has_guard_hit = True
                paths_by_tid[tid].add("path_b_env_guard")
            elif ufx_set & importorskip_only_fixtures:
                g_sc += 1.2
                paths_by_tid[tid].add("path_b_importorskip_fixture")
            else:
                decs_low = " ".join(t["decorators"]).lower()
                args_low = " ".join([*t["direct_usefixtures"], *t["arg_names"]]).lower()
                if any(gt in decs_low or gt in args_low for gt in guard_tokens):
                    g_sc += 4.0
                    has_guard_hit = True
                    paths_by_tid[tid].add("path_b_env_guard")
                elif any(gt in rel_low or gt in q_low for gt in guard_tokens):
                    g_sc += 2.2
                    has_guard_hit = True
                    paths_by_tid[tid].add("path_b_env_guard")
        if exc_names and (exc_names & {x.lower() for x in t["raises_warns"]}):
            g_sc += 3.0
            paths_by_tid[tid].add("path_b_exception")
        if want_ns and t.get("has_namespace_dict"):
            g_sc += 4.8
            paths_by_tid[tid].add("path_b_namespace_introspection")
        if g_sc > 0.0:
            ch_guard_sc[tid] = g_sc
            raw_linear_sc[tid] += g_sc

        if has_api_call and (has_guard_hit or has_boundary_hit):
            raw_linear_sc[tid] += 5.5
            if has_guard_hit and has_boundary_hit:
                raw_linear_sc[tid] += 4.5

    bm25_top = _bm25_prose_top_k(index, clues, top_k=150)
    ch_bm25_sc: dict[str, float] = {}
    if bm25_top:
        max_bm25 = max(sc for _, sc in bm25_top) or 1.0
        for rank_idx, (tid, bsc) in enumerate(bm25_top):
            if bsc > 0.0:
                ch_bm25_sc[tid] = float(bsc)
                paths_by_tid[tid].add("path_c_bm25_lexical")
                if rank_idx < 30:
                    raw_linear_sc[tid] += 2.4 + 3.2 * (bsc / max_bm25) * (1.0 - rank_idx / 45.0)

    def _to_ranks(sc_map: dict[str, float], cap: int = 200) -> dict[str, int]:
        ordered = sorted(sc_map.items(), key=lambda kv: (-kv[1], kv[0]))[:cap]
        return {tid: r_idx for r_idx, (tid, _) in enumerate(ordered, start=1)}

    r_call = _to_ranks(ch_call_sc, 200)
    r_path = _to_ranks(ch_path_sc, 200)
    r_kw = _to_ranks(ch_kw_sc, 200)
    r_guard = _to_ranks(ch_guard_sc, 200)
    r_bm25 = _to_ranks(ch_bm25_sc, 150)
    r_struct = _to_ranks({tid: sc for tid, sc in raw_linear_sc.items() if sc >= 2.2}, 250)

    all_tids = set(r_struct) | set(r_call) | set(r_path) | set(r_kw) | set(r_guard) | set(r_bm25)
    entries: list[tuple[float, int, float, str, dict[str, Any]]] = []
    for tid in all_tids:
        eq_rrf = 0.0
        n_hit = 0
        for rmap in (r_call, r_path, r_kw, r_guard, r_bm25):
            rk = rmap.get(tid)
            if rk is not None:
                eq_rrf += 1.0 / (UNIFIED_RRF_K + rk)
                n_hit += 1
        st_rk = r_struct.get(tid)
        unified_rrf = eq_rrf + (1.0 / (UNIFIED_RRF_K + st_rk) if st_rk is not None else 0.0)
        base_sc = float(raw_linear_sc.get(tid) or 0.0)
        if base_sc < 2.2:
            base_sc = round(2.2 + 90.0 * eq_rrf, 3)
        meta = {
            "unified_rrf_score": round(unified_rrf, 8),
            "eqrrf_score": round(eq_rrf, 8),
            "eqrrf_channels_hit": n_hit,
            "ch_call_rank": r_call.get(tid, 999),
            "ch_path_rank": r_path.get(tid, 999),
            "ch_kwarg_rank": r_kw.get(tid, 999),
            "ch_guard_rank": r_guard.get(tid, 999),
            "ch_bm25_rank": r_bm25.get(tid, 999),
        }
        entries.append((unified_rrf, n_hit, base_sc, tid, meta))

    entries.sort(key=lambda x: (-x[0], -x[1], -x[2], x[3]))
    ranked_out: list[tuple[str, float, list[str], dict[str, Any]]] = []
    for u_rk, (_, _, base_sc, tid, meta) in enumerate(entries, start=1):
        meta["eqrrf_full_rank"] = u_rk
        ranked_out.append((tid, base_sc, sorted(paths_by_tid[tid]), meta))
    return ranked_out, matched_prod_defs


def extract_unified_task_evidence_and_features(
    *,
    task_id: str,
    task_markdown: str,
    index: RepoSourceIndex,
    canonical_p0: list[str] | None = None,
    max_deep_candidates: int = MAX_DEEP_CANDIDATES,
    model_profile: str = "unified",
    clues_override: TaskClues | None = None,
) -> tuple[TaskEvidenceBundle, dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Build ONE unified `TaskEvidenceBundle` (`D_unified U P0`) and homogeneous structural+RRF feature map.

    Every candidate in `D_unified` (`<= max_deep_candidates`) and `P0` is deep-inspected in the same pass,
    receiving real `raw_deep_rank` (`1..|D_unified U P0|`), `pool_rank`, `raw_score`, and 5-channel RRF metadata
    with zero `D_old` vs `EqRRF` two-pool split and zero `raw_deep_rank = 999` sentinel distortion.
    """
    from .structural_features import extract_d_layer_structural_features

    p0_list = list(canonical_p0 or [])
    clues = clues_override if clues_override is not None else extract_task_clues(task_markdown)
    ranked_pool, matched_prod_defs = discover_unified_single_pool_candidates(
        index, clues, canonical_p0=p0_list
    )
    meta_by_tid = {tid: meta for tid, _, _, meta in ranked_pool}
    sc_ep_by_tid = {tid: (bsc, eps) for tid, bsc, eps, _ in ranked_pool}

    unified_pool_tids = [tid for tid, _, _, _ in ranked_pool[:max_deep_candidates]]
    unified_rank_map = {t: r_i for r_i, t in enumerate(unified_pool_tids, start=1)}
    p0_resolvable = [c for c in p0_list if c in index.tests_by_id]
    inspect_tids = list(dict.fromkeys([*unified_pool_tids, *p0_resolvable]))

    ast_by_file: dict[str, ast.Module] = {}
    file_lines_cache: dict[str, list[str]] = {}
    for tid in inspect_tids:
        rel = tid.split("::", 1)[0]
        if rel in ast_by_file:
            continue
        fpath = index.repo_root / rel
        if not fpath.is_file():
            continue
        raw = fpath.read_bytes()
        if hashlib.sha256(raw).hexdigest() != index.file_hashes.get(rel):
            continue
        src = raw.decode("utf-8", errors="replace")
        file_lines_cache[rel] = src.splitlines()
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", SyntaxWarning)
                ast_by_file[rel] = ast.parse(src)
        except SyntaxError:
            continue

    groups: list[CandidateEvidenceGroup] = []
    for tid in inspect_tids:
        rel = tid.split("::", 1)[0]
        tree = ast_by_file.get(rel)
        t_meta = index.tests_by_id.get(tid)
        if tree is None or t_meta is None:
            continue
        bsc, eps = sc_ep_by_tid.get(tid, (0.0, ["p0_direct_inspection"]))
        grp = _deep_inspect_test_method(
            index,
            clues,
            t_meta,
            tree,
            file_lines_cache,
            matched_prod_defs,
            eps or ["p0_direct_inspection"],
            bsc,
        )
        groups.append(grp)

    groups.sort(key=lambda g: (-g.score, g.test_id))
    _attach_contrastive_siblings(groups)

    deep_order = [g.test_id for g in groups]
    deep_set = set(deep_order)
    full_pool_ids = deep_order + [tid for tid, _, _, _ in ranked_pool if tid not in deep_set]

    diag = {
        "total_repo_tests": len(index.all_tests),
        "unified_rrf_pool_size": len(ranked_pool),
        "unified_deep_cap": len(unified_pool_tids),
        "deep_inspected_count": len(groups),
        "matched_prod_symbol_count": len(matched_prod_defs),
        "fact_counts_by_category": {
            cat: sum(1 for g in groups for f in g.facts if f.category == cat)
            for cat in ("01_CALL_ARGS", "02_RESULT_ASSERTION", "03_BOUNDARY_INPUT", "04_BYPASS_ENV_GUARD")
        },
    }
    bundle = TaskEvidenceBundle(
        task_id=task_id,
        tree_sha256=index.tree_sha256,
        analyzer_version=index.analyzer_version,
        clues=clues.to_dict(),
        candidate_pool_ids=full_pool_ids,
        groups=groups,
        diagnostics=diag,
    )
    f_rows, evidence_refs = extract_d_layer_structural_features(
        index=index,
        bundle=bundle,
        task_markdown=task_markdown,
        canonical_p0=p0_list,
        model_profile=model_profile,
    )
    rows_by_id: dict[str, dict[str, Any]] = {}
    for fr in f_rows:
        cid = str(fr["test_id"])
        rm = meta_by_tid.get(
            cid,
            {
                "unified_rrf_score": 0.0,
                "eqrrf_score": 0.0,
                "eqrrf_channels_hit": 0,
                "eqrrf_full_rank": 999,
                "ch_call_rank": 999,
                "ch_path_rank": 999,
                "ch_kwarg_rank": 999,
                "ch_guard_rank": 999,
                "ch_bm25_rank": 999,
            },
        )
        row = dict(fr)
        row.update(rm)
        row["in_unified_d"] = cid in unified_rank_map
        row["unified_pool_rank"] = int(unified_rank_map.get(cid, 999))
        row["qualified_review_hook"] = bool(
            row.get("has_mock_interception")
            or str(row.get("b_guard_applies") or "none") != "none"
            or bool(row.get("a_shared_check_only"))
            or str(row.get("b_warning_capture_mode") or "none") != "none"
            or bool(row.get("b_has_omitted_default"))
        )
        rows_by_id[cid] = row

    return bundle, rows_by_id, evidence_refs
