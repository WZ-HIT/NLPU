"""v5.3 Phase 0: Baseline seal parity audit, joint 16-task pilot sampler, and P0/P1/P2 formalizability census.

Strictly offline (`live_model_calls_made == 0`). Performs three zero-leakage audits:
1. Baseline & Seal Parity Verification:
   - Audits `Native@250k` (`v51-train-stage1-20261216-v1`) and `T10b R(250k+120k)`
     (`v515-t10b-full-q9AwhXoR/handoff-full/sealed`) across `deepseek-flash` and `glm-5-3-flash`:
     verifies `task_md_sha256` & `base_sha` cross-model identity across all 197 tasks,
     sealed counts (`197` DS / `196` GLM, identifying unsealed `P0` tasks), zero `canonical_p0`
     drift between `Native` and `R`, and exact `R` fallback counts (`1` DS / `9` GLM).
2. Cross-Model Joint 16-Task Pilot Sampling (Problem 5.4 Fix):
   - Reproduces exact cross-model `Native P0` contingency tables on the 155 shared positive tasks
     (`19` both-empty, `17` DS-empty/GLM-nonempty, `7` DS-nonempty/GLM-empty, `112` both-nonempty;
     zero-target `train_pos157` task isolated separately) and 40 negative tasks
     (`23` both-empty, `7` DS-empty/GLM-nonempty, `4` DS-nonempty/GLM-empty, `6` both-nonempty).
   - Deterministically samples the 16-task joint pilot (`4 + 4 + 4 + 2 + 2 = 16`) balanced across
     repositories via fixed SHA-256 seed `nlpu-v53-phase2-joint16-20261222`, without consulting any
     verifier hit or gold method match.
   - Public `pilot-16-ids.json` exports ONLY sorted/seeded `task_id` strings (zero partition or label tags).
3. Prior Static Formalizability Census (P0 / P1 / P2) on `Train-197`:
   - Scans public `task.md` behavioral cues and read-only base repository test ASTs (without running
     tests or importing benchmark packages) to report prior structural prevalence of P0, P1, and P2
     constructs across the full 197-task training benchmark.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import csv
import hashlib
import json
from pathlib import Path
import re
import sys
import tokenize
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json

DEFAULT_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1")
DEFAULT_T10B_SEALED_DIR = Path("/data2/wangzuohit/NLPU-experiments/v515-t10b-full-q9AwhXoR/handoff-full/sealed")
DEFAULT_TRAIN_LABELS = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json")
DEFAULT_PHASE0_OUT_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v53-phase0")

PILOT16_SEED = "nlpu-v53-phase2-joint16-20261222"
PRIMARY_MODELS: tuple[str, str] = ("deepseek-flash", "glm-5-3-flash")

_PORTABLE_TEST_RE = re.compile(
    r"(^|/)tests?/|(^|/)test_[^/]+\.py$|(^|/)[^/]+_test\.py$",
    re.IGNORECASE,
)
_STRING_CUE_RE = re.compile(
    r"\b(message|error\s+message|warning|prefix|suffix|substring|format|typo|string|repr|str)\b",
    re.IGNORECASE,
)
_DEFAULT_PARAM_CUE_RE = re.compile(
    r"\b(default|optional|parameter|argument|kwarg|keyword|omit|signature)\b",
    re.IGNORECASE,
)
_EXCEPTION_CUE_RE = re.compile(
    r"\b(raise[sd]?|ValueError|TypeError|KeyError|AttributeError|RuntimeError|Exception|Warning|DeprecationWarning|UserWarning)\b",
)
_MOCK_CALLBACK_CUE_RE = re.compile(
    r"\b(mock|monkeypatch|callback|errback|async|await| deferred|fixture)\b",
    re.IGNORECASE,
)
_CODE_TOKEN_RE = re.compile(r"`([A-Za-z_][A-Za-z0-9_.]{2,60})`")


def _task_repo(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}__{parts[1]}" if len(parts) >= 3 else parts[0]


def _dotted_name(node: ast.AST) -> str:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _is_literal_ast(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
        return _is_literal_ast(node.operand)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_literal_ast(e) for e in node.elts)
    if isinstance(node, ast.Dict):
        return all(
            (k is not None and _is_literal_ast(k) and _is_literal_ast(v))
            for k, v in zip(node.keys, node.values)
        )
    return False


def audit_baseline_seals(
    *,
    stage1_root: Path,
    t10b_sealed_dir: Path,
    models: tuple[str, ...] = PRIMARY_MODELS,
) -> dict[str, Any]:
    """Audit Stage-1 `Native@250k` and Stage-2 `T10b R(250k+120k)` seal consistency across models."""
    seals_by_model: dict[str, dict[str, dict[str, Any]]] = {}
    targets_by_model: dict[str, dict[str, dict[str, Any]]] = {}
    r_runs_by_model: dict[str, dict[str, dict[str, Any]]] = {}
    model_summaries: dict[str, dict[str, Any]] = {}

    for m in models:
        m_dir = stage1_root / m
        seals_path = m_dir / "native-train-seals.jsonl"
        if not seals_path.is_file():
            raise FileNotFoundError(f"Missing Stage-1 seals for {m}: {seals_path}")
        seals_rows = [json.loads(ln) for ln in seals_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        s_map: dict[str, dict[str, Any]] = {}
        for r in seals_rows:
            tid = str(r["task_id"])
            if tid in s_map:
                raise ValueError(f"Duplicate task_id {tid!r} in {seals_path}")
            s_map[tid] = r
        seals_by_model[m] = s_map

        t_map: dict[str, dict[str, Any]] = {}
        for sub, expected_ds in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            plan_p = m_dir / sub / "plan.json"
            if not plan_p.is_file():
                raise FileNotFoundError(f"Missing Stage-1 plan for {m}: {plan_p}")
            for tgt in read_json(plan_p).get("targets") or []:
                tid = str(tgt["task_id"])
                if tid in t_map:
                    raise ValueError(f"Duplicate target {tid!r} across Stage-1 plans for {m}")
                if s_map[tid]["dataset"] != expected_ds:
                    raise ValueError(f"Dataset mismatch for {m} {tid}: {s_map[tid]['dataset']} != {expected_ds}")
                t_map[tid] = tgt
        targets_by_model[m] = t_map

        r_path = t10b_sealed_dir / m / "paired-runs.jsonl"
        if not r_path.is_file():
            raise FileNotFoundError(f"Missing sealed T10b paired-runs.jsonl for {m}: {r_path}")
        r_rows = [json.loads(ln) for ln in r_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        r_map: dict[str, dict[str, Any]] = {}
        p0_mismatches: list[str] = []
        r_fallbacks = 0
        for row in r_rows:
            tid = str(row["task_id"])
            if tid in r_map:
                raise ValueError(f"Duplicate task_id {tid!r} in {r_path}")
            r_map[tid] = row
            s_rec = s_map.get(tid)
            if not s_rec or not s_rec.get("sealed"):
                p0_mismatches.append(f"{tid}:unsealed_in_stage1")
            elif list(row.get("canonical_p0") or []) != list(s_rec.get("canonical_p0") or []):
                p0_mismatches.append(f"{tid}:canonical_p0_drift")
            r_arm = (row.get("arms") or {}).get("R") or {}
            if r_arm.get("fallback_to_p0") is True:
                r_fallbacks += 1
        r_runs_by_model[m] = r_map

        sealed_ids = sorted(t for t, r in s_map.items() if r.get("sealed") is True)
        unsealed_ids = sorted(t for t, r in s_map.items() if r.get("sealed") is not True)
        if sorted(r_map.keys()) != sealed_ids:
            raise RuntimeError(f"{m}: T10b R task set ({len(r_map)}) != Stage-1 sealed set ({len(sealed_ids)})")
        if p0_mismatches:
            raise RuntimeError(f"{m}: Native vs R canonical_p0 mismatches: {p0_mismatches[:5]}")

        model_summaries[m] = {
            "total_planned_tasks": len(s_map),
            "native_sealed_count": len(sealed_ids),
            "native_unsealed_ids": unsealed_ids,
            "r_logical_arm_count": len(r_map),
            "r_fallback_count": r_fallbacks,
            "r_native_p0_mismatch_count": len(p0_mismatches),
            "native_seals_sha256": sha256_file(seals_path),
            "t10b_paired_runs_sha256": sha256_file(r_path),
        }

    # Verify cross-model input parity (base_sha & task_md_sha256) across all 197 tasks
    ref_m = models[0]
    ref_tids = sorted(targets_by_model[ref_m].keys())
    cross_model_mismatches: list[str] = []
    for m in models[1:]:
        if sorted(targets_by_model[m].keys()) != ref_tids:
            cross_model_mismatches.append(f"task_set_mismatch:{m}")
            continue
        for tid in ref_tids:
            t0 = targets_by_model[ref_m][tid]
            tm = targets_by_model[m][tid]
            if t0.get("base_sha") != tm.get("base_sha") or t0.get("task_md_sha256") != tm.get("task_md_sha256"):
                cross_model_mismatches.append(f"{m}:{tid}:input_hash_mismatch")

    if cross_model_mismatches:
        raise RuntimeError(f"Cross-model Stage-1 input parity failed: {cross_model_mismatches[:5]}")

    return {
        "models": model_summaries,
        "all_task_ids": ref_tids,
        "seals_by_model": seals_by_model,
        "targets_by_model": targets_by_model,
        "r_runs_by_model": r_runs_by_model,
        "cross_model_input_parity_passed": True,
    }


def _repo_balanced_draw(pool: list[str], n: int, seed_prefix: str) -> list[str]:
    """Deterministically draw `n` tasks from `pool`, interleaving across repositories via seeded SHA-256."""
    if len(pool) < n:
        raise ValueError(f"Pool size {len(pool)} < requested sample {n} for {seed_prefix}")

    def _hash_key(tid: str) -> str:
        return hashlib.sha256(f"{seed_prefix}|{tid}".encode("utf-8")).hexdigest()

    by_repo: dict[str, list[str]] = defaultdict(list)
    for tid in pool:
        by_repo[_task_repo(tid)].append(tid)
    for r in by_repo:
        by_repo[r].sort(key=_hash_key)

    # Order repositories deterministically by their top task's hash
    repo_order = sorted(by_repo.keys(), key=lambda r: _hash_key(f"repo|{r}|{by_repo[r][0]}"))
    selected: list[str] = []
    round_idx = 0
    while len(selected) < n:
        progressed = False
        for r in repo_order:
            if round_idx < len(by_repo[r]):
                selected.append(by_repo[r][round_idx])
                progressed = True
                if len(selected) == n:
                    break
        if not progressed:
            break
        round_idx += 1
    return sorted(selected)


def build_joint_pilot16_sample(
    *,
    seals_ds: dict[str, dict[str, Any]],
    seals_glm: dict[str, dict[str, Any]],
    zero_target_pos_ids: set[str],
    seed: str = PILOT16_SEED,
) -> dict[str, Any]:
    """Compute cross-model `Native P0` contingency tables and draw the 5-stratum 16-task joint pilot."""
    common_sealed = sorted(
        tid
        for tid, s_ds in seals_ds.items()
        if s_ds.get("sealed") is True and (seals_glm.get(tid) or {}).get("sealed") is True
    )

    pos_contingency: Counter[str] = Counter()
    neg_contingency: Counter[str] = Counter()
    pools: dict[str, list[str]] = {
        "pos_both_empty": [],
        "pos_disagree": [],
        "pos_both_nonempty": [],
        "neg_both_empty": [],
        "neg_both_nonempty": [],
    }

    for tid in common_sealed:
        if tid in zero_target_pos_ids:
            continue
        ds_dset = str(seals_ds[tid]["dataset"])
        ds_empty = len(seals_ds[tid].get("canonical_p0") or []) == 0
        glm_empty = len(seals_glm[tid].get("canonical_p0") or []) == 0
        cell = (
            "empty__empty"
            if (ds_empty and glm_empty)
            else (
                "empty__nonempty"
                if (ds_empty and not glm_empty)
                else ("nonempty__empty" if (not ds_empty and glm_empty) else "nonempty__nonempty")
            )
        )
        if ds_dset == "train_pos157":
            pos_contingency[cell] += 1
            if cell == "empty__empty":
                pools["pos_both_empty"].append(tid)
            elif cell in ("empty__nonempty", "nonempty__empty"):
                pools["pos_disagree"].append(tid)
            else:
                pools["pos_both_nonempty"].append(tid)
        elif ds_dset == "train_neg40":
            neg_contingency[cell] += 1
            if cell == "empty__empty":
                pools["neg_both_empty"].append(tid)
            elif cell == "nonempty__nonempty":
                pools["neg_both_nonempty"].append(tid)

    quotas = (
        ("pos_both_empty", 4),
        ("pos_disagree", 4),
        ("pos_both_nonempty", 4),
        ("neg_both_empty", 2),
        ("neg_both_nonempty", 2),
    )
    sampled_by_stratum: dict[str, list[str]] = {}
    all_selected: list[str] = []
    for stratum, q in quotas:
        chosen = _repo_balanced_draw(pools[stratum], q, f"{seed}::{stratum}")
        sampled_by_stratum[stratum] = chosen
        all_selected.extend(chosen)

    all_selected_sorted = sorted(all_selected)
    assert len(all_selected_sorted) == len(set(all_selected_sorted)) == 16

    return {
        "seed": seed,
        "common_sealed_total": len(common_sealed),
        "excluded_zero_target_pos_ids": sorted(zero_target_pos_ids),
        "shared_positive_total": sum(pos_contingency.values()),
        "shared_negative_total": sum(neg_contingency.values()),
        "positive_p0_contingency": dict(pos_contingency),
        "negative_p0_contingency": dict(neg_contingency),
        "pool_sizes": {k: len(v) for k, v in pools.items()},
        "sampled_by_stratum": sampled_by_stratum,
        "pilot_16_task_ids": all_selected_sorted,
    }


def _scan_test_file_ast_tiers(test_file: Path) -> dict[str, int]:
    """Scan one Python test file AST for P0 / P1 / P2 structural prevalence counts."""
    counts = {
        "test_methods": 0,
        "p0_string_assert_methods": 0,
        "p0_static_parametrize_methods": 0,
        "p0_count_return_exc_methods": 0,
        "p0_any_methods": 0,
        "p1_local_origin_chain_methods": 0,
        "p1_helper_or_marker_methods": 0,
        "p2_mock_callback_dyn_methods": 0,
    }
    try:
        with tokenize.open(test_file) as stream:
            src = stream.read()
        tree = ast.parse(src)
    except (OSError, UnicodeError, SyntaxError):
        return counts

    helper_defs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("test"):
            helper_defs.add(node.name)

    def _visit_fn(fn: ast.FunctionDef | ast.AsyncFunctionDef, cls_decs: list[ast.expr]) -> None:
        if not fn.name.startswith("test"):
            return
        counts["test_methods"] += 1
        all_decs = [*cls_decs, *fn.decorator_list]

        has_static_param = False
        has_dynamic_param = False
        has_marker_gate = False
        has_mock_dec = False
        for dec in all_decs:
            d_target = dec.func if isinstance(dec, ast.Call) else dec
            d_name = _dotted_name(d_target).rsplit(".", 1)[-1]
            if d_name == "parametrize" and isinstance(dec, ast.Call) and len(dec.args) >= 2:
                if _is_literal_ast(dec.args[1]):
                    has_static_param = True
                else:
                    has_dynamic_param = True
            elif d_name in {"xfail", "skip", "skipif", "filterwarnings"}:
                has_marker_gate = True
            elif d_name in {"patch", "object"}:
                has_mock_dec = True

        local_assigned_calls: set[str] = set()
        has_str_assert = False
        has_count_ret_exc = False
        has_origin_bound_assert = False
        has_helper_call = False
        has_p2_construct = has_dynamic_param or has_mock_dec or isinstance(fn, ast.AsyncFunctionDef)

        for stmt in ast.walk(fn):
            if isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        local_assigned_calls.add(tgt.id)
            elif isinstance(stmt, ast.Call):
                cname = _dotted_name(stmt.func)
                leaf = cname.rsplit(".", 1)[-1] if cname else ""
                if any(isinstance(a, ast.Starred) for a in stmt.args) or any(k.arg is None for k in stmt.keywords):
                    has_p2_construct = True
                if leaf in helper_defs:
                    has_helper_call = True
                if leaf in {"patch", "setattr", "MagicMock", "Mock", "AsyncMock"} or "monkeypatch" in cname:
                    has_p2_construct = True
                if any(
                    (k.arg in {"callback", "errback", "cb", "handler"})
                    for k in stmt.keywords
                    if k.arg
                ):
                    has_p2_construct = True
                if leaf in {"raises", "assertRaises", "assertRaisesRegex", "assertRaisesMessage"}:
                    has_count_ret_exc = True
                if leaf in {"warns", "assertWarns", "assertWarnsRegex", "assertWarnsMessage"}:
                    has_marker_gate = True
                    has_str_assert = True
                if leaf in {"assertIn", "assertNotIn", "assertRegex", "startswith", "endswith"}:
                    has_str_assert = True
                if leaf in {"assertEqual", "assertNotEqual"}:
                    if any(isinstance(a, ast.Constant) and isinstance(a.value, str) for a in stmt.args):
                        has_str_assert = True
                    else:
                        has_count_ret_exc = True
                    if any(isinstance(a, ast.Name) and a.id in local_assigned_calls for a in stmt.args):
                        has_origin_bound_assert = True
            elif isinstance(stmt, ast.Assert):
                test_expr = stmt.test
                for sub in ast.walk(test_expr):
                    if isinstance(sub, ast.Name) and sub.id in local_assigned_calls:
                        has_origin_bound_assert = True
                    if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                        has_str_assert = True
                    if isinstance(sub, ast.Call):
                        sleaf = _dotted_name(sub.func).rsplit(".", 1)[-1]
                        if sleaf in {"startswith", "endswith"}:
                            has_str_assert = True
                        elif sleaf in {"len", "count", "isinstance"}:
                            has_count_ret_exc = True
                if isinstance(test_expr, ast.Compare):
                    if any(isinstance(op, (ast.In, ast.NotIn)) for op in test_expr.ops):
                        if any(
                            isinstance(c, ast.Constant) and isinstance(c.value, str)
                            for c in [test_expr.left, *test_expr.comparators]
                        ):
                            has_str_assert = True
                        else:
                            has_count_ret_exc = True
                    else:
                        has_count_ret_exc = True

        p0_any = has_str_assert or has_static_param or has_count_ret_exc
        counts["p0_string_assert_methods"] += int(has_str_assert)
        counts["p0_static_parametrize_methods"] += int(has_static_param)
        counts["p0_count_return_exc_methods"] += int(has_count_ret_exc)
        counts["p0_any_methods"] += int(p0_any)
        counts["p1_local_origin_chain_methods"] += int(has_origin_bound_assert)
        counts["p1_helper_or_marker_methods"] += int(has_helper_call or has_marker_gate)
        counts["p2_mock_callback_dyn_methods"] += int(has_p2_construct)

    for top in tree.body:
        if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _visit_fn(top, [])
        elif isinstance(top, ast.ClassDef):
            for item in top.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    _visit_fn(item, list(top.decorator_list))

    return counts


def _select_relevant_test_files(workspace: Path, task_md: str, p0_list: list[str], max_files: int = 8) -> list[Path]:
    """Deterministically pick up to `max_files` relevant base test files from P0 and task symbol stems."""
    chosen: list[Path] = []
    seen: set[str] = set()

    for cid in p0_list:
        rel = cid.split("::", 1)[0].strip()
        fp = workspace / rel
        if rel and rel not in seen and fp.is_file():
            seen.add(rel)
            chosen.append(fp)
            if len(chosen) >= max_files:
                return chosen

    tokens = {
        m.group(1).rsplit(".", 1)[-1].lower()
        for m in _CODE_TOKEN_RE.finditer(task_md)
        if len(m.group(1).rsplit(".", 1)[-1]) >= 3
    }
    candidates: list[tuple[int, str, Path]] = []
    for p in workspace.rglob("*.py"):
        try:
            rel = p.relative_to(workspace).as_posix()
        except ValueError:
            continue
        if rel in seen or not _PORTABLE_TEST_RE.search(rel):
            continue
        stem = p.stem.lower()
        score = sum(2 for tok in tokens if tok in stem) + sum(1 for tok in tokens if tok in rel.lower())
        if score > 0:
            candidates.append((-score, rel, p))

    candidates.sort(key=lambda x: (x[0], x[1]))
    for _, rel, fp in candidates[: max(0, max_files - len(chosen))]:
        seen.add(rel)
        chosen.append(fp)
    return chosen


def run_prior_formalizability_census(
    *,
    targets_ds: dict[str, dict[str, Any]],
    seals_ds: dict[str, dict[str, Any]],
    seals_glm: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Scan all 197 training tasks (`task.md` + candidate base test files) for P0/P1/P2 prevalence."""
    rows: list[dict[str, Any]] = []
    agg: Counter[str] = Counter()

    for tid in sorted(targets_ds.keys()):
        tgt = targets_ds[tid]
        tdir = Path(tgt["task_dir"])
        ws = tdir / "workspace"
        task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")

        p0_union = sorted(
            set(seals_ds[tid].get("canonical_p0") or []) | set((seals_glm.get(tid) or {}).get("canonical_p0") or [])
        )
        tfiles = _select_relevant_test_files(ws, task_md, p0_union, max_files=8)

        file_agg: Counter[str] = Counter()
        for tf in tfiles:
            c = _scan_test_file_ast_tiers(tf)
            file_agg.update(c)

        has_filterwarnings_err = False
        for cfg_name in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"):
            cf = ws / cfg_name
            if cf.is_file():
                try:
                    ctxt = cf.read_text(encoding="utf-8", errors="ignore")
                    if "filterwarnings" in ctxt and "error" in ctxt:
                        has_filterwarnings_err = True
                        break
                except OSError:
                    pass

        cue_str = bool(_STRING_CUE_RE.search(task_md))
        cue_def = bool(_DEFAULT_PARAM_CUE_RE.search(task_md))
        cue_exc = bool(_EXCEPTION_CUE_RE.search(task_md))
        cue_p2 = bool(_MOCK_CALLBACK_CUE_RE.search(task_md))

        n_m = file_agg["test_methods"]
        p0_modelable = (file_agg["p0_any_methods"] > 0) and (cue_str or cue_def or cue_exc or n_m > 0)
        p1_applicable = (
            file_agg["p1_local_origin_chain_methods"] > 0
            or file_agg["p1_helper_or_marker_methods"] > 0
            or has_filterwarnings_err
        )
        p2_present = (file_agg["p2_mock_callback_dyn_methods"] > 0) or cue_p2

        agg["tasks_total"] += 1
        agg["tasks_with_inspected_tests"] += int(n_m > 0)
        agg["tasks_p0_applicable"] += int(p0_modelable)
        agg["tasks_p1_applicable"] += int(p1_applicable)
        agg["tasks_p2_present"] += int(p2_present)
        agg["tasks_filterwarnings_error_gate"] += int(has_filterwarnings_err)
        for k, v in file_agg.items():
            agg[f"sum_{k}"] += v

        rows.append({
            "task_id": tid,
            "repo": _task_repo(tid),
            "dataset": str(seals_ds[tid]["dataset"]),
            "inspected_test_files": len(tfiles),
            "inspected_test_methods": n_m,
            "cue_string_or_msg": cue_str,
            "cue_default_or_param": cue_def,
            "cue_exception_or_warn": cue_exc,
            "cue_p2_mock_async_fixture": cue_p2,
            "repo_filterwarnings_error": has_filterwarnings_err,
            "p0_any_methods": file_agg["p0_any_methods"],
            "p0_string_assert_methods": file_agg["p0_string_assert_methods"],
            "p0_static_parametrize_methods": file_agg["p0_static_parametrize_methods"],
            "p0_count_return_exc_methods": file_agg["p0_count_return_exc_methods"],
            "p1_local_origin_chain_methods": file_agg["p1_local_origin_chain_methods"],
            "p1_helper_or_marker_methods": file_agg["p1_helper_or_marker_methods"],
            "p2_mock_callback_dyn_methods": file_agg["p2_mock_callback_dyn_methods"],
            "task_p0_applicable": p0_modelable,
            "task_p1_applicable": p1_applicable,
            "task_p2_present": p2_present,
        })

    tot_m = max(1, agg["sum_test_methods"])
    tot_t = max(1, agg["tasks_total"])
    summary = {
        "tasks_total": agg["tasks_total"],
        "tasks_with_inspected_tests": agg["tasks_with_inspected_tests"],
        "inspected_test_methods_total": agg["sum_test_methods"],
        "task_level_rates": {
            "p0_applicable_rate": round(agg["tasks_p0_applicable"] / tot_t, 4),
            "p1_applicable_rate": round(agg["tasks_p1_applicable"] / tot_t, 4),
            "p2_present_rate": round(agg["tasks_p2_present"] / tot_t, 4),
            "repo_filterwarnings_error_rate": round(agg["tasks_filterwarnings_error_gate"] / tot_t, 4),
        },
        "method_level_rates": {
            "p0_any_method_rate": round(agg["sum_p0_any_methods"] / tot_m, 4),
            "p0_string_assert_rate": round(agg["sum_p0_string_assert_methods"] / tot_m, 4),
            "p0_static_parametrize_rate": round(agg["sum_p0_static_parametrize_methods"] / tot_m, 4),
            "p0_count_return_exc_rate": round(agg["sum_p0_count_return_exc_methods"] / tot_m, 4),
            "p1_local_origin_chain_rate": round(agg["sum_p1_local_origin_chain_methods"] / tot_m, 4),
            "p1_helper_or_marker_rate": round(agg["sum_p1_helper_or_marker_methods"] / tot_m, 4),
            "p2_unmodeled_construct_rate": round(agg["sum_p2_mock_callback_dyn_methods"] / tot_m, 4),
        },
    }
    return rows, summary


def run_phase0_all(
    *,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    t10b_sealed_dir: Path = DEFAULT_T10B_SEALED_DIR,
    train_labels_path: Path = DEFAULT_TRAIN_LABELS,
    output_dir: Path = DEFAULT_PHASE0_OUT_DIR,
) -> dict[str, Any]:
    """Execute complete Phase 0 audit, joint 16-task sampling, and formalizability census (`0` live calls)."""
    output_dir.mkdir(parents=True, exist_ok=True)
    pub_dir = output_dir / "public"
    host_dir = output_dir / "host"
    pub_dir.mkdir(parents=True, exist_ok=True)
    host_dir.mkdir(parents=True, exist_ok=True)

    seal_audit = audit_baseline_seals(stage1_root=stage1_root, t10b_sealed_dir=t10b_sealed_dir)

    # Identify zero-target task(s) in `train_pos157` strictly on host side for exact 155-positive contingency table
    raw_lbl = read_json(train_labels_path)
    lbl_map = raw_lbl.get("labels", raw_lbl)
    zero_target_pos: set[str] = set()
    for tid, srec in seal_audit["seals_by_model"]["deepseek-flash"].items():
        if srec.get("dataset") == "train_pos157":
            entry = lbl_map.get(tid)
            gold = set(entry.get("gold_testcases") or []) if isinstance(entry, dict) else set(entry or [])
            if not gold:
                zero_target_pos.add(tid)

    pilot_doc = build_joint_pilot16_sample(
        seals_ds=seal_audit["seals_by_model"]["deepseek-flash"],
        seals_glm=seal_audit["seals_by_model"]["glm-5-3-flash"],
        zero_target_pos_ids=zero_target_pos,
        seed=PILOT16_SEED,
    )

    # Public pilot-16 file contains ONLY the 16 task_id strings (no stratum, no dataset, no label info!)
    pilot_pub_path = pub_dir / "pilot-16-ids.json"
    write_json(pilot_pub_path, pilot_doc["pilot_16_task_ids"])

    census_rows, census_summary = run_prior_formalizability_census(
        targets_ds=seal_audit["targets_by_model"]["deepseek-flash"],
        seals_ds=seal_audit["seals_by_model"]["deepseek-flash"],
        seals_glm=seal_audit["seals_by_model"]["glm-5-3-flash"],
    )

    census_csv_path = host_dir / "formalizability-census-train197.csv"
    if census_rows:
        with census_csv_path.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(census_rows[0].keys()))
            w.writeheader()
            w.writerows(census_rows)

    summary_doc = {
        "schema": "v53-phase0-census-v1",
        "generated_at": now_utc(),
        "live_model_calls_made": 0,
        "baseline_seal_audit": {
            "cross_model_input_parity_passed": seal_audit["cross_model_input_parity_passed"],
            "models": seal_audit["models"],
        },
        "joint_pilot16_sampling": {
            **pilot_doc,
            "public_pilot_ids_path": str(pilot_pub_path),
            "public_pilot_ids_sha256": sha256_file(pilot_pub_path),
        },
        "prior_formalizability_census": census_summary,
    }
    write_json(host_dir / "phase0-summary.json", summary_doc)
    return summary_doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    parser.add_argument("--t10b-sealed-dir", type=Path, default=DEFAULT_T10B_SEALED_DIR)
    parser.add_argument("--train-labels", type=Path, default=DEFAULT_TRAIN_LABELS)
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_PHASE0_OUT_DIR)
    args = parser.parse_args()
    res = run_phase0_all(
        stage1_root=args.stage1_root,
        t10b_sealed_dir=args.t10b_sealed_dir,
        train_labels_path=args.train_labels,
        output_dir=args.output_dir,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
