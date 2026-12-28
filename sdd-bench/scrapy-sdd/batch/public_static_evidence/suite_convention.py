"""Upstream Problem 2 (`SuiteConventionDiscriminator`): Anti-confounded edit-existing vs create-new discriminator.

Models whether a candidate test `t` (and a task's retrieved Top-K candidates) will be modified
in-place vs bypassed in favor of a brand-new standalone test function, factoring into two
interpretable, length-invariant, repo-normalized axes:
- Axis A (`DirectBreakage`, 4 compact features):
  1. `a1_title_or_primary_target_call`: Calls/mocks primary (<= 4 Title-first) grounded target or `C4` public entrypoint.
  2. `a2_prod_to_test_module_match`: Test file mirrors grounded production module/directory (incl. `tests/<mod>/tests.py`).
  3. `a3_c2_c3_contract_collision`: Full-AST collision with `C2` warning/error literal, `C2` exception, or `C3` setting/attr/kwarg.
  4. `a4_existing_contract_mutation_polarity`: Existing observable contract / test-suite mutation (`1.0`) vs `C1` `net_new_api_veto` or additive-test/doc/CI-only intent (`0.0`).
- Axis B (`SuiteConvention`, 4 compact within-file normalized features with `pytest` + `unittest` parity):
  1. `b1_multi_case_or_subtest_host`: `@parametrize` / `data_provider` / `self.subTest` / case-loop / multi-assert table.
  2. `b2_umbrella_host_conciseness`: Method-name umbrella generality (`1 / max(1, n_non_target_qualifiers)`).
  3. `b3_non_ticket_append_suite_convention`: Within-file non-ticket-append norm (`1 - 0.5*file_tkt_density - 0.5*cand_tkt_micro`).
  4. `b4_title_scope_non_orthogonal`: Non-orthogonality of scenario qualifiers against fixed (`<= 5`-token) 1-line Title subject.

Enforces all Gate-A anti-confounder safeguards:
- Hard programmatic blocklist (`FORBIDDEN_CONFOUNDER_FEATURES`) banning `r1_inlined_issue_count`,
  `r1_unexpanded_ref_count`, `r1_prose_words`, `r1_anchor_count`, `p0_count`, `p0_is_empty`,
  raw `pref_cnt`, and all unnormalized PR-length-scaling counts.
- 100% within-file normalization, 1-line Title vocabulary cap (`<= 5` tokens -> zero PR body-length
  correlation), and non-collinear `4 + 4 = 8`-feature Top-K PR aggregation.
"""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import asdict, dataclass
import hashlib
import math
from operator import mul
from pathlib import Path
import re
import statistics
from typing import Any, Sequence
import warnings

from .implicit_constraints import (
    BaseProdImplicitSpec,
    _GENERIC_PATH_PARTS,
    _GENERIC_PROSE_WORDS,
    extract_base_prod_implicit_spec,
    is_noise_symbol_token,
    parse_test_file_full_literals_and_mocks,
    sanitize_task_markdown_for_grounding,
)
from .source_index import RepoSourceIndex, dotted_expr
from .task_clues import TaskClues, extract_task_clues

SUITE_CONVENTION_VERSION = "v53-suite-convention-discriminator-v1.2-clean"
DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES = 900

FORBIDDEN_CONFOUNDER_FEATURES: frozenset[str] = frozenset({
    "r1_inlined_issue_count",
    "r1_unexpanded_ref_count",
    "r1_prose_words",
    "r1_anchor_count",
    "pr_anchor_existing_prod_def_count",
    "p0_count",
    "p0_is_empty",
    "pref_cnt",
    "raw_pref_cnt",
    "test_gh_prefix_cnt",
})
_FORBIDDEN_FEATURE_NAME_RE = re.compile(
    r"(?:inlined_issue|unexpanded_ref|prose_words|word_count|char_count|anchor_count|p0_count|p0_is_empty|raw_pref|raw_count)",
    re.IGNORECASE,
)

AXIS_A_FEATURE_NAMES: tuple[str, ...] = (
    "a1_title_or_primary_target_call",
    "a2_prod_to_test_module_match",
    "a3_c2_c3_contract_collision",
    "a4_existing_contract_mutation_polarity",
)
AXIS_B_FEATURE_NAMES: tuple[str, ...] = (
    "b1_multi_case_or_subtest_host",
    "b2_umbrella_host_conciseness",
    "b3_non_ticket_append_suite_convention",
    "b4_title_scope_non_orthogonal",
)
ALL_CANDIDATE_FEATURE_NAMES: tuple[str, ...] = (*AXIS_A_FEATURE_NAMES, *AXIS_B_FEATURE_NAMES)

_TICKET_MARKER_RE = re.compile(
    r"(?:\b(?:gh|issue|ticket|bug|pr)[-_# ]?\d{3,}\b|test_[a-z0-9_]*?(?:gh|issue|ticket|bug)_?\d{3,})",
    re.IGNORECASE,
)

_TEST_SUITE_FILE_CACHE: dict[tuple[str, str], dict[str, Any]] = {}


def assert_zero_confounder_features(feature_names: Sequence[str]) -> None:
    """Safeguard 5: Fail closed if any banned confounder or length-scaling raw count feature is used."""
    for fname in feature_names:
        if fname in FORBIDDEN_CONFOUNDER_FEATURES or _FORBIDDEN_FEATURE_NAME_RE.search(fname):
            raise ValueError(f"CONFOUNDER_FEATURE_VIOLATION: forbidden feature `{fname}` is blocked by Gate-A.")


assert_zero_confounder_features(ALL_CANDIDATE_FEATURE_NAMES)


@dataclass
class CandidateConventionProfile:
    test_id: str
    axis_a: dict[str, float]
    axis_b: dict[str, float]

    def vector(self, mode: str = "axis_ab") -> list[float]:
        if mode == "axis_a":
            return [float(self.axis_a[k]) for k in AXIS_A_FEATURE_NAMES]
        if mode == "axis_b":
            return [float(self.axis_b[k]) for k in AXIS_B_FEATURE_NAMES]
        if mode == "axis_ab":
            return [
                *(float(self.axis_a[k]) for k in AXIS_A_FEATURE_NAMES),
                *(float(self.axis_b[k]) for k in AXIS_B_FEATURE_NAMES),
            ]
        raise ValueError(f"Unknown feature mode: {mode!r}")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _count_asserts_and_host_structure(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[int, bool]:
    """Framework-invariant (`pytest` + `unittest`) assertion count and multi-case host detection."""
    assert_cnt = 0
    has_parametrize = False
    has_subtest = False
    has_case_loop = False

    for dec in fn.decorator_list:
        d_leaf = dotted_expr(dec.func if isinstance(dec, ast.Call) else dec).rsplit(".", 1)[-1].lower()
        if "parametrize" in d_leaf or "data_provider" in d_leaf:
            has_parametrize = True

    for node in ast.walk(fn):
        if isinstance(node, ast.Assert):
            assert_cnt += 1
        elif isinstance(node, ast.Call):
            lf = dotted_expr(node.func).rsplit(".", 1)[-1]
            if lf == "subTest":
                has_subtest = True
            elif lf.startswith("assert") or lf in {"raises", "warns", "deprecated_call"}:
                assert_cnt += 1
        elif isinstance(node, ast.For):
            loop_has_call = False
            loop_has_assert = False
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assert):
                    loop_has_assert = True
                elif isinstance(sub, ast.Call):
                    slf = dotted_expr(sub.func).rsplit(".", 1)[-1]
                    if slf.startswith("assert") or slf in {"raises", "warns", "subTest"}:
                        loop_has_assert = True
                    else:
                        loop_has_call = True
            if loop_has_call and loop_has_assert:
                has_case_loop = True

    is_multi_case = bool(has_parametrize or has_subtest or has_case_loop or assert_cnt >= 4)
    return assert_cnt, is_multi_case


def inspect_test_file_suite_topology(index: RepoSourceIndex, rel_path: str) -> dict[str, Any]:
    """Compute within-file median sizes, multi-case host ratio, and comment/docstring/name ticket density."""
    fsha = index.file_hashes.get(rel_path)
    if not fsha:
        return {"ok": False, "tests": {}}
    ckey = (rel_path, fsha)
    cached = _TEST_SUITE_FILE_CACHE.get(ckey)
    if cached is not None:
        return cached

    fpath = index.repo_root / rel_path
    if not fpath.is_file():
        return {"ok": False, "tests": {}}
    try:
        raw = fpath.read_bytes()
    except OSError:
        return {"ok": False, "tests": {}}
    if hashlib.sha256(raw).hexdigest() != fsha:
        return {"ok": False, "tests": {}}
    src = raw.decode("utf-8", errors="replace")
    src_lines = src.splitlines()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(src)
    except SyntaxError:
        return {"ok": False, "tests": {}}

    per_test: dict[str, dict[str, Any]] = {}
    lines_list: list[int] = []
    asserts_list: list[int] = []
    prefix_counts: Counter[str] = Counter()

    def walk_scope(body: list[ast.stmt], scope: tuple[str, ...] = ()) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk_scope(node.body, (*scope, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("test"):
                    continue
                q_fn = ".".join((*scope, node.name))
                tid = f"{rel_path}::{q_fn}"
                dec_start = min([node.lineno] + [d.lineno for d in node.decorator_list])
                end_ln = node.end_lineno or node.lineno
                b_lines = max(1, end_ln - node.lineno + 1)
                a_cnt, is_multi = _count_asserts_and_host_structure(node)
                raw_slice = "\n".join(src_lines[max(0, dec_start - 2) : min(len(src_lines), end_ln)])
                has_tkt = bool(_TICKET_MARKER_RE.search(q_fn) or _TICKET_MARKER_RE.search(raw_slice))

                toks_after_test = [t for t in node.name.lower().split("_") if t and t != "test"]
                p_key = "_".join(toks_after_test[:2]) if toks_after_test else node.name.lower()
                prefix_counts[p_key] += 1

                lines_list.append(b_lines)
                asserts_list.append(a_cnt)
                per_test[tid] = {
                    "body_lines": b_lines,
                    "assert_count": a_cnt,
                    "is_multi_case_host": is_multi,
                    "has_ticket_marker": has_tkt,
                    "prefix_key": p_key,
                }

    walk_scope(tree.body)
    n_tests = max(1, len(per_test))
    med_lines = float(statistics.median(lines_list)) if lines_list else 10.0
    med_asserts = float(statistics.median(asserts_list)) if asserts_list else 1.0
    multi_ratio = sum(1 for v in per_test.values() if v["is_multi_case_host"]) / n_tests
    ticket_density = sum(1 for v in per_test.values() if v["has_ticket_marker"]) / n_tests

    for v in per_test.values():
        v["prefix_share_in_file"] = prefix_counts[v["prefix_key"]] / n_tests

    res = {
        "ok": True,
        "n_tests": n_tests,
        "median_body_lines": max(1.0, med_lines),
        "median_assert_count": max(1.0, med_asserts),
        "file_multi_case_ratio": multi_ratio,
        "file_ticket_regression_density": ticket_density,
        "tests": per_test,
    }
    if len(_TEST_SUITE_FILE_CACHE) < 16_000:
        _TEST_SUITE_FILE_CACHE[ckey] = res
    return res


def extract_task_convention_context(
    task_markdown: str,
    index: RepoSourceIndex,
    clues: TaskClues | None = None,
    spec: BaseProdImplicitSpec | None = None,
) -> dict[str, Any]:
    """Precompute per-task length-invariant context (strictly capped to Title-first subjects)."""
    if clues is None:
        clues = extract_task_clues(task_markdown)
    if spec is None:
        spec = extract_base_prod_implicit_spec(task_markdown, index, clues=clues)
    clean_title, clean_text, _ = sanitize_task_markdown_for_grounding(task_markdown)

    # Extract fixed <= 5-token 1-line Title subject vocabulary (zero body-length scaling!)
    title_stripped = re.sub(r"^(?:\[?[A-Z]{2,5}\]?\s*[:\-]\s*)", "", clean_title.strip())
    title_vocab_ordered: list[str] = []
    for raw_t in re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", title_stripped):
        for part in raw_t.split("."):
            for sub_p in part.lower().split("_"):
                if (
                    len(sub_p) >= 3
                    and not is_noise_symbol_token(sub_p)
                    and sub_p not in _GENERIC_PROSE_WORDS
                    and not sub_p.isdigit()
                    and sub_p not in title_vocab_ordered
                ):
                    title_vocab_ordered.append(sub_p)
    title_scope_vocab = set(title_vocab_ordered[:5])

    # Cap primary target leaves strictly to <= 4 Title-first grounded symbols + C4 entrypoints
    primary_leaves_ordered: list[str] = []
    title_low = clean_title.lower()
    for d in spec.grounded_prod_defs:
        lf = str(d["leaf"]).lower()
        if lf in title_low and lf not in primary_leaves_ordered:
            primary_leaves_ordered.append(lf)
    for c4 in spec.c4_public_entrypoint_bridge:
        plf = str(c4["public_entrypoint"]).lower()
        if plf not in primary_leaves_ordered:
            primary_leaves_ordered.append(plf)
    for d in spec.grounded_prod_defs:
        lf = str(d["leaf"]).lower()
        if len(index.prod_by_leaf_lower.get(lf) or []) <= 6 and lf not in primary_leaves_ordered:
            primary_leaves_ordered.append(lf)
    primary_target_leaves = set(primary_leaves_ordered[:4])

    grounded_file_stems: set[str] = set()
    grounded_dir_sets: list[set[str]] = []
    for rel in spec.grounded_prod_files[:3]:
        p_obj = Path(rel)
        st = p_obj.stem.lower().lstrip("_")
        if len(st) >= 3 and st not in _GENERIC_PATH_PARTS:
            grounded_file_stems.add(st)
        ds = {
            pt.lower().lstrip("_")
            for pt in p_obj.parts[:-1]
            if len(pt.lower().lstrip("_")) >= 3 and pt.lower().lstrip("_") not in _GENERIC_PATH_PARTS
        }
        if ds:
            grounded_dir_sets.append(ds)

    c2_segs = [
        seg.lower()
        for c2 in spec.c2_warning_exception_literals
        for seg in c2.get("segments") or []
        if len(seg) >= 12
    ][:8]
    c2_excs = {e.lower() for e in spec.implicit_exceptions_warnings} | {
        str(c2["exc_or_fn"]).lower()
        for c2 in spec.c2_warning_exception_literals
        if str(c2["exc_or_fn"]).endswith(("Error", "Exception", "Warning"))
    }
    c3_mocks = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "callee"
    } | {str(d["leaf"]).lower() for d in spec.grounded_prod_defs[:4] if str(d["leaf"]).startswith("_")}
    c3_attrs = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "mutated_attr"
    }
    c3_settings = {
        str(x["target"]).lower() for x in spec.c3_collaborator_side_effects if x["kind"] == "setting_key"
    }
    explicit_kwargs = {str(x["param"]).lower() for x in clues.explicit_kwargs[:4] if x.get("param")}

    target_stem_parts = {
        part
        for lf in (*primary_target_leaves, *grounded_file_stems)
        for part in lf.split("_")
        if len(part) >= 3
    }

    # Pure base-AST C1 check only (zero PR-title prose regexes!)
    contract_polarity = 0.0 if spec.net_new_api_veto else 1.0

    return {
        "spec": spec,
        "primary_target_leaves": primary_target_leaves,
        "grounded_file_stems": grounded_file_stems,
        "grounded_dir_sets": grounded_dir_sets,
        "c2_segs": c2_segs,
        "c2_excs": c2_excs,
        "c3_mocks": c3_mocks,
        "c3_attrs": c3_attrs,
        "c3_settings": c3_settings,
        "explicit_kwargs": explicit_kwargs,
        "title_scope_vocab": title_scope_vocab,
        "target_stem_parts": target_stem_parts,
        "contract_polarity": contract_polarity,
    }


def score_candidate_convention_profile(
    test_id: str,
    index: RepoSourceIndex,
    ctx: dict[str, Any],
) -> CandidateConventionProfile:
    """Compute compact 4+4 length-invariant Axis A (`DirectBreakage`) and Axis B (`SuiteConvention`) profile."""
    t_rec = index.tests_by_id.get(test_id)
    if t_rec is None:
        return CandidateConventionProfile(
            test_id=test_id,
            axis_a={k: 0.0 for k in AXIS_A_FEATURE_NAMES},
            axis_b={k: 0.0 for k in AXIS_B_FEATURE_NAMES},
        )

    rel_p = str(t_rec["rel_path"])
    rel_low = rel_p.lower()
    raw_t_stem = Path(rel_low).stem
    if raw_t_stem in {"tests", "test"} and len(Path(rel_low).parts) >= 2:
        t_stem = re.sub(r"_tests$|^test_", "", Path(rel_low).parent.name)
    else:
        t_stem = re.sub(r"^test_|_test$", "", raw_t_stem)

    tf_helpers = (index.test_files.get(rel_p) or {}).get("helpers") or {}
    cls_name = str(t_rec.get("class_name") or "")

    called_lvs = {str(x).lower() for x in (t_rec.get("called_leaves") or [])}
    for lf in list(t_rec.get("called_leaves") or []):
        h_rec = tf_helpers.get(lf) or (tf_helpers.get(f"{cls_name}.{lf}") if cls_name else None)
        if h_rec:
            for h_lf in h_rec.get("called_leaves") or []:
                called_lvs.add(str(h_lf).lower())

    full_tmap = parse_test_file_full_literals_and_mocks(index, rel_p)
    fmeta = full_tmap.get(test_id) or {"full_str_blob_lower": "", "mock_target_leaves": set(), "attr_accesses": set()}
    fblob = fmeta["full_str_blob_lower"]

    # Axis A1: Primary (Title-capped <= 4) target call or mock
    has_mock = bool(ctx["c3_mocks"] and (fmeta["mock_target_leaves"] & ctx["c3_mocks"]))
    if (called_lvs & ctx["primary_target_leaves"]) or has_mock:
        a1 = 1.0
    elif ctx["title_scope_vocab"] and (called_lvs & ctx["title_scope_vocab"]):
        a1 = 0.6
    else:
        a1 = 0.0

    # Axis A2: Production-to-test module correspondence
    a2 = 0.0
    for gst in ctx["grounded_file_stems"]:
        if gst == t_stem or f"_{gst}" in t_stem or f"{gst}_" in t_stem:
            a2 = max(a2, 1.0)
        elif gst in rel_low:
            a2 = max(a2, 0.65)
    t_dir_parts = {re.sub(r"_tests$", "", pt.lower().lstrip("_")) for pt in Path(rel_low).parts[:-1]}
    for ds in ctx["grounded_dir_sets"]:
        ov = ds & t_dir_parts
        if len(ov) >= 2:
            a2 = max(a2, 0.9)
        elif len(ov) == 1 and len(ds) == 1:
            a2 = max(a2, 0.55)

    # Axis A3: C2 literal/exception or C3 setting/attr/kwarg collision
    t_excs = {str(x).lower() for x in (t_rec.get("raises_warns") or [])}
    t_kws = {str(k).lower() for k in (t_rec.get("kw_names") or [])}
    has_c2_lit = bool(ctx["c2_segs"] and any(seg in fblob for seg in ctx["c2_segs"]))
    has_c2_exc = bool(ctx["c2_excs"] and (t_excs & ctx["c2_excs"]))
    has_c3_set = bool(ctx["c3_settings"] and any(sk in fblob for sk in ctx["c3_settings"]))
    has_c3_att = bool(ctx["c3_attrs"] and (fmeta["attr_accesses"] & ctx["c3_attrs"]))
    has_kw = bool(ctx["explicit_kwargs"] and (t_kws & ctx["explicit_kwargs"]))
    if has_c2_lit or has_c3_set:
        a3 = 1.0
    elif has_c2_exc or has_c3_att or has_kw:
        a3 = 0.7
    else:
        a3 = 0.0

    # Axis A4: Existing contract/suite mutation vs net-new-API veto / additive-only intent
    a4 = float(ctx["contract_polarity"])

    # Axis B: Within-file normalized suite convention
    topo = inspect_test_file_suite_topology(index, rel_p)
    t_topo = (topo.get("tests") or {}).get(test_id) if topo.get("ok") else None
    if t_topo is not None:
        is_m = bool(t_topo["is_multi_case_host"])
        f_m_ratio = float(topo["file_multi_case_ratio"])
        f_t_dens = float(topo["file_ticket_regression_density"])
        b1 = 1.0 if is_m else (0.4 if f_m_ratio >= 0.35 else 0.0)
        tkt_micro = 1.0 if (t_topo["has_ticket_marker"] and not is_m) else 0.0
        b3 = max(0.0, min(1.0, 1.0 - 0.5 * f_t_dens - 0.5 * tkt_micro))
    else:
        is_m = False
        b1, b3 = 0.0, 0.75

    fn_leaf_low = str(t_rec["leaf"]).lower()
    raw_quals = [
        tok for tok in fn_leaf_low.split("_")
        if len(tok) >= 3 and tok != "test" and tok not in ctx["target_stem_parts"] and not tok.isdigit()
    ]
    b2 = 1.0 / max(1.0, float(len(raw_quals)))

    if not raw_quals:
        b4 = 1.0
    else:
        t_vocab = ctx["title_scope_vocab"]
        matched_q = sum(
            1 for q in raw_quals
            if q in t_vocab or any(q.startswith(v[:5]) for v in t_vocab if len(v) >= 5)
        )
        if matched_q == 0 and len(raw_quals) >= 2 and not is_m:
            b4 = 0.0
        else:
            b4 = min(1.0, 0.5 + 0.5 * (matched_q / len(raw_quals)))

    return CandidateConventionProfile(
        test_id=test_id,
        axis_a={
            "a1_title_or_primary_target_call": round(a1, 4),
            "a2_prod_to_test_module_match": round(a2, 4),
            "a3_c2_c3_contract_collision": round(a3, 4),
            "a4_existing_contract_mutation_polarity": round(a4, 4),
        },
        axis_b={
            "b1_multi_case_or_subtest_host": round(b1, 4),
            "b2_umbrella_host_conciseness": round(b2, 4),
            "b3_non_ticket_append_suite_convention": round(b3, 4),
            "b4_title_scope_non_orthogonal": round(b4, 4),
        },
    )


def aggregate_topk_pr_convention_features(
    profiles: Sequence[CandidateConventionProfile],
    mode: str = "axis_ab",
    top_k: int = 3,
) -> tuple[list[str], list[float]]:
    """Aggregate Top-K retrieved candidate profiles into a compact, non-collinear PR feature vector (`4` or `8` dims)."""
    base_names = (
        AXIS_A_FEATURE_NAMES
        if mode == "axis_a"
        else (AXIS_B_FEATURE_NAMES if mode == "axis_b" else ALL_CANDIDATE_FEATURE_NAMES)
    )
    assert_zero_confounder_features(base_names)
    agg_names = [f"topk_{nm}" for nm in base_names]
    assert_zero_confounder_features(agg_names)

    sliced = list(profiles[: max(1, top_k)])
    if not sliced:
        return agg_names, [0.0] * len(agg_names)

    # Use Top-K max for candidate target/host/conciseness attainment, and Top-K mean for suite hygiene & non-orthogonality
    mean_keys = {"b3_non_ticket_append_suite_convention", "b4_title_scope_non_orthogonal"}
    out_vec: list[float] = []
    for nm in base_names:
        vals = [
            float(p.axis_a[nm] if nm in p.axis_a else p.axis_b[nm])
            for p in sliced
        ]
        if nm in mean_keys:
            out_vec.append(round(sum(vals) / len(vals), 4))
        else:
            out_vec.append(round(max(vals), 4))
    return agg_names, out_vec


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        return 1.0 / (1.0 + math.exp(-min(z, 60.0)))
    ez = math.exp(max(z, -60.0))
    return ez / (1.0 + ez)


def _solve_linear(A: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            M[col][col] += 1e-6
            piv = col
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        for r in range(col + 1, n):
            fac = M[r][col] / diag
            if fac == 0.0:
                continue
            mr, mc = M[r], M[col]
            for c in range(col, n + 1):
                mr[c] -= fac * mc[c]
    x = [0.0] * n
    for r in range(n - 1, -1, -1):
        s = M[r][n] - sum(M[r][c] * x[c] for c in range(r + 1, n))
        denom = M[r][r] if abs(M[r][r]) > 1e-12 else 1e-12
        x[r] = s / denom
    return x


class SuiteConventionModel:
    """Fold-isolated pure-Python L2-regularized logistic model for `SuiteConventionDiscriminator`."""

    def __init__(self, feature_names: Sequence[str], l2: float = 45.0, n_iter: int = 8) -> None:
        assert_zero_confounder_features(feature_names)
        self.feature_names = tuple(feature_names)
        self.l2 = float(l2)
        self.n_iter = int(n_iter)
        self._state: dict[str, Any] = {"deg": 0.5}

    def fit(
        self,
        X: Sequence[Sequence[float]],
        y: Sequence[int],
        sample_weights: Sequence[float] | None = None,
    ) -> "SuiteConventionModel":
        n = len(X)
        if n == 0:
            self._state = {"deg": 0.5}
            return self
        d = len(self.feature_names)
        sw = list(sample_weights) if sample_weights is not None else [1.0] * n
        w_sum = sum(sw)
        if w_sum <= 0.0:
            self._state = {"deg": 0.5}
            return self
        nw = [w / w_sum for w in sw]
        pos_w = sum(w for w, yi in zip(nw, y) if yi == 1)
        if pos_w <= 1e-12 or pos_w >= 1.0 - 1e-12:
            self._state = {"deg": pos_w}
            return self

        means = [sum(w * row[j] for row, w in zip(X, nw)) for j in range(d)]
        stds = [
            math.sqrt(v) if (v := sum(w * (row[j] - means[j]) ** 2 for row, w in zip(X, nw))) > 1e-12 else 1.0
            for j in range(d)
        ]
        inv_stds = [1.0 / s for s in stds]
        Z = [[(row[j] - means[j]) * inv_stds[j] for j in range(d)] + [1.0] for row in X]
        p = d + 1
        theta = [0.0] * p
        theta[d] = math.log(pos_w / (1.0 - pos_w))
        lam = self.l2 / max(1.0, float(n))

        for _ in range(self.n_iter):
            grad = [0.0] * p
            H = [[0.0] * p for _ in range(p)]
            for zi, yi, wi in zip(Z, y, nw):
                pr = _sigmoid(sum(map(mul, theta, zi)))
                g_i = wi * (pr - yi)
                h_i = wi * max(pr * (1.0 - pr), 1e-8)
                for j in range(p):
                    zj = zi[j]
                    grad[j] += g_i * zj
                    hzj = h_i * zj
                    hj = H[j]
                    for k in range(j, p):
                        hj[k] += hzj * zi[k]
            for j in range(d):
                grad[j] += lam * theta[j]
                H[j][j] += lam
            H[d][d] += 1e-8
            for j in range(p):
                for k in range(j):
                    H[j][k] = H[k][j]
            step = _solve_linear(H, grad)
            max_st = 0.0
            for j in range(p):
                st = max(-2.5, min(2.5, step[j]))
                theta[j] -= st
                if abs(st) > max_st:
                    max_st = abs(st)
            if max_st < 1e-5:
                break

        self._state = {"deg": None, "means": means, "inv_stds": inv_stds, "theta": theta}
        return self

    def predict_proba(self, row: Sequence[float]) -> float:
        if self._state.get("deg") is not None:
            return float(self._state["deg"])
        means = self._state["means"]
        inv_stds = self._state["inv_stds"]
        th = self._state["theta"]
        d = len(means)
        s = th[d] + sum(th[j] * ((row[j] - means[j]) * inv_stds[j]) for j in range(d))
        return _sigmoid(s)


def audit_suite_convention_card_hygiene(
    card_text: str,
    displayed_candidate_ids: Sequence[str],
    index: RepoSourceIndex,
    max_bytes: int = DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
) -> list[str]:
    """Programmatically verify `<= max_bytes`, `100%` slot coverage (`0` truncation), and `0` undisplayed test leaks."""
    errors: list[str] = []
    b_len = len(card_text.encode("utf-8"))
    if b_len > max_bytes:
        errors.append(f"suite_card_byte_budget_exceeded:{b_len}>{max_bytes}")
    valid_slots = [
        idx_c
        for idx_c, cid in enumerate(displayed_candidate_ids[:8], start=1)
        if cid in index.tests_by_id
    ]
    for idx_c in valid_slots:
        if f"[C{idx_c}]" not in card_text:
            errors.append(f"truncated_candidate_slot:[C{idx_c}]")
    allowed_files = {cid.split("::", 1)[0] for cid in displayed_candidate_ids if "::" in cid}
    allowed_toks = {
        part
        for cid in displayed_candidate_ids
        if "::" in cid
        for part in cid.split("::", 1)[1].split(".")
    } | {
        Path(part).stem
        for f in allowed_files
        for part in Path(f).parts
    }
    for t_rel in index.test_files:
        if t_rel in card_text and t_rel not in allowed_files:
            errors.append(f"undisplayed_test_file_leak:{t_rel}")
            break
    for m_tok in re.finditer(r"\b(test_[A-Za-z0-9_]+|Test[A-Z][A-Za-z0-9_]*)\b", card_text):
        tok = m_tok.group(1)
        if tok not in allowed_toks and not index.prod_by_leaf_lower.get(tok.lower()):
            errors.append(f"undisplayed_test_identifier_leak:{tok}")
            break
    return errors


def render_suite_convention_card(
    displayed_candidate_ids: Sequence[str],
    index: RepoSourceIndex,
    ctx: dict[str, Any],
    max_bytes: int = DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
) -> str:
    """Render deterministic `<= 900 B` Suite-Convention context card covering 100% of displayed `W6@8` candidates.

    Exposes within-file host structure (`HOST` via `@parametrize`/`self.subTest`/loop vs
    `MICRO` ticket-locked test vs `SINGLE` single-case test) and base-AST `C1` new-API status
    with fail-closed `0%` slot truncation and `0` undisplayed test leakage.
    """
    header = "### Displayed Suite Convention Topology"
    c1_lines: list[str] = []
    spec: BaseProdImplicitSpec = ctx["spec"]
    if spec.net_new_api_veto:
        c1_lines.append(f"- C1: NET_NEW_API ({spec.net_new_api_reason[:64]})")

    slot_records: list[tuple[int, str, str]] = []
    for idx_c, cid in enumerate(displayed_candidate_ids[:8], start=1):
        t_rec = index.tests_by_id.get(cid)
        if t_rec is None:
            continue
        rel_p = str(t_rec["rel_path"])
        qual_n = str(t_rec["qual_name"])
        topo = inspect_test_file_suite_topology(index, rel_p)
        t_topo = (topo.get("tests") or {}).get(cid) if topo.get("ok") else None
        prof = score_candidate_convention_profile(cid, index, ctx)
        host_tag = (
            "HOST"
            if (t_topo and t_topo["is_multi_case_host"])
            else ("MICRO" if (t_topo and t_topo["has_ticket_marker"]) else "SINGLE")
        )
        m_rat = float(topo.get("file_multi_case_ratio", 0.0)) if topo.get("ok") else 0.0
        t_den = float(topo.get("file_ticket_regression_density", 0.0)) if topo.get("ok") else 0.0
        metrics_tail = (
            f"{host_tag} fm={m_rat:.2f} ft={t_den:.2f} "
            f"call={prof.axis_a['a1_title_or_primary_target_call']:.1f} "
            f"align={prof.axis_b['b4_title_scope_non_orthogonal']:.2f}"
        )
        full_b = f"- [C{idx_c}] `{qual_n}`: {metrics_tail}"
        compact_b = f"- [C{idx_c}]: {metrics_tail}"
        slot_records.append((idx_c, full_b, compact_b))

    if not slot_records and not c1_lines:
        bullets = ["- No displayed candidate suite-topology records."]
    else:
        bullets = [*c1_lines, *(fb for _, fb, _ in slot_records)]
        if len("\n".join([header, *bullets]).encode("utf-8")) > max_bytes:
            # Switch long bullets from backticked full `qual_name` to slot-indexed `[C1..C8]` without dropping any slot!
            bullets = [*c1_lines, *(cb for _, _, cb in slot_records)]

    card = "\n".join([header, *bullets])
    errs = audit_suite_convention_card_hygiene(card, displayed_candidate_ids, index, max_bytes=max_bytes)
    if errs:
        raise ValueError(f"Suite convention card hygiene check failed: {errs}")
    return card
