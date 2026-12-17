"""Stage-2 shared-`P₀` paired `R / L / S` mechanism ablation pipeline for v5.1.

Strictly enforces the `S - L` causal isolation contract (`README.md` Section 7 Stage 2):
- `A`: Sealed Stage-1 Native `P₀` (shared identically across all arms).
- `R`: Fresh-context generic review (same `P₀`, same tools, same 120k/900s budget, no static evidence).
- `L`: `R` + exact `displayed_candidate_ids`, exact order, and exact raw source snippets
  (including cross-file `conftest.py` and helpers) from `render_equal_source_ls_pair`.
- `S`: `L` + explicit structured static relations & verification prompts (identical candidate list,
  identical order, identical `shared_source_sha256`).
- Unified delta protocol: `P₁ = (P₀ ∪ ValidAdd) − ValidRemove`, conflict cancellation when an ID
  appears in both `add` and `remove`, and deterministic fallback `P₁ = P₀` on any Pass-2 error.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import random
import re
import shutil
import subprocess
import sys
import tomllib
from typing import Any

from .external_baselines import (
    PORTABLE_NATIVE_ENTRYPOINT,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
)
from .m6_final_suite import paired_significance
from .model_profiles import resolve_model_profile, verify_profile_bundle
from .multirepo_runner import (
    BENCH,
    PORTABLE_SITECUSTOMIZE,
    REFERENCE_SECURITY_TASK,
    _hardlink_or_copy_tree,
    _make_read_only_files,
    detect_masked_benchmark_paths,
    now_utc,
    read_json,
    sha256_file,
    write_json,
)

BATCH_DIR = BENCH / "batch"
PUBLIC_V5_SRC = BATCH_DIR / "public_v5"
for _p in (str(BATCH_DIR), str(BENCH), str(PUBLIC_V5_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import identity_resolver as id_res  # type: ignore
from public_static_evidence import (  # type: ignore
    ANALYZER_VERSION,
    build_or_load_source_index,
    extract_task_evidence,
    render_equal_source_ls_pair,
)

ROLLOUT_LIMIT_TOKENS_S2 = 120_000
REMINDER_TOKENS_S2 = [20_000, 8_000]
TIMEOUT_SECONDS_S2 = 900
SUPPORTED_PAIRED_ARMS: tuple[str, ...] = ("R", "L", "S")


def render_stage2_rls_prompt(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    evidence_markdown: str = "",
) -> str:
    """Render unified Stage-2 delta-review prompt for `R`, `L`, or `S`."""
    if arm not in SUPPORTED_PAIRED_ARMS:
        raise ValueError(f"Unsupported paired arm: {arm!r}")
    p0_block = "\n".join(f"- `{cid}`" for cid in canonical_p0) if canonical_p0 else "- *(empty list `[]`)*"

    shared_caution = (
        "Treat all items below as leads extracted purely from the pre-task base repository; "
        "verify every claim against `/workspace` and do NOT assume any candidate must be edited without direct behavioral evidence."
    )
    evidence_section = ""
    if arm == "L" and evidence_markdown.strip():
        evidence_section = (
            "\n## Additional Static Candidate Locations & Source Snippets\n\n"
            f"{shared_caution}\n\n"
            f"{evidence_markdown.strip()}\n"
        )
    elif arm == "S" and evidence_markdown.strip():
        evidence_section = (
            "\n## Additional Static Candidate Relations & Source Snippets\n\n"
            f"{shared_caution}\n\n"
            f"{evidence_markdown.strip()}\n"
        )

    return (
        "# Stage-2 Test Update Verification Review\n\n"
        "You are reviewing an initial method-level test localization draft (`P0`) for a software engineering task.\n"
        "The repository at `/workspace` is the pre-task base snapshot (read-only). Do NOT run tests.\n\n"
        "## Public Task Description\n\n"
        f"{task_markdown.strip()}\n\n"
        "## Initial Sealed Draft (`P0`)\n\n"
        f"{p0_block}\n"
        f"{evidence_section}\n"
        "## Review Instructions & Strict Output Contract\n\n"
        "1. Verify whether any existing test function/method in `/workspace` was omitted from `P0` despite being directly impacted by the task, "
        "or whether any item in `P0` has concrete source counterevidence showing it does NOT require editing.\n"
        "2. If `P0` is already complete and accurate (including when `P0` is empty `[]` because no existing test needs modification), "
        "return empty `add` and `remove` lists.\n"
        "3. Output ONLY a single JSON object as your final message with this exact schema:\n"
        "```json\n"
        "{\n"
        '  "add": ["relative/test_file.py::TestClass.test_method"],\n'
        '  "remove": ["relative/test_file.py::test_existing_in_p0"],\n'
        '  "notes": "Brief source-line justification for each add/remove decision."\n'
        "}\n"
        "```\n"
    )


def parse_stage2_delta(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Deterministically parse the Stage-2 JSON delta `{"add": [...], "remove": [...]}`."""
    txt = (raw_text or "").strip()
    if not txt:
        return None, "empty_response"
    # Extract fenced JSON block if present, otherwise try outermost braces
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", txt, re.DOTALL)
    candidate_json = m.group(1) if m else txt
    if not candidate_json.startswith("{"):
        start = candidate_json.find("{")
        end = candidate_json.rfind("}")
        if start >= 0 and end > start:
            candidate_json = candidate_json[start : end + 1]
    try:
        doc = json.loads(candidate_json)
    except ValueError as exc:
        return None, f"json_parse_error:{exc}"
    if not isinstance(doc, dict):
        return None, "not_json_object"
    add_raw = doc.get("add", [])
    rem_raw = doc.get("remove", [])
    if not isinstance(add_raw, list) or not isinstance(rem_raw, list):
        return None, "add_or_remove_not_list"
    return {
        "add": [str(x).strip() for x in add_raw if str(x).strip()],
        "remove": [str(x).strip() for x in rem_raw if str(x).strip()],
        "notes": str(doc.get("notes") or "")[:600],
    }, None


def apply_stage2_delta(
    *,
    repo_root: Path,
    canonical_p0: list[str],
    delta: dict[str, Any] | None,
) -> dict[str, Any]:
    """Apply `P₁ = (P₀ ∪ ValidAdd) − ValidRemove` with AST/MRO canonicalization, conflict cancel, and safe fallback."""
    if delta is None:
        return {
            "p1": list(canonical_p0),
            "valid_add": [],
            "valid_remove": [],
            "dropped_invalid_add": [],
            "conflict_canceled": [],
            "fallback_to_p0": True,
        }

    p0_set = set(canonical_p0)
    raw_add = list(delta.get("add") or [])
    raw_rem = list(delta.get("remove") or [])

    # Canonicalize proposed additions against base AST + MRO
    id_add = id_res.resolve_test_identity_list(repo_root, raw_add) if raw_add else {"canonical_p0": [], "records": []}
    norm_add = list(id_add["canonical_p0"])
    dropped_invalid = [
        r["raw"]
        for r in (id_add.get("records") or [])
        if r.get("status") not in {"VALID_SOURCE_TEST", "INHERITED_MRO_RESOLVED"}
    ]

    # Canonicalize proposed removals (or exact-match against P0)
    id_rem = id_res.resolve_test_identity_list(repo_root, raw_rem) if raw_rem else {"canonical_p0": []}
    rem_candidates = set(raw_rem) | set(id_rem["canonical_p0"])

    add_set = set(norm_add)
    conflicts = sorted(add_set & rem_candidates)
    valid_add = sorted((add_set - set(conflicts)) - p0_set)
    valid_remove = sorted((rem_candidates - set(conflicts)) & p0_set)

    p1 = sorted((p0_set | set(valid_add)) - set(valid_remove))
    return {
        "p1": p1,
        "valid_add": valid_add,
        "valid_remove": valid_remove,
        "dropped_invalid_add": dropped_invalid,
        "conflict_canceled": conflicts,
        "fallback_to_p0": False,
    }


def prepare_paired_stage2_arms(
    *,
    stage1_model_root: Path,
    output_dir: Path,
    task_ids: list[str],
    model_profile: str = "deepseek-flash",
    index_cache_dir: Path | None = None,
    seed: str = "v51-stage2-paired-order-20261217",
) -> dict[str, Any]:
    """Prepare matched `R / L / S` Stage-2 workspaces & prompts from sealed Stage-1 `P₀` (0 model calls)."""
    spec = resolve_model_profile(model_profile)
    seals_f = stage1_model_root / "native-train-seals.jsonl"
    if not seals_f.is_file():
        raise FileNotFoundError(f"Missing sealed P0 file: {seals_f}")

    seals_by_tid = {
        r["task_id"]: r
        for r in (json.loads(ln) for ln in seals_f.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    task_dir_by_tid: dict[str, Path] = {}
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        pf = stage1_model_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                task_dir_by_tid[tgt["task_id"]] = Path(tgt["task_dir"])

    output_dir.mkdir(parents=True, exist_ok=True)
    cache_d = index_cache_dir or (output_dir / "source-index-cache")
    rng = random.Random(seed)
    plan_items: list[dict[str, Any]] = []

    for tid in task_ids:
        seal_rec = seals_by_tid.get(tid)
        s1_tdir = task_dir_by_tid.get(tid)
        if seal_rec is None or s1_tdir is None:
            raise KeyError(f"Task {tid} missing from Stage-1 seals or plan under {stage1_model_root}")

        ws = s1_tdir / "workspace"
        task_md = (s1_tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        p0 = list(seal_rec["canonical_p0"])

        repo_idx = build_or_load_source_index(ws, cache_dir=cache_d, use_disk_cache=True)
        bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=repo_idx, canonical_p0=p0)
        pair = render_equal_source_ls_pair(index=repo_idx, bundle=bundle, canonical_p0=p0)

        arm_order = list(SUPPORTED_PAIRED_ARMS)
        rng.shuffle(arm_order)
        arm_prompts: dict[str, str] = {}
        for arm in SUPPORTED_PAIRED_ARMS:
            ev_txt = "" if arm == "R" else (pair.l_text if arm == "L" else pair.s_text)
            prompt_txt = render_stage2_rls_prompt(
                arm=arm,
                task_markdown=task_md,
                canonical_p0=p0,
                evidence_markdown=ev_txt,
            )
            arm_dir = output_dir / f"arm_{arm}" / "tasks" / tid
            arm_dir.mkdir(parents=True, exist_ok=True)
            pf_out = arm_dir / "prompt.txt"
            pf_out.write_text(prompt_txt, encoding="utf-8")
            arm_prompts[arm] = sha256_file(pf_out)

        plan_items.append({
            "task_id": tid,
            "dataset": seal_rec["dataset"],
            "stage1_task_dir": str(s1_tdir),
            "canonical_p0": p0,
            "arm_execution_order": arm_order,
            "displayed_candidate_ids": pair.displayed_candidate_ids,
            "shared_source_sha256": pair.shared_source_sha256,
            "rendered_source_blocks_sha256": pair.rendered_source_blocks_sha256,
            "l_rendered_source_sha256": pair.l_rendered_source_sha256,
            "s_rendered_source_sha256": pair.s_rendered_source_sha256,
            "rendered_line_ranges": pair.rendered_line_ranges,
            "unrendered_fact_refs": pair.unrendered_fact_refs,
            "truncation_reason": pair.truncation_reason,
            "l_bytes": pair.l_bytes,
            "s_bytes": pair.s_bytes,
            "trigger_decision": pair.trigger_decision,
            "pre_display_trigger": pair.pre_display_trigger,
            "prompt_sha256_by_arm": arm_prompts,
        })

    manifest = {
        "schema": "v51-stage2-paired-plan-v1",
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "analyzer_version": ANALYZER_VERSION,
        "stage2_budget": {
            "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
            "timeout_seconds": TIMEOUT_SECONDS_S2,
        },
        "task_count": len(plan_items),
        "arms": list(SUPPORTED_PAIRED_ARMS),
        "items": plan_items,
    }
    write_json(output_dir / "paired-plan.json", manifest)
    return manifest


def _task_prf(preds: set[str], golds: set[str]) -> tuple[float, float, float]:
    tp = len(preds & golds)
    fp = len(preds - golds)
    fn = len(golds - preds)
    p = tp / (tp + fp) if (tp + fp) else 0.0
    r = tp / (tp + fn) if (tp + fn) else 0.0
    f1 = (2 * p * r / (p + r)) if (p + r) else 0.0
    return p, r, f1


def evaluate_paired_runs(
    *,
    paired_runs_jsonl: Path,
    pos_labels_json: Path,
) -> dict[str, Any]:
    """Compute paired `R - A`, `L - R`, `S - L` metrics, bootstrap CIs, TP/FP deltas, and damage rates."""
    rows = [json.loads(ln) for ln in paired_runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
    raw_lbl = read_json(pos_labels_json)
    labels = raw_lbl.get("labels", raw_lbl)

    by_arm_f1: dict[str, dict[str, float]] = {a: {} for a in ("A", "R", "L", "S")}
    arm_totals: dict[str, Counter[str]] = {a: Counter() for a in ("A", "R", "L", "S")}
    neg_stats: dict[str, Counter[str]] = {a: Counter() for a in ("A", "R", "L", "S")}
    pos_tids: list[str] = []

    for r in rows:
        tid = r["task_id"]
        dset = r.get("dataset", "train_pos157")
        p0 = set(r["canonical_p0"])
        lv = labels.get(tid, []) if dset == "train_pos157" else []
        golds = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)

        preds_map: dict[str, set[str]] = {"A": p0}
        for arm in ("R", "L", "S"):
            if arm in r.get("arms", {}):
                preds_map[arm] = set(r["arms"][arm]["p1"])

        if len(golds) > 0:
            pos_tids.append(tid)
            p0_exact = (p0 == golds)
            for arm, pset in preds_map.items():
                _, _, f1 = _task_prf(pset, golds)
                by_arm_f1[arm][tid] = f1
                arm_totals[arm]["tp"] += len(pset & golds)
                arm_totals[arm]["fp"] += len(pset - golds)
                arm_totals[arm]["fn"] += len(golds - pset)
                if arm != "A":
                    added = pset - p0
                    removed = p0 - pset
                    arm_totals[arm]["added_tp"] += len(added & golds)
                    arm_totals[arm]["added_fp"] += len(added - golds)
                    arm_totals[arm]["removed_tp"] += len(removed & golds)
                    arm_totals[arm]["removed_fp"] += len(removed - golds)
                    arm_totals[arm]["exact_match_damaged"] += int(p0_exact and pset != golds)
                    arm_totals[arm]["fallback_count"] += int(bool(r["arms"][arm].get("fallback_to_p0")))
        else:
            for arm, pset in preds_map.items():
                neg_stats[arm]["total_neg"] += 1
                if len(pset) == 0:
                    neg_stats[arm]["empty_correct"] += 1
                neg_stats[arm]["fp_methods"] += len(pset)

    contrasts: dict[str, Any] = {}
    for label, lhs, rhs in (("R_minus_A", "R", "A"), ("L_minus_R", "L", "R"), ("S_minus_L", "S", "L"), ("S_minus_A", "S", "A")):
        common = [t for t in pos_tids if t in by_arm_f1[lhs] and t in by_arm_f1[rhs]]
        if common:
            base_arr = [by_arm_f1[rhs][t] for t in common]
            new_arr = [by_arm_f1[lhs][t] for t in common]
            contrasts[label] = paired_significance(base_arr, new_arr)

    return {
        "schema": "v51-stage2-paired-evaluation-v1",
        "evaluated_at": now_utc(),
        "positive_tasks": len(pos_tids),
        "macro_f1_by_arm": {
            arm: round(sum(vals.values()) / max(1, len(vals)), 4)
            for arm, vals in by_arm_f1.items() if vals
        },
        "arm_counts": {a: dict(c) for a, c in arm_totals.items() if c},
        "negative_specificity": {
            a: {
                "empty_correct": c["empty_correct"],
                "total_neg": c["total_neg"],
                "specificity": round(c["empty_correct"] / max(1, c["total_neg"]), 4),
                "fp_methods": c["fp_methods"],
            }
            for a, c in neg_stats.items() if c["total_neg"] > 0
        },
        "paired_contrasts": contrasts,
    }


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 Stage-2 paired R/L/S ablation CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare-paired-arms", help="Prepare equal-source R/L/S Stage-2 prompts & manifest (0 model calls)")
    p_prep.add_argument("--stage1-model-root", type=Path, required=True)
    p_prep.add_argument("--output-dir", type=Path, required=True)
    p_prep.add_argument("--task-ids", required=True, help="Comma-separated task IDs or path to JSON list")
    p_prep.add_argument("--model-profile", default="deepseek-flash")

    p_eval = sub.add_parser("evaluate-paired-arms", help="Evaluate sealed Stage-2 paired-runs.jsonl")
    p_eval.add_argument("--paired-runs-jsonl", type=Path, required=True)
    p_eval.add_argument("--pos-labels-json", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json"))
    p_eval.add_argument("--out", type=Path, required=True)

    args = parser.parse_args()
    if args.cmd == "prepare-paired-arms":
        tid_arg = Path(args.task_ids)
        tids = json.loads(tid_arg.read_text(encoding="utf-8")) if tid_arg.is_file() else [x.strip() for x in args.task_ids.split(",") if x.strip()]
        res = prepare_paired_stage2_arms(
            stage1_model_root=args.stage1_model_root,
            output_dir=args.output_dir,
            task_ids=tids,
            model_profile=args.model_profile,
        )
        print(json.dumps({k: v for k, v in res.items() if k != "items"}, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "evaluate-paired-arms":
        res = evaluate_paired_runs(paired_runs_jsonl=args.paired_runs_jsonl, pos_labels_json=args.pos_labels_json)
        write_json(args.out, res)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
