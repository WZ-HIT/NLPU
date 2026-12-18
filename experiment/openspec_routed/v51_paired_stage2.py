"""Stage-2 shared-`P₀` paired `R / L / S` mechanism ablation pipeline for v5.1.

Supports two explicit, strictly separated evidence protocols:
- `legacy-source-v1` (`v51-stage2-paired-plan-v1`): historical equal-source 4-backtick renderer
  kept for reproducibility of earlier batches.
- `locations-relations-v1` (`v51-stage2-paired-plan-v2`): no-snippet shared candidate locations
  for `L` and `S` plus strictly whitelisted typed static relations + `refs` for `S` only.

Unified delta protocol: `P₁ = (P₀ ∪ ValidAdd) − ValidRemove`, conflict cancellation when an ID
appears in both `add` and `remove`, and deterministic fallback `P₁ = P₀` on any Pass-2 error.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import random
import re
import subprocess
import sys
from typing import Any

from .m6_final_suite import paired_significance
from .model_profiles import resolve_model_profile
from .multirepo_runner import (
    BENCH,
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
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    build_or_load_source_index,
    extract_task_evidence,
    render_equal_source_ls_pair,
    render_location_pair,
)

EVIDENCE_MODE_LEGACY = "legacy-source-v1"
SUPPORTED_EVIDENCE_MODES: tuple[str, ...] = (EVIDENCE_MODE_LEGACY, EVIDENCE_MODE_LOCATIONS_RELATIONS)

ROLLOUT_LIMIT_TOKENS_S2 = 120_000
REMINDER_TOKENS_S2 = [20_000, 8_000]
TIMEOUT_SECONDS_S2 = 900
SUPPORTED_PAIRED_ARMS: tuple[str, ...] = ("R", "L", "S")
FIVE_PAIRED_ARMS: tuple[str, ...] = ("R", "L", "S", "S+Repo", "S+Repo+CS")


def _get_git_head_sha() -> str | None:
    try:
        cp = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout.strip()
    except Exception:
        pass
    return None


def _prompt_common_prefix_and_suffix(*, task_markdown: str, canonical_p0: list[str]) -> tuple[str, str]:
    p0_block = "\n".join(f"- `{cid}`" for cid in canonical_p0) if canonical_p0 else "- *(empty list `[]`)*"
    prefix = (
        "# Stage-2 Test Update Verification Review\n\n"
        "You are reviewing an initial method-level test localization draft (`P0`) for a software engineering task.\n"
        "The repository at `/workspace` is the pre-task base snapshot (read-only). Do NOT run tests.\n\n"
        "## Public Task Description\n\n"
        f"{task_markdown.strip()}\n\n"
        "## Initial Sealed Draft (`P0`)\n\n"
        f"{p0_block}\n"
    )
    suffix = (
        "\n## Review Instructions & Strict Output Contract\n\n"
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
    return prefix, suffix


def render_stage2_rls_prompt(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    evidence_markdown: str = "",
) -> str:
    """Render unified Stage-2 delta-review prompt for `R`, `L`, or `S` (`legacy-source-v1`)."""
    if arm not in SUPPORTED_PAIRED_ARMS:
        raise ValueError(f"Unsupported paired arm: {arm!r}")
    prefix, suffix = _prompt_common_prefix_and_suffix(task_markdown=task_markdown, canonical_p0=canonical_p0)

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
    return f"{prefix}{evidence_section}{suffix}"


def render_stage2_locations_prompt_with_offsets(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    evidence_block: str = "",
    json_rel_offset: tuple[int, int] = (0, 0),
) -> tuple[str, dict[str, Any]]:
    """Render `locations-relations-v1` Stage-2 prompt and return exact UTF-8 byte offsets.

    - `R`, `L`, and `S` share byte-identical prefix and suffix.
    - `L` and `S` use the unified heading and caution already inside `evidence_block` (no "Source Snippets").
    - Offsets allow independent auditing without global regex splitting on untrusted PR bodies.
    """
    if arm not in SUPPORTED_PAIRED_ARMS:
        raise ValueError(f"Unsupported paired arm: {arm!r}")
    prefix, suffix = _prompt_common_prefix_and_suffix(task_markdown=task_markdown, canonical_p0=canonical_p0)
    prefix_bytes = prefix.encode("utf-8")
    prefix_end = len(prefix_bytes)

    if arm == "R" or not evidence_block:
        prompt_txt = f"{prefix}{suffix}"
        total_bytes = len(prompt_txt.encode("utf-8"))
        return prompt_txt, {
            "prefix_end_byte": prefix_end,
            "evidence_start_byte": prefix_end,
            "evidence_end_byte": prefix_end,
            "json_start_byte": None,
            "json_end_byte": None,
            "suffix_start_byte": prefix_end,
            "total_bytes": total_bytes,
        }

    # Insert single leading newline separator before `evidence_block`
    ev_with_sep = f"\n{evidence_block}"
    ev_bytes = ev_with_sep.encode("utf-8")
    ev_start = prefix_end
    ev_end = ev_start + len(ev_bytes)
    # `json_rel_offset` is relative to `evidence_block`; shift by +1 for leading `\n`
    j_start = ev_start + 1 + json_rel_offset[0]
    j_end = ev_start + 1 + json_rel_offset[1]

    prompt_txt = f"{prefix}{ev_with_sep}{suffix}"
    total_bytes = len(prompt_txt.encode("utf-8"))
    return prompt_txt, {
        "prefix_end_byte": prefix_end,
        "evidence_start_byte": ev_start,
        "evidence_end_byte": ev_end,
        "json_start_byte": j_start,
        "json_end_byte": j_end,
        "suffix_start_byte": ev_end,
        "total_bytes": total_bytes,
    }


def render_stage2_five_arm_prompt_with_offsets(
    *,
    arm: str,
    task_markdown: str,
    canonical_p0: list[str],
    evidence_block: str = "",
    section_offsets: dict[str, tuple[int, int]] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Render versioned 5-arm (`R / L / S / S+Repo / S+Repo+CS`) Stage-2 prompt with exact UTF-8 byte offsets.

    Preserves 100% byte-for-byte compatibility with `render_stage2_locations_prompt_with_offsets` for `R / L / S`.
    """
    if arm not in FIVE_PAIRED_ARMS:
        raise ValueError(f"Unsupported five-arm name: {arm!r}")
    prefix, suffix = _prompt_common_prefix_and_suffix(task_markdown=task_markdown, canonical_p0=canonical_p0)
    prefix_end = len(prefix.encode("utf-8"))
    sec = section_offsets or {}

    if arm == "R" or not evidence_block:
        prompt_txt = f"{prefix}{suffix}"
        total_bytes = len(prompt_txt.encode("utf-8"))
        return prompt_txt, {
            "prefix_end_byte": prefix_end,
            "evidence_start_byte": prefix_end,
            "evidence_end_byte": prefix_end,
            "base_json_span": None,
            "repo_facts_span": None,
            "cs_questions_span": None,
            "suffix_start_byte": prefix_end,
            "total_bytes": total_bytes,
            "full_prompt_sha256": hashlib.sha256(prompt_txt.encode("utf-8")).hexdigest(),
        }

    ev_with_sep = f"\n{evidence_block}"
    ev_bytes = ev_with_sep.encode("utf-8")
    ev_start = prefix_end
    ev_end = ev_start + len(ev_bytes)

    def _shift(key: str) -> tuple[int, int] | None:
        sp = sec.get(key)
        if not sp or sp == (0, 0) or sp == [0, 0] or sp[0] < 0:
            return None
        return (ev_start + 1 + int(sp[0]), ev_start + 1 + int(sp[1]))

    prompt_txt = f"{prefix}{ev_with_sep}{suffix}"
    total_bytes = len(prompt_txt.encode("utf-8"))
    return prompt_txt, {
        "prefix_end_byte": prefix_end,
        "evidence_start_byte": ev_start,
        "evidence_end_byte": ev_end,
        "base_json_span": _shift("base_json"),
        "repo_facts_span": _shift("repo_facts"),
        "cs_questions_span": _shift("cs_questions"),
        "suffix_start_byte": ev_end,
        "total_bytes": total_bytes,
        "full_prompt_sha256": hashlib.sha256(prompt_txt.encode("utf-8")).hexdigest(),
    }


def parse_stage2_delta(raw_text: str) -> tuple[dict[str, Any] | None, str | None]:
    """Deterministically parse the Stage-2 JSON delta `{"add": [...], "remove": [...]}`."""
    txt = (raw_text or "").strip()
    if not txt:
        return None, "empty_response"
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

    id_add = id_res.resolve_test_identity_list(repo_root, raw_add) if raw_add else {"canonical_p0": [], "records": []}
    norm_add = list(id_add["canonical_p0"])
    dropped_invalid = [
        r["raw"]
        for r in (id_add.get("records") or [])
        if r.get("status") not in {"VALID_SOURCE_TEST", "INHERITED_MRO_RESOLVED"}
    ]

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


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")


def prepare_paired_stage2_arms(
    *,
    stage1_model_root: Path,
    output_dir: Path,
    task_ids: list[str],
    model_profile: str = "deepseek-flash",
    evidence_mode: str = EVIDENCE_MODE_LEGACY,
    diagnostics_dir: Path | None = None,
    index_cache_dir: Path | None = None,
    seed: str = "v51-stage2-paired-order-20261217",
) -> dict[str, Any]:
    """Prepare matched `R / L / S` Stage-2 prompts & manifest from sealed Stage-1 `P₀` (0 model calls)."""
    if evidence_mode not in SUPPORTED_EVIDENCE_MODES:
        raise ValueError(f"Unsupported evidence_mode: {evidence_mode!r} (expected one of {SUPPORTED_EVIDENCE_MODES})")
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("Duplicate task IDs detected in task_ids input")

    spec = resolve_model_profile(model_profile)
    seals_f = stage1_model_root / "native-train-seals.jsonl"
    if not seals_f.is_file():
        raise FileNotFoundError(f"Missing sealed P0 file: {seals_f}")

    seals_by_tid: dict[str, dict[str, Any]] = {}
    for ln in seals_f.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        rec = json.loads(ln)
        t = rec["task_id"]
        if t in seals_by_tid:
            raise ValueError(f"Duplicate task_id {t!r} in {seals_f}")
        seals_by_tid[t] = rec

    target_meta_by_tid: dict[str, dict[str, Any]] = {}
    for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
        pf = stage1_model_root / sub / "plan.json"
        if pf.is_file():
            for tgt in read_json(pf).get("targets") or []:
                target_meta_by_tid[tgt["task_id"]] = tgt

    output_dir.mkdir(parents=True, exist_ok=True)
    cache_d = index_cache_dir or (output_dir / "source-index-cache")
    rng = random.Random(seed)
    plan_items: list[dict[str, Any]] = []

    trace_tasks: list[dict[str, Any]] = []
    trace_candidates: list[dict[str, Any]] = []
    trace_facts: list[dict[str, Any]] = []

    for tid in task_ids:
        seal_rec = seals_by_tid.get(tid)
        tgt_meta = target_meta_by_tid.get(tid)
        if seal_rec is None or tgt_meta is None:
            raise KeyError(f"Task {tid} missing from Stage-1 seals or plan under {stage1_model_root}")
        if seal_rec.get("sealed") is not True:
            raise RuntimeError(f"Refusing to prepare Stage-2 arm for unsealed task {tid!r}")
        if seal_rec.get("model_profile") != spec.profile_name:
            raise RuntimeError(
                f"Cross-model P0 rejected for {tid}: seal has {seal_rec.get('model_profile')!r}, requested {spec.profile_name!r}"
            )

        s1_tdir = Path(tgt_meta["task_dir"])
        ws = s1_tdir / "workspace"
        task_md_path = s1_tdir / "experiment-inputs/task.md"
        task_md = task_md_path.read_text(encoding="utf-8")
        task_md_sha = sha256_file(task_md_path)
        if tgt_meta.get("task_md_sha256") and tgt_meta["task_md_sha256"] != task_md_sha:
            raise RuntimeError(
                f"task.md SHA-256 mismatch for {tid}: plan has {tgt_meta['task_md_sha256']}, disk has {task_md_sha}"
            )
        base_sha = tgt_meta.get("base_sha")
        p0 = list(seal_rec["canonical_p0"])
        p0_sha = hashlib.sha256(
            json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()

        repo_idx = build_or_load_source_index(ws, cache_dir=cache_d, use_disk_cache=True)
        bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=repo_idx, canonical_p0=p0)

        arm_order = list(SUPPORTED_PAIRED_ARMS)
        rng.shuffle(arm_order)
        arm_prompts: dict[str, str] = {}

        if evidence_mode == EVIDENCE_MODE_LEGACY:
            pair = render_equal_source_ls_pair(index=repo_idx, bundle=bundle, canonical_p0=p0)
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
                "base_sha": base_sha,
                "task_md_sha256": task_md_sha,
                "tree_sha256": repo_idx.tree_sha256,
                "canonical_p0": p0,
                "p0_sha256": p0_sha,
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
        else:
            lpair = render_location_pair(index=repo_idx, bundle=bundle, canonical_p0=p0)
            offsets_by_arm: dict[str, dict[str, Any]] = {}
            for arm in SUPPORTED_PAIRED_ARMS:
                if arm == "R":
                    ev_block, j_off = "", (0, 0)
                elif arm == "L":
                    ev_block, j_off = lpair.l_text, lpair.l_json_offset
                else:
                    ev_block, j_off = lpair.s_text, lpair.s_json_offset
                prompt_txt, off_rec = render_stage2_locations_prompt_with_offsets(
                    arm=arm,
                    task_markdown=task_md,
                    canonical_p0=p0,
                    evidence_block=ev_block,
                    json_rel_offset=j_off,
                )
                arm_dir = output_dir / f"arm_{arm}" / "tasks" / tid
                arm_dir.mkdir(parents=True, exist_ok=True)
                pf_out = arm_dir / "prompt.txt"
                pf_out.write_text(prompt_txt, encoding="utf-8")
                arm_prompts[arm] = sha256_file(pf_out)
                offsets_by_arm[arm] = off_rec

            plan_items.append({
                "task_id": tid,
                "dataset": seal_rec["dataset"],
                "stage1_task_dir": str(s1_tdir),
                "base_sha": base_sha,
                "task_md_sha256": task_md_sha,
                "tree_sha256": repo_idx.tree_sha256,
                "canonical_p0": p0,
                "p0_sha256": p0_sha,
                "arm_execution_order": arm_order,
                "displayed_candidate_ids": lpair.displayed_candidate_ids,
                "omitted_candidate_count": lpair.omitted_candidate_count,
                "truncation_reason": lpair.truncation_reason,
                "no_relation": lpair.no_relation,
                "locations_sha256": lpair.locations_sha256,
                "l_locations_sha256": lpair.l_locations_sha256,
                "s_locations_sha256": lpair.s_locations_sha256,
                "relations_sha256": lpair.relations_sha256,
                "rendered_fact_ids": lpair.rendered_fact_ids,
                "l_bytes": lpair.l_bytes,
                "s_bytes": lpair.s_bytes,
                "byte_diff": lpair.byte_diff,
                "extra_ref_paths": lpair.extra_ref_paths,
                "extra_ref_lines": lpair.extra_ref_lines,
                "trigger_decision": lpair.trigger_decision,
                "pre_display_trigger": lpair.pre_display_trigger,
                "trigger_evidence_rendered": lpair.trigger_evidence_rendered,
                "trigger_locations_only": lpair.trigger_locations_only,
                "evidence_offsets_by_arm": offsets_by_arm,
                "prompt_sha256_by_arm": arm_prompts,
                "audit_error_count": len(lpair.audit_errors),
            })

            if diagnostics_dir is not None:
                trace_tasks.append({
                    "model_profile": spec.profile_name,
                    "task_id": tid,
                    "dataset": seal_rec["dataset"],
                    "base_sha": base_sha,
                    "task_md_sha256": task_md_sha,
                    "tree_sha256": repo_idx.tree_sha256,
                    "p0_sha256": p0_sha,
                    "p0_count": len(p0),
                    "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
                    "timeout_seconds": TIMEOUT_SECONDS_S2,
                    "locations": lpair.locations,
                    "displayed_candidate_ids": lpair.displayed_candidate_ids,
                    "no_relation": lpair.no_relation,
                    "pre_display_trigger": lpair.pre_display_trigger,
                    "trigger_decision": lpair.trigger_decision,
                    "trigger_evidence_rendered": lpair.trigger_evidence_rendered,
                    "trigger_locations_only": lpair.trigger_locations_only,
                    "l_bytes": lpair.l_bytes,
                    "s_bytes": lpair.s_bytes,
                    "byte_diff": lpair.byte_diff,
                    "dedup_trace": lpair.dedup_trace,
                    "audit_errors": lpair.audit_errors,
                })
                for ct in lpair.candidate_trace:
                    trace_candidates.append({
                        "model_profile": spec.profile_name,
                        "task_id": tid,
                        "dataset": seal_rec["dataset"],
                        **ct,
                    })
                for ft in lpair.fact_trace:
                    trace_facts.append({
                        "model_profile": spec.profile_name,
                        "task_id": tid,
                        "dataset": seal_rec["dataset"],
                        **ft,
                    })

    if diagnostics_dir is not None and evidence_mode == EVIDENCE_MODE_LOCATIONS_RELATIONS:
        _write_jsonl(diagnostics_dir / "tasks.jsonl", trace_tasks)
        _write_jsonl(diagnostics_dir / "candidates.jsonl", trace_candidates)
        _write_jsonl(diagnostics_dir / "facts.jsonl", trace_facts)

    schema_name = (
        "v51-stage2-paired-plan-v2"
        if evidence_mode == EVIDENCE_MODE_LOCATIONS_RELATIONS
        else "v51-stage2-paired-plan-v1"
    )
    manifest = {
        "schema": schema_name,
        "evidence_mode": evidence_mode,
        "created_at": now_utc(),
        "live_model_calls_made": 0,
        "model_profile": spec.profile_name,
        "analyzer_version": ANALYZER_VERSION,
        "code_commit": _get_git_head_sha(),
        "seed": seed,
        "stage2_budget": {
            "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
            "reminder_tokens": list(REMINDER_TOKENS_S2),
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

    p_prep = sub.add_parser("prepare-paired-arms", help="Prepare matched R/L/S Stage-2 prompts & manifest (0 model calls)")
    p_prep.add_argument("--stage1-model-root", type=Path, required=True)
    p_prep.add_argument("--output-dir", type=Path, required=True)
    p_prep.add_argument("--task-ids", required=True, help="Comma-separated task IDs or path to JSON list")
    p_prep.add_argument("--model-profile", default="deepseek-flash")
    p_prep.add_argument(
        "--evidence-mode",
        choices=list(SUPPORTED_EVIDENCE_MODES),
        default=EVIDENCE_MODE_LEGACY,
        help="Evidence rendering protocol (legacy-source-v1 or locations-relations-v1)",
    )
    p_prep.add_argument(
        "--diagnostics-dir",
        type=Path,
        default=None,
        help="Optional host-only trace output directory (tasks.jsonl, candidates.jsonl, facts.jsonl)",
    )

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
            evidence_mode=args.evidence_mode,
            diagnostics_dir=args.diagnostics_dir,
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
