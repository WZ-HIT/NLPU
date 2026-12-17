"""Independent delivery auditor for v5.1 `locations-relations-v1` Stage-2 materials (P5b).

Never trusts generator-reported hashes alone:
- Re-reads `materials/paired-plan.json`, `stage1_model_root/native-train-seals.jsonl`,
  `host/task-ids.json` (if present), and every `materials/arm_{R,L,S}/tasks/{tid}/prompt.txt`.
- Uses `evidence_offsets_by_arm` (UTF-8 byte offsets, never global regex) to slice
  common prefix, evidence block, JSON payload, and common suffix across `R`, `L`, `S`.
- Verifies `prefix_R == prefix_L == prefix_S` and `suffix_R == suffix_L == suffix_S` byte-for-byte.
- Parses L/S JSON in strict mode (rejecting NaN/Inf and extra keys), validates every
  location and relation `ref` against the pre-task `base` workspace, strips `"relations"`
  from `S` and verifies the rebuilt prompt is byte-identical to `arm_L/prompt.txt`.
- Emits `host/audit.json` and `host/delivery-public.csv`, exiting non-zero on any error.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence.location_renderer import (  # type: ignore
    DEFAULT_MAX_BYTES,
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    UNIFIED_CAUTION_TEXT,
    UNIFIED_SECTION_HEADING,
    canonical_json_bytes,
    sha256_canonical,
    validate_location_relation_payload,
)

LEGACY_FORBIDDEN_V2_KEYS = frozenset({
    "l_rendered_source_sha256",
    "s_rendered_source_sha256",
    "rendered_source_blocks_sha256",
    "rendered_line_ranges",
    "unrendered_fact_refs",
})


def _reject_nonfinite(tok: str) -> Any:
    raise ValueError(f"Non-finite JSON constant rejected: {tok!r}")


def _strict_json_loads(raw_bytes: bytes) -> Any:
    return json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_nonfinite)


def audit_v2_task_prompts(
    *,
    item: dict[str, Any],
    materials_dir: Path,
    model_profile: str = "",
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> dict[str, Any]:
    """Independently re-read and audit one task's `R/L/S` prompts and manifest fields under `v2`."""
    tid = str(item.get("task_id") or "")
    errors: list[str] = []

    def err(field: str, msg: str, arm: str = "*") -> None:
        errors.append(f"[{model_profile or 'model'} | {tid} | arm={arm} | {field}] {msg}")

    # 1. Reject legacy source keys mixed into v2 item
    leaked_legacy = sorted(k for k in LEGACY_FORBIDDEN_V2_KEYS if k in item)
    if leaked_legacy:
        err("schema", f"Legacy source keys forbidden in v2 plan: {leaked_legacy}")

    # 2. Check workspace & task.md
    s1_tdir = Path(str(item.get("stage1_task_dir") or ""))
    ws = s1_tdir / "workspace"
    task_md_path = s1_tdir / "experiment-inputs/task.md"
    if not ws.is_dir():
        err("workspace", f"Missing base workspace: {ws}")
    if not task_md_path.is_file():
        err("task_md", f"Missing task.md: {task_md_path}")
    else:
        actual_tmd_sha = sha256_file(task_md_path)
        if item.get("task_md_sha256") != actual_tmd_sha:
            err("task_md_sha256", f"Mismatch: manifest={item.get('task_md_sha256')} disk={actual_tmd_sha}")

    # 3. Check required triple location hashes in manifest
    loc_sha = item.get("locations_sha256")
    l_loc_sha = item.get("l_locations_sha256")
    s_loc_sha = item.get("s_locations_sha256")
    rel_sha = item.get("relations_sha256")
    if not loc_sha or not l_loc_sha or not s_loc_sha:
        err("locations_sha256", "Missing one or more required location SHA-256 digests")
    elif not (loc_sha == l_loc_sha == s_loc_sha):
        err("locations_sha256", f"Location digest mismatch: loc={loc_sha}, L={l_loc_sha}, S={s_loc_sha}")

    # 4. Read all 3 prompt files & verify SHA-256 + byte offsets
    offsets_map = item.get("evidence_offsets_by_arm")
    p_sha_map = item.get("prompt_sha256_by_arm") or {}
    if not isinstance(offsets_map, dict) or set(offsets_map.keys()) != {"R", "L", "S"}:
        err("evidence_offsets_by_arm", "Missing or incomplete evidence_offsets_by_arm")
        return {"task_id": tid, "ok": False, "errors": errors, "location_count": 0, "relation_count": 0}

    prompt_bytes: dict[str, bytes] = {}
    slices: dict[str, dict[str, bytes]] = {}
    for arm in ("R", "L", "S"):
        pf = materials_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
        if not pf.is_file():
            err("prompt", f"Missing prompt file: {pf}", arm=arm)
            continue
        raw = pf.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != p_sha_map.get(arm):
            err("prompt_sha256", f"Tamper detected: manifest={p_sha_map.get(arm)} disk={actual_sha}", arm=arm)
        prompt_bytes[arm] = raw

        off = offsets_map[arm]
        try:
            pe = int(off["prefix_end_byte"])
            es = int(off["evidence_start_byte"])
            ee = int(off["evidence_end_byte"])
            ss = int(off["suffix_start_byte"])
            tb = int(off["total_bytes"])
        except Exception as exc:
            err("evidence_offsets_by_arm", f"Malformed offsets: {exc}", arm=arm)
            continue

        if tb != len(raw) or not (0 <= pe == es <= ee == ss <= tb):
            err("evidence_offsets_by_arm", f"Invalid byte bounds: {off} vs len={len(raw)}", arm=arm)
            continue

        slices[arm] = {
            "prefix": raw[:pe],
            "evidence": raw[es:ee],
            "suffix": raw[ss:],
        }

    if len(slices) != 3:
        return {"task_id": tid, "ok": False, "errors": errors, "location_count": 0, "relation_count": 0}

    # 5. Common prefix/suffix byte equality across R, L, S
    if not (slices["R"]["prefix"] == slices["L"]["prefix"] == slices["S"]["prefix"]):
        err("common_prefix", "Prefix bytes differ across R/L/S")
    if not (slices["R"]["suffix"] == slices["L"]["suffix"] == slices["S"]["suffix"]):
        err("common_suffix", "Suffix bytes differ across R/L/S")
    if slices["R"]["evidence"] != b"":
        err("evidence", "Arm R must have empty evidence slice", arm="R")

    # Verify original task.md text is preserved inside common prefix
    if task_md_path.is_file():
        tmd_stripped = task_md_path.read_text(encoding="utf-8").strip().encode("utf-8")
        if tmd_stripped and tmd_stripped not in slices["R"]["prefix"]:
            err("task_md", "Original task.md content not preserved intact in common prefix")

    # 6. Empty vs non-empty evidence verification
    ev_l = slices["L"]["evidence"]
    ev_s = slices["S"]["evidence"]
    disp_ids = list(item.get("displayed_candidate_ids") or [])
    loc_count = 0
    rel_count = 0

    if not disp_ids:
        empty_sha = hashlib.sha256(b"[]").hexdigest()
        if ev_l != b"" or ev_s != b"":
            err("empty_locations", "Displayed candidates empty, so L and S evidence slices must be empty")
        if prompt_bytes["R"] != prompt_bytes["L"] or prompt_bytes["L"] != prompt_bytes["S"]:
            err("empty_locations", "When locations empty, R, L, S prompts must be byte-identical")
        if loc_sha != empty_sha:
            err("locations_sha256", f"Empty locations must hash to {empty_sha}, got {loc_sha}")
        if (item.get("trigger_decision") or {}).get("should_trigger"):
            err("trigger_decision", "Empty locations must not trigger")
    else:
        for arm, ev_b in (("L", ev_l), ("S", ev_s)):
            if not ev_b:
                err("evidence", "Non-empty displayed candidates but evidence slice is empty", arm=arm)
                continue
            # Exclude single leading separator newline when checking `max_bytes`
            ev_body = ev_b[1:] if ev_b.startswith(b"\n") else ev_b
            if len(ev_body) > max_bytes:
                err("byte_budget", f"Evidence block {len(ev_body)} bytes exceeds max_bytes={max_bytes}", arm=arm)
            ev_str = ev_body.decode("utf-8")
            if "Source Snippets" in ev_str:
                err("wording", "Forbidden legacy 'Source Snippets' wording in v2 evidence", arm=arm)
            if "```" in ev_str:
                err("code_fence", "Forbidden markdown code fence in v2 evidence", arm=arm)
            if UNIFIED_SECTION_HEADING not in ev_str or UNIFIED_CAUTION_TEXT not in ev_str:
                err("wording", "Missing unified section heading or caution text", arm=arm)

        # Extract JSON payloads strictly by byte offsets
        off_l = offsets_map["L"]
        off_s = offsets_map["S"]
        jl_s, jl_e = off_l.get("json_start_byte"), off_l.get("json_end_byte")
        js_s, js_e = off_s.get("json_start_byte"), off_s.get("json_end_byte")
        if not (isinstance(jl_s, int) and isinstance(jl_e, int) and isinstance(js_s, int) and isinstance(js_e, int)):
            err("json_offsets", "Missing json_start_byte/json_end_byte for non-empty evidence")
        else:
            l_json_bytes = prompt_bytes["L"][jl_s:jl_e]
            s_json_bytes = prompt_bytes["S"][js_s:js_e]
            try:
                l_payload = _strict_json_loads(l_json_bytes)
                s_payload = _strict_json_loads(s_json_bytes)
            except Exception as exc:
                err("json_parse", f"Strict JSON parse failed: {exc}")
                l_payload = None
                s_payload = None

            if l_payload is not None and s_payload is not None:
                # Re-encode canonical check
                if canonical_json_bytes(l_payload) != l_json_bytes:
                    err("canonical_json", "L JSON bytes are not canonical compact UTF-8 JSON", arm="L")
                if canonical_json_bytes(s_payload) != s_json_bytes:
                    err("canonical_json", "S JSON bytes are not canonical compact UTF-8 JSON", arm="S")

                # Strip "relations" from S and reconstruct full prompt -> must equal L prompt byte-for-byte!
                s_stripped = {k: v for k, v in s_payload.items() if k != "relations"}
                s_rebuilt_prompt = (
                    prompt_bytes["S"][:js_s]
                    + canonical_json_bytes(s_stripped)
                    + prompt_bytes["S"][js_e:]
                )
                if s_rebuilt_prompt != prompt_bytes["L"]:
                    err("ls_prompt_parity", "Rebuilt prompt after stripping S.relations is NOT byte-identical to arm L prompt")

                # Validate schema, whitelist, and every ref against base workspace
                if ws.is_dir():
                    v_errs = validate_location_relation_payload(l_payload, s_payload, ws)
                    for ve in v_errs:
                        err("payload_validation", ve)

                # Recompute and compare hashes with manifest
                re_l_loc_sha = sha256_canonical(l_payload.get("locations", []))
                re_s_loc_sha = sha256_canonical(s_payload.get("locations", []))
                re_rel_sha = sha256_canonical(s_payload.get("relations", []))
                if re_l_loc_sha != l_loc_sha or re_s_loc_sha != s_loc_sha or re_l_loc_sha != loc_sha:
                    err(
                        "locations_sha256",
                        f"Recomputed location hash mismatch: re_L={re_l_loc_sha}, re_S={re_s_loc_sha}, manifest={loc_sha}",
                    )
                if re_rel_sha != rel_sha:
                    err("relations_sha256", f"Recomputed relations hash mismatch: re={re_rel_sha}, manifest={rel_sha}")

                # Check displayed_candidate_ids match actual locations order
                actual_disp = [f"{x['path']}::{x['qualified_name']}" for x in l_payload.get("locations", [])]
                if actual_disp != disp_ids:
                    err("displayed_candidate_ids", f"Manifest {disp_ids} != prompt locations {actual_disp}")
                loc_count = len(actual_disp)
                rel_count = len(s_payload.get("relations", []))

    # 7. Trigger visibility check (zero hidden triggers)
    disp_set = set(disp_ids)
    for rsn in (item.get("trigger_decision") or {}).get("reasons") or []:
        cands = rsn.get("candidates") or []
        hidden = [c for c in cands if c not in disp_set]
        if hidden:
            err("trigger_decision", f"Hidden candidate(s) in trigger_decision: {hidden}")

    return {
        "task_id": tid,
        "ok": len(errors) == 0,
        "errors": errors,
        "location_count": loc_count,
        "relation_count": rel_count,
        "no_relation": bool(item.get("no_relation", rel_count == 0)),
        "l_bytes": int(item.get("l_bytes") or 0),
        "s_bytes": int(item.get("s_bytes") or 0),
        "byte_diff": int(item.get("byte_diff") or 0),
        "extra_ref_path_count": len(item.get("extra_ref_paths") or []),
        "extra_ref_line_count": len(item.get("extra_ref_lines") or []),
        "pre_trigger": bool((item.get("pre_display_trigger") or {}).get("should_trigger")),
        "final_trigger": bool((item.get("trigger_decision") or {}).get("should_trigger")),
        "trigger_locations_only": bool(item.get("trigger_locations_only")),
    }


def audit_delivery_run(
    *,
    run_dir: Path,
    stage1_model_root: Path,
    expect_mode: str = EVIDENCE_MODE_LOCATIONS_RELATIONS,
) -> dict[str, Any]:
    """Run full independent audit on `run_dir` (`materials/` + `host/`), emitting `host/audit.json` & `host/delivery-public.csv`."""
    materials_dir = run_dir / "materials"
    host_dir = run_dir / "host"
    host_dir.mkdir(parents=True, exist_ok=True)

    plan_path = materials_dir / "paired-plan.json"
    seals_path = stage1_model_root / "native-train-seals.jsonl"
    global_errors: list[str] = []

    if not plan_path.is_file():
        global_errors.append(f"Missing paired-plan.json: {plan_path}")
    if not seals_path.is_file():
        global_errors.append(f"Missing native-train-seals.jsonl: {seals_path}")

    if global_errors:
        report = {
            "schema": "v51-delivery-audit-v1",
            "audited_at": now_utc(),
            "passed": False,
            "global_errors": global_errors,
            "task_error_count": 0,
            "tasks_audited": 0,
        }
        write_json(host_dir / "audit.json", report)
        return report

    # Verify host/manifest.sha256 if present
    manifest_sha_f = host_dir / "manifest.sha256"
    actual_plan_sha = sha256_file(plan_path)
    if manifest_sha_f.is_file():
        recorded_sha = manifest_sha_f.read_text(encoding="utf-8").strip().split()[0]
        if recorded_sha != actual_plan_sha:
            global_errors.append(f"host/manifest.sha256 mismatch: recorded={recorded_sha} actual={actual_plan_sha}")

    plan = read_json(plan_path)
    model_profile = str(plan.get("model_profile") or "")
    if plan.get("evidence_mode") != expect_mode:
        global_errors.append(f"evidence_mode mismatch: expected {expect_mode!r}, got {plan.get('evidence_mode')!r}")
    if expect_mode == EVIDENCE_MODE_LOCATIONS_RELATIONS and plan.get("schema") != "v51-stage2-paired-plan-v2":
        global_errors.append(f"schema mismatch: expected 'v51-stage2-paired-plan-v2', got {plan.get('schema')!r}")
    if plan.get("live_model_calls_made") != 0:
        global_errors.append(f"Expected live_model_calls_made == 0, got {plan.get('live_model_calls_made')!r}")

    seals_by_tid: dict[str, dict[str, Any]] = {}
    for ln in seals_path.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        rec = json.loads(ln)
        seals_by_tid[rec["task_id"]] = rec

    # Check host/task-ids.json if present
    task_ids_f = host_dir / "task-ids.json"
    expected_task_ids: list[str] | None = None
    if task_ids_f.is_file():
        expected_task_ids = read_json(task_ids_f)

    items = plan.get("items") or []
    seen_tids: set[str] = set()
    task_results: list[dict[str, Any]] = []
    all_task_errors: list[str] = []

    for it in items:
        tid = str(it.get("task_id") or "")
        if tid in seen_tids:
            global_errors.append(f"Duplicate task_id in paired-plan.json: {tid}")
            continue
        seen_tids.add(tid)

        seal = seals_by_tid.get(tid)
        extra_errs: list[str] = []
        if seal is None:
            extra_errs.append(f"[{model_profile} | {tid} | seal] Missing from native-train-seals.jsonl")
        else:
            if seal.get("sealed") is not True:
                extra_errs.append(f"[{model_profile} | {tid} | seal] Unsealed task included in paired-plan.json")
            if seal.get("model_profile") != model_profile:
                extra_errs.append(f"[{model_profile} | {tid} | seal] Cross-model seal profile {seal.get('model_profile')!r}")
            if list(seal.get("canonical_p0") or []) != list(it.get("canonical_p0") or []):
                extra_errs.append(f"[{model_profile} | {tid} | p0] canonical_p0 mismatch against Stage-1 seal")

        res = audit_v2_task_prompts(item=it, materials_dir=materials_dir, model_profile=model_profile)
        if extra_errs:
            res["errors"].extend(extra_errs)
            res["ok"] = False
        all_task_errors.extend(res["errors"])
        task_results.append({
            **res,
            "dataset": it.get("dataset", ""),
            "prompt_sha256_R": (it.get("prompt_sha256_by_arm") or {}).get("R", ""),
            "prompt_sha256_L": (it.get("prompt_sha256_by_arm") or {}).get("L", ""),
            "prompt_sha256_S": (it.get("prompt_sha256_by_arm") or {}).get("S", ""),
            "locations_sha256": it.get("locations_sha256", ""),
            "relations_sha256": it.get("relations_sha256", ""),
        })

    if expected_task_ids is not None:
        if sorted(seen_tids) != sorted(expected_task_ids):
            global_errors.append(
                f"Task ID set mismatch vs host/task-ids.json: plan={len(seen_tids)}, expected={len(expected_task_ids)}"
            )

    # Write host/delivery-public.csv
    csv_path = host_dir / "delivery-public.csv"
    fieldnames = [
        "task_id", "dataset", "ok", "error_count", "location_count", "relation_count",
        "no_relation", "l_bytes", "s_bytes", "byte_diff",
        "extra_ref_path_count", "extra_ref_line_count",
        "pre_trigger", "final_trigger", "trigger_locations_only",
        "locations_sha256", "relations_sha256",
        "prompt_sha256_R", "prompt_sha256_L", "prompt_sha256_S",
    ]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames)
        w.writeheader()
        for tr in task_results:
            w.writerow({
                "task_id": tr["task_id"],
                "dataset": tr["dataset"],
                "ok": tr["ok"],
                "error_count": len(tr["errors"]),
                "location_count": tr["location_count"],
                "relation_count": tr["relation_count"],
                "no_relation": tr["no_relation"],
                "l_bytes": tr["l_bytes"],
                "s_bytes": tr["s_bytes"],
                "byte_diff": tr["byte_diff"],
                "extra_ref_path_count": tr["extra_ref_path_count"],
                "extra_ref_line_count": tr["extra_ref_line_count"],
                "pre_trigger": tr["pre_trigger"],
                "final_trigger": tr["final_trigger"],
                "trigger_locations_only": tr["trigger_locations_only"],
                "locations_sha256": tr["locations_sha256"],
                "relations_sha256": tr["relations_sha256"],
                "prompt_sha256_R": tr["prompt_sha256_R"],
                "prompt_sha256_L": tr["prompt_sha256_L"],
                "prompt_sha256_S": tr["prompt_sha256_S"],
            })

    passed = (len(global_errors) == 0) and (len(all_task_errors) == 0)
    report = {
        "schema": "v51-delivery-audit-v1",
        "audited_at": now_utc(),
        "run_dir": str(run_dir),
        "model_profile": model_profile,
        "evidence_mode": plan.get("evidence_mode"),
        "plan_schema": plan.get("schema"),
        "plan_sha256": actual_plan_sha,
        "passed": passed,
        "tasks_audited": len(task_results),
        "prompts_audited": len(task_results) * 3,
        "tasks_passed": sum(1 for r in task_results if r["ok"]),
        "tasks_failed": sum(1 for r in task_results if not r["ok"]),
        "empty_location_tasks": sum(1 for r in task_results if r["location_count"] == 0),
        "no_relation_tasks": sum(1 for r in task_results if r["no_relation"]),
        "pre_trigger_tasks": sum(1 for r in task_results if r["pre_trigger"]),
        "final_trigger_tasks": sum(1 for r in task_results if r["final_trigger"]),
        "trigger_locations_only_tasks": sum(1 for r in task_results if r["trigger_locations_only"]),
        "total_locations_displayed": sum(r["location_count"] for r in task_results),
        "total_relations_displayed": sum(r["relation_count"] for r in task_results),
        "global_errors": global_errors,
        "task_error_count": len(all_task_errors),
        "sample_errors": all_task_errors[:30],
        "delivery_public_csv": str(csv_path),
    }
    write_json(host_dir / "audit.json", report)
    return report


def _main() -> int:
    parser = argparse.ArgumentParser(description="Independent delivery auditor for v5.1 Stage-2 materials (P5b)")
    parser.add_argument("--run-dir", type=Path, required=True, help="Model run directory containing materials/ and host/")
    parser.add_argument("--stage1-model-root", type=Path, required=True, help="Stage-1 sealed model root")
    parser.add_argument("--expect-mode", default=EVIDENCE_MODE_LOCATIONS_RELATIONS)
    args = parser.parse_args()

    res = audit_delivery_run(
        run_dir=args.run_dir,
        stage1_model_root=args.stage1_model_root,
        expect_mode=args.expect_mode,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0 if res["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
