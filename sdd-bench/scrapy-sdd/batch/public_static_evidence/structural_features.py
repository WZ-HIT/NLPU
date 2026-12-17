"""Deterministic AST structural feature extraction for P7 (B0 + Pack A + Pack B).

Strict design boundaries:
1. Reads ONLY public `task.md` clues, pre-task `base` repository AST / `RepoSourceIndex`,
   `TaskEvidenceBundle` (`D` layer groups), and sealed Stage-1 `canonical_p0`.
2. Zero benchmark repo names, zero PR numbers, zero gold labels, zero historical Q tags.
3. Outputs ONLY deterministically verifiable structural facts (enums, booleans, bounded
   integers, ratios) plus `base` file/line/SHA-256 evidence references. Never fabricates
   business-semantic paraphrases or assumes unmentioned defaults are unchanged.
"""
from __future__ import annotations

import ast
from collections import Counter
import hashlib
from pathlib import Path
import re
from typing import Any

from .analyzers import CandidateEvidenceGroup, TaskEvidenceBundle, _find_ast_test_node
from .source_index import RepoSourceIndex, dotted_expr

FEATURE_RULE_VERSION = "v515-structural-ast-v1"

_TOK_RE = re.compile(r"[A-Za-z0-9]{3,}")
_DEFAULT_CLUE_RE = re.compile(r"\b(default|defaults|defaulted|defaulting)\b", re.IGNORECASE)
_DEPRECATION_CLUE_RE = re.compile(
    r"\b(deprecat\w*|warning|warnings|futurewarning|userwarning|deprecationwarning|pendingdeprecationwarning)\b",
    re.IGNORECASE,
)
_GUARD_CLUE_RE = re.compile(r"\b(skip|skipif|xfail|backend|optional dependency|importorskip)\b", re.IGNORECASE)


def _norm_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for raw in _TOK_RE.findall(text):
        out.add(raw.lower())
        if "_" in raw:
            out.update(p.lower() for p in raw.split("_") if len(p) >= 3)
    return out


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    return round(len(a & b) / len(a | b), 6)


def _is_pass_only_body(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Return True if function body consists solely of docstring(s), `pass`, or `...`."""
    stmts = fn_node.body
    if not stmts:
        return True
    for st in stmts:
        if isinstance(st, ast.Pass):
            continue
        if isinstance(st, ast.Expr) and isinstance(st.value, ast.Constant):
            if isinstance(st.value.value, str) or st.value.value is Ellipsis:
                continue
        return False
    return True


def _extract_ast_assert_ops(fn_node: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[list[str], bool, int | None]:
    """Deterministically classify AST assertion operators and check local assertion presence.

    Returns `(sorted_op_kinds, has_local_assertion, first_assert_line)`.
    """
    ops: set[str] = set()
    has_local = False
    first_ln: int | None = None

    def _mark(ln: int) -> None:
        nonlocal first_ln
        if first_ln is None or ln < first_ln:
            first_ln = ln

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Assert):
            has_local = True
            _mark(node.lineno)
            test = node.test
            if isinstance(test, ast.Compare) and test.ops:
                for op in test.ops:
                    if isinstance(op, ast.Eq):
                        # Detect exact count check: `x.count(...) == 1` or `len(...) == N`
                        lhs_call = (
                            isinstance(test.left, ast.Call)
                            and dotted_expr(test.left.func).rsplit(".", 1)[-1] in {"count", "len"}
                        )
                        ops.add("exact_count" if lhs_call else "equality")
                    elif isinstance(op, ast.NotEq):
                        ops.add("inequality")
                    elif isinstance(op, (ast.In, ast.NotIn)):
                        ops.add("membership")
                    elif isinstance(op, (ast.Is, ast.IsNot)):
                        ops.add("identity")
                    else:
                        ops.add("other")
            elif isinstance(test, ast.Call) and dotted_expr(test.func).rsplit(".", 1)[-1] == "isinstance":
                ops.add("isinstance_type")
            else:
                ops.add("other")
        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.context_expr, ast.Call):
                    leaf = dotted_expr(item.context_expr.func).rsplit(".", 1)[-1]
                    if leaf in {"raises", "assertRaises", "assertRaisesRegex"}:
                        has_local = True
                        _mark(node.lineno)
                        ops.add("raises_scope")
                    elif leaf in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                        has_local = True
                        _mark(node.lineno)
                        ops.add("warns_scope")
        elif isinstance(node, ast.Call):
            leaf = dotted_expr(node.func).rsplit(".", 1)[-1]
            if leaf.startswith("assert") or leaf in {"compare_figure", "check_figures_equal"}:
                has_local = True
                _mark(getattr(node, "lineno", fn_node.lineno))
                low = leaf.lower()
                if "in" in low and low in {"assertin", "assertnotin"}:
                    ops.add("membership")
                elif "count" in low:
                    ops.add("exact_count")
                elif "isinstance" in low:
                    ops.add("isinstance_type")
                elif "equal" in low:
                    ops.add("equality")
                elif "raises" in low:
                    ops.add("raises_scope")
                elif "warns" in low:
                    ops.add("warns_scope")
                else:
                    ops.add("helper_call")

    return sorted(ops), has_local, first_ln


def _extract_case_table_profile(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_node: ast.ClassDef | None,
) -> dict[str, Any]:
    """Deterministically inspect test case organization (parametrize / explicit list / loop / repeated asserts)."""
    # 1. Check @parametrize decorators on method or enclosing class
    all_decs = [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
    for dec in all_decs:
        if isinstance(dec, ast.Call) and dotted_expr(dec.func).rsplit(".", 1)[-1] == "parametrize" and len(dec.args) >= 2:
            a1 = dec.args[1]
            if isinstance(a1, (ast.List, ast.Tuple)):
                n_rows = len(a1.elts)
                return {
                    "case_table_owner": "parametrize_table",
                    "case_rows_known": n_rows,
                    "case_rows_truncated": n_rows > 16,
                    "ref_line": dec.lineno,
                    "ref_end_line": getattr(dec, "end_lineno", dec.lineno) or dec.lineno,
                }
            return {
                "case_table_owner": "parametrize_table",
                "case_rows_known": None,
                "case_rows_truncated": True,
                "ref_line": dec.lineno,
                "ref_end_line": getattr(dec, "end_lineno", dec.lineno) or dec.lineno,
            }

    # 2. Check explicit case list iterated in a `for` loop (`cases = [...] ; for ... in cases:` or `for ... in [...]:`)
    local_seq_lens: dict[str, tuple[int, int, int]] = {}
    for st in fn_node.body:
        if isinstance(st, ast.Assign) and isinstance(st.value, (ast.List, ast.Tuple)):
            if len(st.value.elts) >= 2:
                for tgt in st.targets:
                    if isinstance(tgt, ast.Name):
                        local_seq_lens[tgt.id] = (
                            len(st.value.elts),
                            st.lineno,
                            getattr(st, "end_lineno", st.lineno) or st.lineno,
                        )
    for st in ast.walk(fn_node):
        if isinstance(st, ast.For):
            if isinstance(st.iter, (ast.List, ast.Tuple)) and len(st.iter.elts) >= 2:
                return {
                    "case_table_owner": "explicit_case_list",
                    "case_rows_known": len(st.iter.elts),
                    "case_rows_truncated": False,
                    "ref_line": st.lineno,
                    "ref_end_line": getattr(st, "end_lineno", st.lineno) or st.lineno,
                }
            if isinstance(st.iter, ast.Name) and st.iter.id in local_seq_lens:
                n_rows, sl, el = local_seq_lens[st.iter.id]
                return {
                    "case_table_owner": "explicit_case_list",
                    "case_rows_known": n_rows,
                    "case_rows_truncated": False,
                    "ref_line": sl,
                    "ref_end_line": el,
                }
            return {
                "case_table_owner": "input_loop",
                "case_rows_known": None,
                "case_rows_truncated": True,
                "ref_line": st.lineno,
                "ref_end_line": getattr(st, "end_lineno", st.lineno) or st.lineno,
            }

    # 3. Repeated assertions (>= 3)
    assert_cnt = sum(
        1 for n in ast.walk(fn_node)
        if isinstance(n, ast.Assert)
        or (isinstance(n, ast.Call) and dotted_expr(n.func).rsplit(".", 1)[-1].startswith("assert"))
    )
    if assert_cnt >= 3:
        return {
            "case_table_owner": "repeated_assertions",
            "case_rows_known": assert_cnt,
            "case_rows_truncated": False,
            "ref_line": fn_node.lineno,
            "ref_end_line": getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno,
        }

    return {
        "case_table_owner": "single_case",
        "case_rows_known": 1,
        "case_rows_truncated": False,
        "ref_line": fn_node.lineno,
        "ref_end_line": getattr(fn_node, "end_lineno", fn_node.lineno) or fn_node.lineno,
    }


def _extract_warning_capture_mode(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_node: ast.ClassDef | None,
) -> tuple[str, int | None]:
    """Deterministically detect local warning capture mechanism."""
    all_decs = [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
    for dec in all_decs:
        dec_t = dec.func if isinstance(dec, ast.Call) else dec
        if dotted_expr(dec_t).rsplit(".", 1)[-1] == "filterwarnings":
            return "filterwarnings_mark", getattr(dec, "lineno", fn_node.lineno)

    for node in ast.walk(fn_node):
        if isinstance(node, ast.Call):
            leaf = dotted_expr(node.func).rsplit(".", 1)[-1]
            if leaf in {"warns", "assertWarns", "assertWarnsRegex", "deprecated_call"}:
                return "pytest_warns", getattr(node, "lineno", fn_node.lineno)
            if leaf in {"catch_warnings", "simplefilter", "filterwarnings"}:
                return "catch_warnings_or_recwarn", getattr(node, "lineno", fn_node.lineno)

    arg_names = {a.arg for a in fn_node.args.args}
    if "recwarn" in arg_names:
        return "catch_warnings_or_recwarn", fn_node.lineno
    return "none", None


def _method_owns_literal_input(
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef,
    cls_node: ast.ClassDef | None,
) -> bool:
    """Return True if method defines literal/container inputs in body or @parametrize."""
    all_decs = [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
    for dec in all_decs:
        if isinstance(dec, ast.Call) and dotted_expr(dec.func).rsplit(".", 1)[-1] == "parametrize":
            return True
    for st in fn_node.body:
        if isinstance(st, ast.Assign):
            if isinstance(st.value, (ast.Constant, ast.List, ast.Tuple, ast.Dict, ast.Set)):
                return True
            if isinstance(st.value, ast.Call) and any(
                isinstance(a, (ast.Constant, ast.List, ast.Tuple, ast.Dict))
                for a in [*st.value.args, *(kw.value for kw in st.value.keywords)]
            ):
                return True
    return False


def extract_d_layer_structural_features(
    *,
    index: RepoSourceIndex,
    bundle: TaskEvidenceBundle,
    task_markdown: str,
    canonical_p0: list[str],
    model_profile: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract deterministic B0 + Pack A + Pack B features and evidence refs for every candidate in `D`.

    Returns `(feature_rows, evidence_ref_rows)`.
    """
    p0_set = set(canonical_p0)
    p0_files = {cid.split("::", 1)[0] for cid in p0_set if "::" in cid}

    # Aggregate P0 structural profile purely from base index + bundle (zero oracle)
    p0_called_leaves: set[str] = set()
    for pid in p0_set:
        tm = index.tests_by_id.get(pid)
        if tm:
            p0_called_leaves.update(x.lower() for x in (tm.get("called_leaves") or []))
    groups_by_id = {g.test_id: g for g in bundle.groups}
    p0_assert_dims: set[str] = set()
    p0_target_callees: set[str] = set()
    for pid in p0_set:
        pg = groups_by_id.get(pid)
        if not pg:
            continue
        for f in pg.facts:
            if f.category == "02_RESULT_ASSERTION":
                p0_assert_dims.update(f.relation.get("observed_dimensions") or [])
            elif f.category == "01_CALL_ARGS" and f.relation.get("callee"):
                p0_target_callees.add(str(f.relation["callee"]).rsplit(".", 1)[-1].lower())

    # Public task clues (weak NLP flags strictly prefixed `b_nlp_clue_*`)
    clue_tokens = _norm_tokens(
        " ".join(
            [x["symbol"] for x in (bundle.clues.get("explicit_symbols") or [])]
            + [x["param"] for x in (bundle.clues.get("explicit_kwargs") or [])]
            + list(bundle.clues.get("keywords") or [])[:24]
        )
    )
    task_kwarg_names = {x["param"] for x in (bundle.clues.get("explicit_kwargs") or [])}
    nlp_default = bool(_DEFAULT_CLUE_RE.search(task_markdown))
    nlp_deprec = bool(_DEPRECATION_CLUE_RE.search(task_markdown))
    nlp_guard = bool(_GUARD_CLUE_RE.search(task_markdown))

    pool_rank_map = {tid: rank for rank, tid in enumerate(bundle.candidate_pool_ids, start=1)}

    # Precompute target callees per (file, test_id) across D for `a_same_axis_sibling_count`
    file_callee_to_tests: dict[tuple[str, str], set[str]] = {}
    for g in bundle.groups:
        callees = {
            str(f.relation["callee"]).rsplit(".", 1)[-1].lower()
            for f in g.facts
            if f.category == "01_CALL_ARGS" and f.relation.get("callee")
        }
        for cl in callees:
            file_callee_to_tests.setdefault((g.rel_path, cl), set()).add(g.test_id)

    # Parse AST once per distinct file in D
    ast_cache: dict[str, ast.Module | None] = {}
    for g in bundle.groups:
        if g.rel_path in ast_cache:
            continue
        fpath = index.repo_root / g.rel_path
        if not fpath.is_file():
            ast_cache[g.rel_path] = None
            continue
        try:
            ast_cache[g.rel_path] = ast.parse(fpath.read_bytes().decode("utf-8", errors="replace"))
        except SyntaxError:
            ast_cache[g.rel_path] = None

    feature_rows: list[dict[str, Any]] = []
    evidence_ref_rows: list[dict[str, Any]] = []

    for deep_rank, g in enumerate(bundle.groups, start=1):
        tid = g.test_id
        rel_path = g.rel_path
        fsha = index.file_hashes.get(rel_path, "")
        ep_set = set(g.entry_paths)

        def _add_ref(feature_key: str, r_path: str, s_ln: int, e_ln: int, role: str) -> None:
            r_sha = index.file_hashes.get(r_path, "")
            evidence_ref_rows.append({
                "model_profile": model_profile,
                "task_id": bundle.task_id,
                "test_id": tid,
                "feature_key": feature_key,
                "path": r_path,
                "start_line": int(s_ln),
                "end_line": int(e_ln),
                "file_sha256": r_sha,
                "role": role,
                "rule_version": FEATURE_RULE_VERSION,
            })

        # --- B0: Existing baseline signals ---
        cat_counts = Counter(f.category for f in g.facts)
        res_counts = Counter(f.resolution for f in g.facts)
        has_flowing_boundary = any(
            f.category == "03_BOUNDARY_INPUT" and bool(f.relation.get("actually_flows_to_call"))
            for f in g.facts
        )
        tm = index.tests_by_id.get(tid) or {}
        cand_leaves = {x.lower() for x in (tm.get("called_leaves") or [])}
        p0_callee_overlap = _jaccard(cand_leaves, p0_called_leaves) if p0_called_leaves else 0.0

        # AST inspection of this method
        tree = ast_cache.get(rel_path)
        fn_node, cls_node = _find_ast_test_node(tree, g.qual_name) if tree is not None else (None, None)

        # --- Pack A: Deterministic AST test organization & behavior ownership ---
        call_facts = [f for f in g.facts if f.category == "01_CALL_ARGS"]
        has_exact_prod = any(
            "helper_forwarding" not in f.relation
            and f.resolution == "resolved"
            and any(sp.get("role") == "prod_signature" for sp in f.source_spans)
            for f in call_facts
        )
        has_direct_call = any("helper_forwarding" not in f.relation for f in call_facts)
        has_helper_fwd = any("helper_forwarding" in f.relation for f in call_facts)
        if has_exact_prod:
            a_target_call_match = "exact_prod_binding"
        elif has_direct_call:
            a_target_call_match = "callee_leaf_match"
        elif has_helper_fwd:
            a_target_call_match = "helper_forwarded"
        elif ep_set & {"path_a_symbol_name", "path_a_explicit_file", "path_a_module_stem", "path_c_bm25_lexical"}:
            a_target_call_match = "lexical_only"
        else:
            a_target_call_match = "none"

        if fn_node is not None:
            case_prof = _extract_case_table_profile(fn_node, cls_node)
            assert_ops, has_local_assert, first_assert_ln = _extract_ast_assert_ops(fn_node)
            owns_input = _method_owns_literal_input(fn_node, cls_node)
            warn_mode, warn_ln = _extract_warning_capture_mode(fn_node, cls_node)
            pass_body = _is_pass_only_body(fn_node)
            has_any_guard_dec = any(
                dotted_expr(d.func if isinstance(d, ast.Call) else d).rsplit(".", 1)[-1]
                in {"skip", "skipif", "xfail", "skipIf", "skipUnless", "skipUnlessDBFeature"}
                for d in [*(cls_node.decorator_list if cls_node else []), *fn_node.decorator_list]
            )
            _add_ref("a_case_table_owner", rel_path, case_prof["ref_line"], case_prof["ref_end_line"], "case_table")
            if first_assert_ln is not None:
                _add_ref("a_assert_op_kinds", rel_path, first_assert_ln, first_assert_ln, "assertion")
            if warn_ln is not None:
                _add_ref("b_warning_capture_mode", rel_path, warn_ln, warn_ln, "warning_capture")
        else:
            case_prof = {
                "case_table_owner": "unknown",
                "case_rows_known": None,
                "case_rows_truncated": False,
            }
            assert_ops = []
            has_local_assert = False
            owns_input = False
            warn_mode = "none"
            pass_body = False
            has_any_guard_dec = False

        has_helper_or_cb_assert = any(
            any(k in ("helper_assert", "callback") for k in (f.relation.get("assert_kinds") or []))
            for f in g.facts if f.category == "02_RESULT_ASSERTION"
        )
        shared_check_only = (not has_local_assert) and has_helper_or_cb_assert

        cand_target_callees = {
            str(f.relation["callee"]).rsplit(".", 1)[-1].lower()
            for f in call_facts if f.relation.get("callee")
        }
        sib_set: set[str] = set()
        for cl in cand_target_callees:
            sib_set.update(file_callee_to_tests.get((rel_path, cl), set()))
        sib_set.discard(tid)
        same_axis_sibling_count = len(sib_set)

        cand_assert_dims = {
            d for f in g.facts if f.category == "02_RESULT_ASSERTION"
            for d in (f.relation.get("observed_dimensions") or [])
        }
        p0_uncovered_callee = bool(p0_set and cand_target_callees and (cand_target_callees - p0_target_callees))
        p0_uncovered_assert_dim = bool(p0_set and cand_assert_dims and (cand_assert_dims - p0_assert_dims))
        p0_uncovered_axis = p0_uncovered_callee or p0_uncovered_assert_dim

        # --- Pack B: Deterministic AST argument binding, warnings, and local guards ---
        binding_modes_seen: set[str] = set()
        has_omitted_default = False
        has_omitted_task_kwarg = False
        has_explicit_task_kwarg = False
        resolutions_01: set[str] = set()

        for f in call_facts:
            resolutions_01.add(f.resolution)
            rel = f.relation
            if "helper_forwarding" in rel:
                continue
            omitted_names = set(rel.get("omitted_default_names") or [])
            if omitted_names:
                has_omitted_default = True
                binding_modes_seen.add("omitted_default")
                if omitted_names & task_kwarg_names:
                    has_omitted_task_kwarg = True
            for tb in (rel.get("typed_bindings") or []):
                mode = tb.get("mode")
                pname = tb.get("param")
                if mode == "keyword":
                    binding_modes_seen.add("explicit_keyword")
                    if pname in task_kwarg_names:
                        has_explicit_task_kwarg = True
                elif mode == "positional":
                    binding_modes_seen.add("explicit_positional")
                    if pname in task_kwarg_names:
                        has_explicit_task_kwarg = True
                elif mode == "star_kwargs":
                    binding_modes_seen.add("star_kwargs_known")
            for sk in (rel.get("star_kwargs") or []):
                if sk.get("resolution") != "resolved":
                    binding_modes_seen.add("star_kwargs_unknown")
            if f.source_spans:
                sp0 = f.source_spans[0]
                _add_ref("b_arg_binding_mode", sp0["path"], sp0["start_line"], sp0["end_line"], "callsite")

        if not binding_modes_seen:
            b_arg_binding_mode = "none"
        elif len(binding_modes_seen) == 1:
            b_arg_binding_mode = next(iter(binding_modes_seen))
        else:
            b_arg_binding_mode = "mixed"

        direct_call_count = sum(1 for f in call_facts if "helper_forwarding" not in f.relation)
        b_multi_callsite_mix = direct_call_count >= 2 and len(binding_modes_seen) >= 2

        if not resolutions_01:
            b_receiver_resolution = "none"
        elif "resolved" in resolutions_01:
            b_receiver_resolution = "resolved"
        elif "ambiguous" in resolutions_01:
            b_receiver_resolution = "ambiguous"
        else:
            b_receiver_resolution = "unresolved"

        guard_facts = [f for f in g.facts if f.category == "04_BYPASS_ENV_GUARD"]
        if not guard_facts:
            b_guard_applies = "none"
            b_fixture_scope_match = "none"
        else:
            gkinds = {str(f.relation.get("guard_kind") or "") for f in guard_facts}
            if any(f.relation.get("mark_alias") and f.relation.get("fixture_definition") for f in guard_facts):
                b_guard_applies = "mark_alias_fixture"
            elif any(k in ("fixture_skip", "fixture_xfail", "fixture_guard") for k in gkinds):
                b_guard_applies = "fixture_guard"
            elif any(k in ("importorskip", "inline_skip") for k in gkinds):
                b_guard_applies = "inline_guard"
            else:
                b_guard_applies = "direct_decorator"

            has_fx_span = any(
                sp.get("role") == "fixture_guard" for f in guard_facts for sp in f.source_spans
            )
            if has_fx_span:
                b_fixture_scope_match = (
                    "resolved_local_or_conftest"
                    if any(f.resolution == "resolved" for f in guard_facts)
                    else "ambiguous"
                )
            else:
                b_fixture_scope_match = "none"
            for gf in guard_facts[:2]:
                if gf.source_spans:
                    sp0 = gf.source_spans[0]
                    _add_ref("b_guard_applies", sp0["path"], sp0["start_line"], sp0["end_line"], str(sp0.get("role") or "guard"))

        b_pass_body_with_guard = bool(pass_body and (has_any_guard_dec or bool(guard_facts)))
        if b_pass_body_with_guard:
            _add_ref("b_pass_body_with_guard", rel_path, g.decorator_start_line, g.end_lineno, "pass_guard_override")

        row: dict[str, Any] = {
            "rule_version": FEATURE_RULE_VERSION,
            "model_profile": model_profile,
            "task_id": bundle.task_id,
            "test_id": tid,
            "tree_sha256": bundle.tree_sha256,
            # B0 baseline signals
            "raw_deep_rank": deep_rank,
            "pool_rank": pool_rank_map.get(tid),
            "raw_score": float(g.score),
            "in_p0": tid in p0_set,
            "ep_symbol_call": "path_a_symbol_call" in ep_set,
            "ep_explicit_file": "path_a_explicit_file" in ep_set,
            "ep_module_stem": "path_a_module_stem" in ep_set,
            "ep_symbol_name": "path_a_symbol_name" in ep_set,
            "ep_boundary_literal": "path_b_boundary_literal" in ep_set,
            "ep_kwarg": "path_b_kwarg" in ep_set,
            "ep_literal": "path_b_literal" in ep_set,
            "ep_env_guard": "path_b_env_guard" in ep_set,
            "ep_exception": "path_b_exception" in ep_set,
            "ep_bm25_lexical": "path_c_bm25_lexical" in ep_set,
            "fact_count_01": int(cat_counts.get("01_CALL_ARGS", 0)),
            "fact_count_02": int(cat_counts.get("02_RESULT_ASSERTION", 0)),
            "fact_count_03": int(cat_counts.get("03_BOUNDARY_INPUT", 0)),
            "fact_count_04": int(cat_counts.get("04_BYPASS_ENV_GUARD", 0)),
            "cat_count": len(g.matched_categories),
            "resolved_fact_count": int(res_counts.get("resolved", 0)),
            "ambiguous_fact_count": int(res_counts.get("ambiguous", 0)),
            "has_flowing_boundary": has_flowing_boundary,
            "has_mock_interception": g.mock_interception_warning is not None,
            "path_clue_jaccard": _jaccard(_norm_tokens(rel_path), clue_tokens),
            "qualname_clue_jaccard": _jaccard(_norm_tokens(g.qual_name), clue_tokens),
            "p0_same_file": rel_path in p0_files,
            "p0_callee_overlap_ratio": p0_callee_overlap,
            # Pack A (deterministic AST test organization & ownership)
            "a_target_call_match": a_target_call_match,
            "a_case_table_owner": case_prof["case_table_owner"],
            "a_case_rows_known": case_prof["case_rows_known"],
            "a_case_rows_truncated": bool(case_prof["case_rows_truncated"]),
            "a_same_axis_sibling_count": same_axis_sibling_count,
            "a_local_assertion": has_local_assert,
            "a_shared_check_only": shared_check_only,
            "a_method_owns_input": owns_input,
            "a_assert_op_kinds": assert_ops,
            "a_has_membership_assert": "membership" in assert_ops,
            "a_has_exact_count_assert": "exact_count" in assert_ops,
            "a_has_equality_assert": "equality" in assert_ops,
            "a_has_type_assert": "isinstance_type" in assert_ops,
            "a_p0_uncovered_callee": p0_uncovered_callee,
            "a_p0_uncovered_assert_dim": p0_uncovered_assert_dim,
            "a_p0_uncovered_axis": p0_uncovered_axis,
            # Pack B (deterministic AST argument binding, warnings & local guards)
            "b_arg_binding_mode": b_arg_binding_mode,
            "b_has_omitted_default": has_omitted_default,
            "b_has_omitted_task_kwarg": has_omitted_task_kwarg,
            "b_has_explicit_task_kwarg": has_explicit_task_kwarg,
            "b_multi_callsite_mix": b_multi_callsite_mix,
            "b_receiver_resolution": b_receiver_resolution,
            "b_warning_capture_mode": warn_mode,
            "b_guard_applies": b_guard_applies,
            "b_fixture_scope_match": b_fixture_scope_match,
            "b_pass_body_with_guard": b_pass_body_with_guard,
            "b_nlp_clue_default_mention": nlp_default,
            "b_nlp_clue_deprecation_warning": nlp_deprec,
            "b_nlp_clue_guard_or_skip": nlp_guard,
        }
        feature_rows.append(row)

    return feature_rows, evidence_ref_rows
