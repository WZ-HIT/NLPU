"""v5.2 Phase 1 (T12c): Method-level static necessity verifier for proposed Stage-2 additions.

Evaluates each candidate `m` in `valid_add` (`P1 \\ P0`) individually against purely public,
pre-task `base` repository AST evidence and `task.md` clues (zero benchmark repo names,
zero PR numbers, zero gold labels):

1. Preserves surgical 1-2 method additions (`len(valid_add) < batch_threshold`) by default,
   recording full per-method necessity diagnostics.
2. When a task proposes a batch expansion (`len(valid_add) >= batch_threshold`, default 3),
   verifies each method `m` individually across three structural dimensions:
   - `direct_target_binding`: `m` (or its 1-hop same-file helper) directly calls an explicit
     target symbol from `task.md`, is explicitly named in `task.md`, or has resolved production
     target binding (`exact_prod_binding`, `callee_leaf_match`, `helper_forwarded`).
   - `specific_contract_coupling`: `m` binds an explicit task kwarg/omitted default, checks an
     explicit task exception/warning, owns a `@pytest.mark.parametrize` / case table (`in-place
     table extension`), hits a non-trivial rendered Repo structural fact (`F_INPUT_*`,
     `F_OWNERSHIP_*`), or covers an assertion/callee dimension uncovered by `P0`.
   - `redundant_same_file_sibling`: `m` belongs to a large same-file batch (`>= same_file_cluster_min`)
     where `P0` ALREADY localized tests in that exact file (`rel_path in p0_files`), and `m`
     contributes zero new target symbol call, zero explicit test-name match, and zero uncovered
     callee/kwarg/exception beyond `P0`'s existing coverage in that file.
"""
from __future__ import annotations

import ast
from collections import Counter
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
import warnings

from .task_clues import TaskClues

ADDITION_VERIFIER_VERSION = "v52-method-addition-verifier-v1.2"


@dataclass
class MethodAdditionVerdict:
    test_id: str
    accepted: bool
    necessity_score: float
    reason_code: str
    in_d_pool: bool
    in_top8_displayed: bool
    direct_target_binding: bool
    specific_contract_coupling: bool
    in_place_param_or_helper: bool
    uncovered_vs_p0: bool
    same_file_as_p0: bool
    same_file_add_count: int
    redundant_same_file_sibling: bool
    task_contract_coupling: bool = False
    true_param_or_shared_helper: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _extract_test_ast_Map(source_index: dict[str, Any]) -> dict[str, dict[str, Any]]:
    by_id = source_index.get("tests_by_id")
    if isinstance(by_id, dict) and by_id:
        return by_id
    return {str(t["test_id"]): t for t in (source_index.get("all_tests") or []) if "test_id" in t}


def _called_leaves_with_1hop_helpers(
    test_rec: dict[str, Any] | None,
    test_files: dict[str, dict[str, Any]],
) -> set[str]:
    if not test_rec:
        return set()
    out = {str(x).lower() for x in (test_rec.get("called_leaves") or [])}
    t_helpers = (test_files.get(str(test_rec.get("rel_path") or "")) or {}).get("helpers") or {}
    cls_name = str(test_rec.get("class_name") or "")
    for lf in list(test_rec.get("called_leaves") or []):
        h_rec = t_helpers.get(lf) or (t_helpers.get(f"{cls_name}.{lf}") if cls_name else None)
        if h_rec:
            for h_lf in h_rec.get("called_leaves") or []:
                out.add(str(h_lf).lower())
    return out


def _call_leaf_name(func_node: ast.AST) -> str:
    if isinstance(func_node, ast.Name):
        return func_node.id
    if isinstance(func_node, ast.Attribute):
        return func_node.attr
    return ""


def _fn_has_subtest_or_case_loop(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Detect framework-invariant (`unittest` `subTest` or `for`-loop call+assert) multi-case table hosts."""
    for node in ast.walk(fn):
        if isinstance(node, ast.Call) and _call_leaf_name(node.func) == "subTest":
            return True
        if isinstance(node, ast.For):
            loop_has_call = False
            loop_has_assert = False
            for sub in ast.walk(node):
                if isinstance(sub, ast.Assert):
                    loop_has_assert = True
                elif isinstance(sub, ast.Call):
                    slf = _call_leaf_name(sub.func)
                    if slf.startswith("assert") or slf in {"raises", "warns", "deprecated_call", "subTest"}:
                        loop_has_assert = True
                    elif slf:
                        loop_has_call = True
            if loop_has_call and loop_has_assert:
                return True
    return False


def _has_parametrize_decorator(
    test_rec: dict[str, Any] | None,
    d_row: dict[str, Any] | None,
    *,
    repo_root: Path | None = None,
    ast_cache: dict[str, ast.Module | None] | None = None,
) -> bool:
    if d_row and str(d_row.get("a_case_table_owner") or "") in (
        "parametrize_table",
        "explicit_case_list",
    ):
        return True
    if test_rec:
        for dec in test_rec.get("decorators") or []:
            dec_s = str(dec).lower()
            if "parametrize" in dec_s or "data_provider" in dec_s:
                return True
        if repo_root is not None:
            rel_p = str(test_rec.get("rel_path") or "")
            l_start = int(test_rec.get("lineno") or 0)
            l_end = int(test_rec.get("end_lineno") or l_start)
            leaf = str(test_rec.get("leaf") or "")
            if rel_p and l_start > 0:
                cache = ast_cache if ast_cache is not None else {}
                if rel_p not in cache:
                    fpath = repo_root / rel_p
                    if fpath.is_file():
                        try:
                            with warnings.catch_warnings():
                                warnings.simplefilter("ignore", SyntaxWarning)
                                cache[rel_p] = ast.parse(fpath.read_text(encoding="utf-8", errors="replace"))
                        except (OSError, SyntaxError):
                            cache[rel_p] = None
                    else:
                        cache[rel_p] = None
                mod = cache.get(rel_p)
                if mod is not None:
                    for node in ast.walk(mod):
                        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            if node.lineno == l_start or (leaf and node.name == leaf and abs(node.lineno - l_start) <= 5 and (node.end_lineno or node.lineno) == l_end):
                                if _fn_has_subtest_or_case_loop(node):
                                    return True
                                break
    return False


def verify_candidate_additions(
    *,
    canonical_p0: list[str],
    valid_add: list[str],
    task_clues: TaskClues,
    d_features_by_id: dict[str, dict[str, Any]],
    displayed_candidate_ids: list[str],
    rendered_repo_facts: list[dict[str, Any]],
    source_index: dict[str, Any],
    repo_root: Path | None = None,
    batch_threshold: int = 3,
    same_file_cluster_min: int = 3,
    min_batch_necessity_score: float = 1.0,
    suppress_redundant_same_file_cluster: bool = True,
) -> tuple[list[str], list[MethodAdditionVerdict]]:
    """Verify each proposed addition in `valid_add` and return `(verified_add, verdicts)`."""
    p0_set = set(canonical_p0)
    dedup_adds = [cid for cid in valid_add if cid not in p0_set]
    if not dedup_adds:
        return [], []

    tests_by_id = _extract_test_ast_Map(source_index)
    test_files = source_index.get("test_files") or {}
    disp_set = set(displayed_candidate_ids)
    eff_repo_root = repo_root or (Path(str(source_index["repo_root"])) if source_index.get("repo_root") else None)
    ast_file_cache: dict[str, ast.Module | None] = {}

    # Non-trivial F_* candidate indices (1-based into displayed_candidate_ids).
    # All F_* templates describe repository/test structure independent of task.md,
    # so `task_contract_coupling` relies strictly on task-bound AST clues while
    # legacy `specific_contract_coupling` preserves `nontrivial_disp_ids`.
    nontrivial_disp_ids: set[str] = set()
    for f in rendered_repo_facts or []:
        tid_f = str(f.get("template_id") or "")
        if tid_f and tid_f != "F_ASSERT_OPS":
            for c_idx in f.get("candidate_indices") or []:
                idx0 = int(c_idx) - 1
                if 0 <= idx0 < len(displayed_candidate_ids):
                    nontrivial_disp_ids.add(displayed_candidate_ids[idx0])

    # Extract explicit clues from public task.md
    explicit_all_leaves: set[str] = set()
    explicit_test_leaves: set[str] = set()
    for s in task_clues.explicit_symbols:
        lf = str(s.get("symbol") or "").rsplit(".", 1)[-1]
        if lf:
            if lf.startswith("test_") or lf.startswith("Test"):
                explicit_test_leaves.add(lf.lower())
            else:
                explicit_all_leaves.add(lf.lower())
    for st in task_clues.inferred_symbol_stems:
        stem = str(st.get("stem") or st.get("symbol") or "").lower()
        if stem:
            explicit_all_leaves.add(stem)

    explicit_kwargs = {str(k.get("param") or "").lower() for k in task_clues.explicit_kwargs if k.get("param")}
    explicit_excs = {
        str(e.get("name") or e.get("exception") or "").lower()
        for e in task_clues.exceptions_and_warnings
        if (e.get("name") or e.get("exception"))
    }
    explicit_paths = {str(p.get("path") or "") for p in task_clues.explicit_paths if p.get("path")}

    # What P0 already covers per file and globally
    p0_files = {cid.split("::", 1)[0] for cid in p0_set if "::" in cid}
    p0_leaves_by_file: dict[str, set[str]] = {}
    for cid in p0_set:
        fp = cid.split("::", 1)[0]
        p0_leaves_by_file.setdefault(fp, set()).update(
            _called_leaves_with_1hop_helpers(tests_by_id.get(cid), test_files)
        )

    add_file_counts = Counter(cid.split("::", 1)[0] for cid in dedup_adds)
    is_batch_mode = len(dedup_adds) >= batch_threshold

    verdicts: list[MethodAdditionVerdict] = []
    verified_add: list[str] = []

    for cid in dedup_adds:
        fp = cid.split("::", 1)[0]
        method_leaf = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
        d_row = d_features_by_id.get(cid)
        t_rec = tests_by_id.get(cid)
        in_d = d_row is not None
        in_top8 = cid in disp_set

        called_lvs = _called_leaves_with_1hop_helpers(t_rec, test_files)
        target_leaf_hits = called_lvs & explicit_all_leaves
        explicit_name_hit = (method_leaf in explicit_test_leaves) or any(
            fp.endswith(ep) for ep in explicit_paths if ep
        )

        d_direct = bool(d_row) and (
            bool(d_row.get("ep_symbol_call"))
            or bool(d_row.get("ep_explicit_file"))
            or str(d_row.get("a_target_call_match") or "") in (
                "exact_prod_binding",
                "callee_leaf_match",
                "helper_forwarded",
            )
        )
        direct_binding = bool(d_direct or target_leaf_hits or explicit_name_hit)

        t_kwargs = {str(k).lower() for k in ((t_rec or {}).get("kw_names") or [])}
        t_excs = {str(x).lower() for x in ((t_rec or {}).get("raises_warns") or [])}
        ast_kw_or_exc_hit = bool((t_kwargs & explicit_kwargs) or (t_excs & (explicit_excs | explicit_all_leaves)))

        d_coupling = bool(d_row) and (
            bool(d_row.get("ep_kwarg"))
            or bool(d_row.get("b_has_explicit_task_kwarg"))
            or bool(d_row.get("b_has_omitted_task_kwarg"))
            or bool(d_row.get("ep_exception"))
            or bool(d_row.get("ep_boundary_literal"))
            or bool(d_row.get("has_flowing_boundary"))
        )
        true_param_or_helper = bool(
            _has_parametrize_decorator(t_rec, d_row, repo_root=eff_repo_root, ast_cache=ast_file_cache)
            or (d_row and bool(d_row.get("a_shared_check_only")))
        )
        in_place_param_or_helper = bool(
            true_param_or_helper
            or (cid in nontrivial_disp_ids)
        )

        # Uncovered dimension relative to P0
        p0_file_lvs = p0_leaves_by_file.get(fp, set())
        new_target_leaf_vs_p0_file = bool(target_leaf_hits - p0_file_lvs)
        d_uncovered = bool(d_row) and (
            bool(d_row.get("a_p0_uncovered_callee"))
            or bool(d_row.get("a_p0_uncovered_assert_dim"))
            or (not p0_set)
        )
        uncovered_vs_p0 = bool(d_uncovered or new_target_leaf_vs_p0_file or (not p0_set))

        task_contract_coupling = bool(
            d_coupling or ast_kw_or_exc_hit or explicit_name_hit
        )
        specific_coupling = bool(
            task_contract_coupling or (cid in nontrivial_disp_ids)
        )

        # Also check callee overlap with P0 when task.md has zero explicit code symbols (e.g. 1C cross-module sweep)
        all_p0_leaves = set().union(*p0_leaves_by_file.values()) if p0_leaves_by_file else set()
        shares_p0_callee = bool(not explicit_all_leaves and all_p0_leaves and (called_lvs & all_p0_leaves))

        same_file_p0 = fp in p0_files
        sf_count = int(add_file_counts[fp])
        mean_adds_per_file = len(dedup_adds) / max(1, len(add_file_counts))
        is_same_file_flood = bool(
            (same_file_p0 and sf_count >= same_file_cluster_min)
            or (sf_count >= 2 * same_file_cluster_min)
            or (sf_count >= same_file_cluster_min and mean_adds_per_file >= float(same_file_cluster_min))
        )

        # Redundant combinatorial sibling cluster check:
        # Fires when Stage-2 floods >= same_file_cluster_min sibling methods from a SINGLE test file,
        # and this method lacks individual contract differentiation (no explicit test-name mention,
        # no explicit task kwarg/exception/flowing-boundary coupling, and if P0 already covers this
        # file, no new target callee leaf beyond P0's existing coverage in that file).
        has_individual_differentiation = bool(
            explicit_name_hit
            or ast_kw_or_exc_hit
            or (d_row and (
                bool(d_row.get("ep_kwarg"))
                or bool(d_row.get("b_has_explicit_task_kwarg"))
                or bool(d_row.get("ep_exception"))
                or bool(d_row.get("ep_boundary_literal"))
                or bool(d_row.get("has_flowing_boundary"))
                or (not same_file_p0 and str(d_row.get("a_target_call_match") or "") == "exact_prod_binding")
                or (same_file_p0 and bool(d_row.get("a_p0_uncovered_callee")))
            ))
            or (same_file_p0 and new_target_leaf_vs_p0_file)
        )
        redundant_sibling = bool(
            suppress_redundant_same_file_cluster
            and is_same_file_flood
            and not has_individual_differentiation
        )

        # Compute transparent additive method necessity score
        score = 0.0
        if direct_binding or shares_p0_callee:
            score += 1.0
        if specific_coupling:
            score += 0.8
        if in_place_param_or_helper and (direct_binding or shares_p0_callee or in_d):
            score += 0.5
        if uncovered_vs_p0 and (direct_binding or shares_p0_callee):
            score += 0.4
        if in_top8 and (direct_binding or in_d):
            score += 0.3
        if not is_same_file_flood and (in_d or shares_p0_callee):
            score += 0.5
        if redundant_sibling:
            score -= 2.0

        if not is_batch_mode or not is_same_file_flood:
            accepted = True
            reason = (
                "surgical_small_add_preserved"
                if not is_batch_mode
                else "accepted_cross_file_surgical_selection"
            )
        else:
            if redundant_sibling:
                accepted = False
                reason = "rejected_same_file_sibling_flood"
            elif score >= min_batch_necessity_score:
                accepted = True
                reason = "accepted_verified_batch_member"
            else:
                accepted = False
                reason = "rejected_insufficient_method_static_necessity"

        if accepted:
            verified_add.append(cid)

        verdicts.append(
            MethodAdditionVerdict(
                test_id=cid,
                accepted=accepted,
                necessity_score=round(score, 4),
                reason_code=reason,
                in_d_pool=in_d,
                in_top8_displayed=in_top8,
                direct_target_binding=direct_binding,
                specific_contract_coupling=specific_coupling,
                in_place_param_or_helper=in_place_param_or_helper,
                uncovered_vs_p0=uncovered_vs_p0,
                same_file_as_p0=same_file_p0,
                same_file_add_count=sf_count,
                redundant_same_file_sibling=redundant_sibling,
                task_contract_coupling=task_contract_coupling,
                true_param_or_shared_helper=true_param_or_helper,
            )
        )

    return verified_add, verdicts
