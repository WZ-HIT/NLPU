"""v5.1.5 T9d: Independent byte-offset & template-whitelist auditor (`delivery-audit-v3.json`).

Strict audit invariants:
1. Reads ONLY final UTF-8 bytes (`arms-text.jsonl`) + frozen upstream objects (`selected-candidates.jsonl`,
   `t9a-comparisons.jsonl`, `t9a-heuristics.jsonl`, `fact-refs.jsonl`, read-only `base` workspaces).
   NEVER trusts manifest self-reported `template_id`, `clause_id`, `f_labels`, or `ref_ids`!
2. Independently re-renders all 5 arms (`R / L / S / S+Repo / S+Repo+CS`) and verifies:
   - Byte-for-byte equality (`re_rendered == final_bytes`) on every arm.
   - Exact prefix sharing (`S` -> `S+Repo` -> `S+Repo+CS`) and `no_delta_reuse`.
   - Strict UTF-8 byte budget (`<= 8192`).
   - Exact JSON `locations` schema whitelist (zero hidden fields!) and `locations_sha256` match.
   - Strict regex whitelist on EVERY `F` line and exact frozen-text whitelist on EVERY `Q` line
     (zero forbidden free text, zero disabled Round-1 templates).
   - Direct UTF-8 reconstruction `Q -> F -> visible locations (L_c) -> base fact_refs` via
     `audit_visible_spans_from_utf8_bytes` (zero missing necessary spans, zero wrong-side pairs, zero OOB).
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_t9b_render import _render_task_base_relations_worker

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    FIVE_ARMS,
    FROZEN_QUESTION_TEXT_BY_CLAUSE,
    audit_visible_spans_from_utf8_bytes,
    render_five_arm_evidence_blocks,
)
from public_static_evidence.constraint_renderer import (  # type: ignore
    CS_QUESTIONS_SUBHEADING,
    REPO_FACTS_SUBHEADING,
)
from public_static_evidence.location_renderer import sha256_canonical  # type: ignore

# Strict regex whitelist for all 12 frozen F-line templates (no free-text prose allowed!)
_SPAN_RE = r"(?:[^\]]+?)"
_F_TEMPLATE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("F_INPUT_STATIC_PARAM", re.compile(r"^F\d+\. Candidate \d+ has \d+ static parameter table\(s\) with up to \d+ row\(s\)\. \[L\d+, " + _SPAN_RE + r"\]$")),
    ("F_INPUT_DYNAMIC_PARAM", re.compile(r"^F\d+\. Candidate \d+ uses a dynamic parameter table \(row count unknown\)\. \[L\d+, " + _SPAN_RE + r"\]$")),
    ("F_INPUT_EXPLICIT_LIST", re.compile(r"^F\d+\. Candidate \d+ iterates over \d+ explicit input list\(s\) with up to \d+ item\(s\)\. \[L\d+, " + _SPAN_RE + r"\]$")),
    ("F_INPUT_DYNAMIC_LOOP", re.compile(r"^F\d+\. Candidate \d+ iterates over a dynamic input loop \(length unknown\)\. \[L\d+, " + _SPAN_RE + r"\]$")),
    ("F_ASSERT_OPS", re.compile(r"^F\d+\. Candidate \d+ has \d+ local assertion\(s\) \([a-z_, ]+\)\. \[L\d+, " + _SPAN_RE + r"\]$")),
    ("F_OWNERSHIP_SHARED", re.compile(r"^F\d+\. Candidate \d+ delegates assertions to shared helper [A-Za-z0-9_.]+?\. \[L\d+, call .+, def .+\]$")),
    ("F_OWNERSHIP_MIXED", re.compile(r"^F\d+\. Candidate \d+ combines local assertions \(.+\) with shared helper [A-Za-z0-9_.]+? \(call .+, def .+\)\. \[L\d+\]$")),
    ("F_OWNERSHIP_CALLBACK", re.compile(r"^F\d+\. Candidate \d+ verifies assertions via callback [A-Za-z0-9_.]+?\. \[L\d+, call .+, def .+\]$")),
    ("F_CMP_TWO_STATIC_PARAM", re.compile(r"^F\d+\. Candidate \d+ \(\d+ rows\) and Candidate \d+ \(\d+ rows\) have static parameter tables of different sizes\. \[L\d+ .+; L\d+ .+\]$")),
    ("F_CMP_PARAM_VS_DYN", re.compile(r"^F\d+\. Candidate \d+ has a static parameter table \(\d+ rows\) while Candidate \d+ uses (?:a dynamic parameter table|an explicit input list|a dynamic input loop)\. \[L\d+ .+; L\d+ .+\]$")),
    ("F_CMP_PARAM_VS_UNPARAM", re.compile(r"^F\d+\. Candidate \d+ has a static parameter table \(\d+ rows\) while Candidate \d+ has no detected local parameter table or loop\. \[L\d+ .+; L\d+ .+\]$")),
    ("F_CMP_OWNERSHIP", re.compile(r"^F\d+\. Candidate \d+ uses (?:local|shared-helper|mixed local and shared-helper|callback-assisted) assertions while Candidate \d+ uses (?:local|shared-helper|mixed local and shared-helper|callback-assisted) assertions\. \[L\d+ .+; L\d+ .+\]$")),
)

_ALLOWED_LOCATION_KEYS: frozenset[str] = frozenset({
    "candidate",
    "path",
    "qualified_name",
    "start_line",
    "end_line",
    "in_p0",
})
_ALLOWED_PAYLOAD_TOP_KEYS: frozenset[str] = frozenset({"locations", "relations"})
_QUESTION_TEXT_TO_CLAUSE: dict[str, str] = {v: k for k, v in FROZEN_QUESTION_TEXT_BY_CLAUSE.items()}
_Q_LINE_RE = re.compile(r"^(Q\d+)\s+\[([^\]]+)\]\.\s+(.+)$")


def _extract_json_block(arm_text: str) -> dict[str, Any] | None:
    if not arm_text:
        return None
    m = re.search(r"```json\n(.*?)\n```", arm_text, flags=re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(1))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _match_f_template(line: str) -> str | None:
    for tpl_id, pat in _F_TEMPLATE_PATTERNS:
        if pat.match(line):
            return tpl_id
    return None


def audit_single_config_bytes(
    *,
    arm_texts: dict[str, str],
    expected_locations: list[dict[str, Any]],
    expected_locations_sha256: str,
    displayed_candidate_ids: list[str],
    base_relations: list[dict[str, Any]],
    comparison_bundle: dict[str, Any],
    heuristics_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
    model: str,
    task_id: str,
    ranker: str = "B0",
    k: int = 8,
    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
    base_s_max_bytes: int = DEFAULT_BASE_S_MAX_BYTES,
    max_questions: int = DEFAULT_MAX_QUESTIONS,
) -> dict[str, Any]:
    """Independently audit one config strictly from final UTF-8 bytes + frozen upstream objects."""
    errors: list[str] = []

    # 1. Byte budget & prefix sharing & no-delta reuse directly on final UTF-8 bytes
    for arm in FIVE_ARMS:
        if arm not in arm_texts:
            errors.append(f"missing_arm:{arm}")
            continue
        b = arm_texts[arm].encode("utf-8")
        if len(b) > total_max_bytes:
            errors.append(f"over_budget:{arm}:{len(b)}>{total_max_bytes}")

    if arm_texts.get("R", "") != "":
        errors.append("R_arm_must_be_empty")
    s_txt = arm_texts.get("S", "")
    sr_txt = arm_texts.get("S+Repo", "")
    src_txt = arm_texts.get("S+Repo+CS", "")
    if not sr_txt.startswith(s_txt):
        errors.append("prefix_mismatch:S+Repo_does_not_start_with_S")
    if not src_txt.startswith(sr_txt):
        errors.append("prefix_mismatch:S+Repo+CS_does_not_start_with_S+Repo")

    # 2. JSON payload schema whitelist (zero hidden fields!) & locations_sha256 check
    for arm in ("L", "S", "S+Repo", "S+Repo+CS"):
        txt = arm_texts.get(arm, "")
        if not expected_locations:
            if txt != "":
                errors.append(f"non_empty_arm_for_empty_locations:{arm}")
            continue
        payload = _extract_json_block(txt)
        if payload is None:
            errors.append(f"invalid_or_missing_json_block:{arm}")
            continue
        extra_top = set(payload.keys()) - _ALLOWED_PAYLOAD_TOP_KEYS
        if extra_top:
            errors.append(f"hidden_top_level_field:{arm}:{sorted(extra_top)}")
        locs = payload.get("locations")
        if not isinstance(locs, list):
            errors.append(f"missing_locations_list:{arm}")
            continue
        for li, loc_obj in enumerate(locs):
            if not isinstance(loc_obj, dict):
                errors.append(f"non_dict_location:{arm}:{li}")
                continue
            extra_lk = set(loc_obj.keys()) - _ALLOWED_LOCATION_KEYS
            if extra_lk:
                errors.append(f"hidden_location_field:{arm}:{li}:{sorted(extra_lk)}")
        if sha256_canonical(locs) != expected_locations_sha256:
            errors.append(f"locations_sha256_mismatch:{arm}")

    # 3. Parse Repo F lines & CS Q lines directly from final UTF-8 bytes & enforce strict whitelists!
    parsed_f: dict[str, tuple[str, str]] = {}  # f_label -> (inferred_template_id, raw_line)
    parsed_q: list[tuple[str, list[str], str, str]] = []  # (q_label, f_labels, inferred_clause_id, raw_line)
    section = "base"
    for raw_ln in src_txt.splitlines():
        ln = raw_ln.strip()
        if ln == REPO_FACTS_SUBHEADING:
            section = "repo"
            continue
        if ln == CS_QUESTIONS_SUBHEADING:
            section = "cs"
            continue
        if not ln:
            continue
        if section == "repo":
            tpl = _match_f_template(ln)
            if tpl is None:
                errors.append(f"forbidden_or_unwhitelisted_repo_line:{ln[:80]}")
                continue
            fl = ln.split(".", 1)[0]
            parsed_f[fl] = (tpl, ln)
        elif section == "cs":
            mq = _Q_LINE_RE.match(ln)
            if not mq:
                errors.append(f"forbidden_or_unwhitelisted_cs_line:{ln[:80]}")
                continue
            ql = mq.group(1)
            fls = [x.strip() for x in mq.group(2).split(",") if x.strip()]
            q_body = mq.group(3).strip()
            inferred_clause = _QUESTION_TEXT_TO_CLAUSE.get(q_body)
            if inferred_clause is None:
                errors.append(f"unwhitelisted_question_text:{ql}:{q_body[:80]}")
                continue
            for fl in fls:
                if fl not in parsed_f:
                    errors.append(f"missing_f_dependency:{ql}:{fl}")
            parsed_q.append((ql, fls, inferred_clause, ln))

    # No-delta reuse check directly from parsed UTF-8 bytes
    if not parsed_f and sr_txt != s_txt:
        errors.append("no_delta_reuse_violation:S+Repo_differs_without_F_lines")
    if not parsed_q and src_txt != sr_txt:
        errors.append("no_delta_reuse_violation:S+Repo+CS_differs_without_Q_lines")

    # 4. Independent byte-for-byte re-render from frozen upstream objects!
    re_res = render_five_arm_evidence_blocks(
        model=model,
        task_id=task_id,
        ranker=ranker,
        k=k,
        locations=expected_locations,
        base_relations=base_relations,
        comparison_bundle=comparison_bundle,
        heuristics_bundle=heuristics_bundle,
        fact_refs_by_id=fact_refs_by_id,
        total_max_bytes=total_max_bytes,
        base_s_max_bytes=base_s_max_bytes,
        max_questions=max_questions,
    )
    if re_res.audit_errors:
        errors.extend(f"rerender_error:{e}" for e in re_res.audit_errors)

    for arm in FIVE_ARMS:
        exp_b = re_res.arm_texts[arm].encode("utf-8")
        got_b = arm_texts.get(arm, "").encode("utf-8")
        if exp_b != got_b:
            errors.append(
                f"byte_mismatch_on_rerender:{arm}:exp={hashlib.sha256(exp_b).hexdigest()[:12]}:got={hashlib.sha256(got_b).hexdigest()[:12]}"
            )

    # 5. Independent visible-span audit directly on final UTF-8 bytes using re-rendered authoritative structured objects
    vis = audit_visible_spans_from_utf8_bytes(
        s_repo_cs_bytes=src_txt.encode("utf-8"),
        displayed_candidate_ids=displayed_candidate_ids,
        locations=expected_locations,
        rendered_repo_facts=re_res.rendered_repo_facts,
        rendered_cs_questions=re_res.rendered_cs_questions,
        fact_refs_by_id=fact_refs_by_id,
    )
    if not vis["passed"]:
        errors.extend(vis["error_messages"])

    return {
        "model": model,
        "task_id": task_id,
        "ranker": ranker,
        "k": k,
        "parsed_f_count": len(parsed_f),
        "parsed_q_count": len(parsed_q),
        "errors": errors,
        "passed": len(errors) == 0,
    }


def run_t9d_delivery_audit(
    *,
    arms_text_jsonl: Path,
    selected_candidates_jsonl: Path,
    t9a_comparisons_jsonl: Path,
    t9a_heuristics_jsonl: Path,
    fact_refs_jsonl: Path,
    stage1_root: Path,
    models: list[str],
    output_json: Path,
    source_index_cache_dir: Path | None = None,
    ranker: str = "B0",
    widths_k: tuple[int, ...] = (6, 8, 12),
    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
    base_s_max_bytes: int = DEFAULT_BASE_S_MAX_BYTES,
    max_questions: int = DEFAULT_MAX_QUESTIONS,
    workers: int = 1,
) -> dict[str, Any]:
    """Run independent T9d byte-offset audit over all configs in `arms_text_jsonl` -> `delivery-audit-v3.json`."""
    output_json.parent.mkdir(parents=True, exist_ok=True)

    sel_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in selected_candidates_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in widths_k and int(r["max_bytes"]) == total_max_bytes:
                sel_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    cmp_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_comparisons_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in widths_k:
                cmp_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    heur_by_mtk: dict[tuple[str, str, int], dict[str, Any]] = {}
    for ln in t9a_heuristics_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            if str(r["ranker"]) == ranker and int(r["k"]) in widths_k:
                heur_by_mtk[(str(r["model"]), str(r["task_id"]), int(r["k"]))] = r

    refs_by_id: dict[str, dict[str, Any]] = {}
    for ln in fact_refs_jsonl.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            refs_by_id[str(r["ref_id"])] = r

    # Independently re-extract base `S` typed relations from read-only base workspaces
    jobs: list[tuple[Any, ...]] = []
    for m in models:
        m_s1 = stage1_root / m
        seals = {
            r["task_id"]: r
            for r in (json.loads(ln) for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip())
        }
        tgt_meta_by_tid: dict[str, dict[str, Any]] = {}
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            pf = m_s1 / sub / "plan.json"
            if pf.is_file():
                for tgt in read_json(pf).get("targets") or []:
                    tgt_meta_by_tid[tgt["task_id"]] = tgt
        for tid in sorted(tgt_meta_by_tid.keys()):
            seal = seals.get(tid)
            if not seal or seal.get("sealed") is not True:
                continue
            disp_by_k = {
                kv: list(sel_by_mtk[(m, tid, kv)]["displayed_candidate_ids"])
                for kv in widths_k
                if (m, tid, kv) in sel_by_mtk
            }
            if disp_by_k:
                jobs.append((
                    m, tid, tgt_meta_by_tid[tid], list(seal.get("canonical_p0") or []), disp_by_k,
                    str(source_index_cache_dir) if source_index_cache_dir is not None else "",
                ))

    if workers > 1 and len(jobs) > 1:
        with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
            base_rel_results = list(pool.map(_render_task_base_relations_worker, jobs))
    else:
        base_rel_results = [_render_task_base_relations_worker(j) for j in jobs]

    base_rels_by_mtk: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    for m, tid, rbk in base_rel_results:
        for kv, rels in rbk.items():
            base_rels_by_mtk[(m, tid, kv)] = rels

    checked_configs = 0
    total_f_lines = 0
    total_q_lines = 0
    failed_configs = 0
    error_counts: Counter[str] = Counter()
    sample_failures: list[dict[str, Any]] = []

    for ln in arms_text_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        rec = json.loads(ln)
        m, tid, rk, kv = str(rec["model"]), str(rec["task_id"]), str(rec["ranker"]), int(rec["k"])
        if rk != ranker or kv not in widths_k:
            continue
        sel = sel_by_mtk[(m, tid, kv)]
        res = audit_single_config_bytes(
            arm_texts=dict(rec["arm_texts"]),
            expected_locations=list(sel["locations"]),
            expected_locations_sha256=str(sel["locations_sha256"]),
            displayed_candidate_ids=list(sel["displayed_candidate_ids"]),
            base_relations=base_rels_by_mtk.get((m, tid, kv)) or [],
            comparison_bundle=cmp_by_mtk[(m, tid, kv)],
            heuristics_bundle=heur_by_mtk[(m, tid, kv)],
            fact_refs_by_id=refs_by_id,
            model=m,
            task_id=tid,
            ranker=rk,
            k=kv,
            total_max_bytes=total_max_bytes,
            base_s_max_bytes=base_s_max_bytes,
            max_questions=max_questions,
        )
        checked_configs += 1
        total_f_lines += res["parsed_f_count"]
        total_q_lines += res["parsed_q_count"]
        if not res["passed"]:
            failed_configs += 1
            for e in res["errors"]:
                error_counts[e.split(":", 1)[0]] += 1
            if len(sample_failures) < 10:
                sample_failures.append(res)

    report = {
        "schema": "v515-delivery-audit-v3",
        "renderer_version": CONSTRAINT_RENDERER_VERSION,
        "audited_at": now_utc(),
        "live_model_calls_made": 0,
        "arms_text_path": str(arms_text_jsonl),
        "arms_text_sha256": sha256_file(arms_text_jsonl),
        "checked_configs": checked_configs,
        "total_parsed_f_lines": total_f_lines,
        "total_parsed_q_lines": total_q_lines,
        "failed_configs": failed_configs,
        "error_counts_by_kind": dict(error_counts),
        "sample_failures": sample_failures,
        "passed": checked_configs > 0 and failed_configs == 0,
    }
    write_json(output_json, report)
    return report


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1.5 T9d independent byte-offset & template-whitelist auditor")
    parser.add_argument("--arms-text", type=Path, required=True)
    parser.add_argument("--selected-candidates", type=Path, required=True)
    parser.add_argument("--t9a-comparisons", type=Path, required=True)
    parser.add_argument("--t9a-heuristics", type=Path, required=True)
    parser.add_argument("--fact-refs", type=Path, required=True)
    parser.add_argument("--stage1-root", type=Path, required=True)
    parser.add_argument("--models", nargs="+", required=True)
    parser.add_argument("--output-json", type=Path, required=True)
    parser.add_argument("--source-index-cache", type=Path, default=None)
    parser.add_argument("--widths-k", nargs="+", type=int, default=[6, 8, 12])
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()

    rep = run_t9d_delivery_audit(
        arms_text_jsonl=args.arms_text,
        selected_candidates_jsonl=args.selected_candidates,
        t9a_comparisons_jsonl=args.t9a_comparisons,
        t9a_heuristics_jsonl=args.t9a_heuristics,
        fact_refs_jsonl=args.fact_refs,
        stage1_root=args.stage1_root,
        models=args.models,
        output_json=args.output_json,
        source_index_cache_dir=args.source_index_cache,
        widths_k=tuple(args.widths_k),
        workers=max(1, int(args.workers)),
    )
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0 if rep.get("passed") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
