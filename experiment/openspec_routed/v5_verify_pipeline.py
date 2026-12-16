"""Post-exploration selective verification pipeline (`Native+Verify v5`).

Implements the complete 5-arm shared-`P₀` causal ablation (`A`, `B`, `C`, `D`, `E`):
- Stage 1: Isolated Native exploration (`A_raw`) -> deterministic AST + cross-file MRO
  identity normalization -> frozen `P₀` (`Group A`), shared identically across all arms.
- Step 1: Demand-coupled deterministic dual-gate triage (`Gate-C` omission gaps,
  `Gate-D` over-selection risks; `|P₀| == 1` valid singletons never trigger `Gate-D`).
- Stage 2: Fresh-context verification (`120k` rollout token cap, `900s` timeout):
  - `B`: Equal-trigger, equal-budget free second-pass review (no `v5` diagnostics/tools).
  - `C`: Demand-coupled omission check only (`P₁ = P₀ ∪ ValidAdd`).
  - `D`: Counterevidence edit-necessity pruning only (`P₁ = P₀ \\ ValidRemove`).
  - `E`: Joint verification (`P₁ = (P₀ ∪ ValidAdd) \\ ValidRemove`).
  - Safe fallback: Any Pass-2 timeout/format failure falls back to `P₁ = P₀` and is
    recorded explicitly under `p2_fallback_count`; Stage-1 unsealed failures stay in the
    denominator and are never counted as true-negative `[]` hits.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import queue
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any
import yaml

from .external_baselines import (
    NATIVE_TECH_DIRS,
    PORTABLE_NATIVE_ENTRYPOINT,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    authorize_baseline_output,
    extract_last_agent_message_from_jsonl,
    parse_native_final_response,
    prepare_baseline_split_run,
    run_authorized_baseline_targets,
    run_baseline_offline_probes,
    testcases_to_detection_draft,
)
from .model_profiles import (
    DEFAULT_MODEL_PROFILE,
    resolve_model_profile,
    resolve_secret_file,
    verify_profile_bundle,
)
from .multirepo_runner import (
    AGENT_IMAGE,
    APPARMOR_PROFILE,
    FV_RUNTIME_DIR,
    PORTABLE_SITECUSTOMIZE,
    PROXY_IMAGE,
    REFERENCE_SECURITY_TASK,
    _api_refusal,
    _extract_api_error_text,
    _hardlink_or_copy_tree,
    _make_read_only_files,
    detect_masked_benchmark_paths,
    now_utc,
    read_json,
    sha256_file,
    write_json,
)
from .scorer import score_pr_text

PROJECT = Path(__file__).resolve().parents[2]
BENCH = PROJECT / "sdd-bench/scrapy-sdd"
PUBLIC_V5_SRC = BENCH / "batch/public_v5"
PUBLIC_FV_SRC = BENCH / "batch/public_fv"
PUBLIC_DETECT_SRC = BENCH / "batch/public_detect"

for _p in (str(BENCH), str(PUBLIC_V5_SRC), str(PUBLIC_FV_SRC), str(PUBLIC_DETECT_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import contract as pub_contract  # type: ignore
import identity_resolver as id_res  # type: ignore
import repo_graph  # type: ignore
import verify_draft as vd  # type: ignore

ROLLOUT_LIMIT_TOKENS_P2 = 120_000
REMINDER_TOKENS_P2 = [20_000, 8_000]
TIMEOUT_SECONDS_P2 = 900
SUPPORTED_V5_ARMS: tuple[str, ...] = ("B", "C", "D", "E")


def extract_pass1_objective_trace(agent_jsonl_path: Path, *, max_files: int = 20) -> dict[str, Any]:
    """Extract objective file-inspection trace and optional final commentary from Pass-1 `agent.jsonl`.

    Does NOT rely on separate `reasoning` events (which Native logs do not emit).
    """
    if not agent_jsonl_path.is_file():
        return {"command_count": 0, "touched_py_files": [], "assistant_note": None}

    cmd_count = 0
    touched: list[str] = []
    seen_f: set[str] = set()
    assistant_messages: list[str] = []
    py_re = re.compile(r"(?<![A-Za-z0-9_/.-])([A-Za-z0-9_][A-Za-z0-9_./-]*\.py)\b")

    for line in agent_jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") != "item.completed":
            continue
        item = ev.get("item") or {}
        itype = item.get("type")
        if itype == "command_execution":
            cmd_count += 1
            cmd_str = str(item.get("command") or "")
            for m in py_re.findall(cmd_str):
                clean = m.lstrip("./")
                if clean.startswith("workspace/"):
                    clean = clean[len("workspace/") :]
                if clean not in seen_f and not clean.startswith(("scratch/", "/scratch/")):
                    seen_f.add(clean)
                    touched.append(clean)
        elif itype == "agent_message":
            txt = str(item.get("text") or "").strip()
            if txt:
                assistant_messages.append(txt)

    # Check if there is any non-JSON commentary before the final JSON answer
    note: str | None = None
    for msg in reversed(assistant_messages[:-1] if len(assistant_messages) > 1 else []):
        if not msg.startswith("{") and len(msg) >= 15:
            note = msg[:1200]
            break

    return {
        "command_count": cmd_count,
        "touched_py_files": touched[:max_files],
        "assistant_note": note,
    }


def _triage_filename(round_tag: str = "") -> str:
    return f"v5-{round_tag}-p0-triage.json" if round_tag else "v5-p0-triage.json"


def _meta_dirname(round_tag: str = "") -> str:
    return f"v5-meta-{round_tag}" if round_tag else "v5-meta"


def freeze_p0_and_triage(
    *,
    stage1_dir: Path,
    data_root: Path,
    round_tag: str = "",
) -> dict[str, Any]:
    """Build canonical shared `P₀` (`Group A`) and run deterministic `Gate-C`/`Gate-D` triage."""
    plan = read_json(stage1_dir / "plan.json")
    if plan.get("baseline_method") != "native":
        raise ValueError(f"Expected Stage-1 native baseline directory, got {plan.get('baseline_method')!r}")

    split_manifest = read_json(data_root / "split-manifest.json")
    rec_by_tid = {r["task_id"]: r for r in split_manifest["records"]}
    enriched_by_tid: dict[str, dict[str, Any]] = {}
    enriched_path = data_root / "ten-repo-enriched-prs.jsonl"
    if enriched_path.is_file():
        for ln in enriched_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                enriched_by_tid[obj["task_id"]] = obj

    db_path = stage1_dir / "ledger.sqlite3"
    ledger_states: dict[str, str] = {}
    if db_path.is_file():
        with sqlite3.connect(db_path) as db:
            for tid, st in db.execute("SELECT task_id, state FROM runs"):
                ledger_states[tid] = st

    triage_rows: list[dict[str, Any]] = []
    gate_c_cnt = 0
    gate_d_cnt = 0
    gate_any_cnt = 0
    sealed_cnt = 0
    singleton_total = 0
    singleton_passthrough = 0

    for t in plan["targets"]:
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        ws_dir = t_dir / "workspace"
        meta_dir = t_dir / _meta_dirname(round_tag)
        meta_dir.mkdir(parents=True, exist_ok=True)

        seal_path = t_dir / "seal.json"
        seal_state = ledger_states.get(tid)
        if seal_state is None and seal_path.is_file():
            seal_state = read_json(seal_path).get("state")
        p0_sealed = seal_state == "DETECT_SEALED"

        raw_parsed_path = t_dir / "output/native-parsed.json"
        a_raw: list[str] = []
        if p0_sealed and raw_parsed_path.is_file():
            a_raw = list(read_json(raw_parsed_path).get("testcases") or [])

        task_md = (t_dir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        enr = enriched_by_tid.get(tid, {})
        has_inlined_issues = bool(enr.get("inlined_issues")) or (
            int(rec_by_tid.get(tid, {}).get("inlined_issue_count") or 0) > 0
        )
        stage1_route = str(t.get("diagnostic_stage1_route") or "")
        if not stage1_route:
            sc = score_pr_text(
                title=str(enr.get("title") or rec_by_tid.get(tid, {}).get("title") or ""),
                pr_body=str(enr.get("body") or ""),
                inlined_issues=list(enr.get("inlined_issues") or []),
            )
            stage1_route = sc["stage1_route"]

        if not p0_sealed:
            row = {
                "task_id": tid,
                "repo": t["repo"],
                "task_dir": str(t_dir),
                "p0_sealed": False,
                "stage1_state": seal_state or "MISSING",
                "has_inlined_issues": has_inlined_issues,
                "stage1_route": stage1_route,
                "a_raw": [],
                "p0": [],
                "identity_counts": {},
                "gate_c_triggered": False,
                "gate_c_reasons": [],
                "gate_d_triggered": False,
                "gate_d_reasons": [],
                "triggers_by_arm": {"B": False, "C": False, "D": False, "E": False},
            }
            write_json(meta_dir / "p0-evidence-pack.json", row)
            triage_rows.append(row)
            continue

        sealed_cnt += 1
        graph = repo_graph.build_or_load_repo_test_graph(ws_dir)
        id_audit = id_res.resolve_test_identity_list(ws_dir, a_raw, graph=graph)
        gate_eval = vd.evaluate_v5_gates(
            ws_dir, task_md, stage1_route, id_audit, graph=graph
        )
        p1_trace = extract_pass1_objective_trace(t_dir / "output/agent.jsonl")

        p0 = gate_eval["p0"]
        gc = gate_eval["gate_c_triggered"]
        gd = gate_eval["gate_d_triggered"]
        g_any = gc or gd
        if gc:
            gate_c_cnt += 1
        if gd:
            gate_d_cnt += 1
        if g_any:
            gate_any_cnt += 1
        if len(p0) == 1:
            singleton_total += 1
            if not g_any:
                singleton_passthrough += 1

        # Save canonical Group-A draft alongside raw draft
        write_json(
            meta_dir / "group-a-canonical-draft.json",
            testcases_to_detection_draft(p0, reason="v5 canonicalized P0 (Group A)"),
        )
        pack = {
            "task_id": tid,
            "repo": t["repo"],
            "p0_sealed": True,
            "has_inlined_issues": has_inlined_issues,
            "stage1_route": stage1_route,
            "a_raw": a_raw,
            "p0": p0,
            "p0_count": len(p0),
            "identity_counts": id_audit["counts_by_status"],
            "identity_records": id_audit["records"],
            "pass1_trace": p1_trace,
            "gate_c_triggered": gc,
            "gate_c_reasons": gate_eval["gate_c_reasons"],
            "gate_d_triggered": gd,
            "gate_d_reasons": gate_eval["gate_d_reasons"],
            "structural_notes": gate_eval["structural_notes"],
            "task_signals": gate_eval["task_signals"],
            "clusters": gate_eval["profile_pack"]["clusters"],
            "candidates": gate_eval["profile_pack"]["candidates"],
        }
        write_json(meta_dir / "p0-evidence-pack.json", pack)

        triage_rows.append({
            "task_id": tid,
            "repo": t["repo"],
            "task_dir": str(t_dir),
            "p0_sealed": True,
            "stage1_state": "DETECT_SEALED",
            "has_inlined_issues": has_inlined_issues,
            "stage1_route": stage1_route,
            "a_raw": a_raw,
            "p0": p0,
            "p0_count": len(p0),
            "identity_counts": id_audit["counts_by_status"],
            "gate_c_triggered": gc,
            "gate_c_reasons": gate_eval["gate_c_reasons"],
            "gate_d_triggered": gd,
            "gate_d_reasons": gate_eval["gate_d_reasons"],
            "triggers_by_arm": {
                "B": g_any,
                "C": gc,
                "D": gd,
                "E": g_any,
            },
        })

    n_total = len(plan["targets"])
    summary = {
        "schema": "v5-p0-triage-v1",
        "created_at": now_utc(),
        "stage1_dir": str(stage1_dir),
        "data_root": str(data_root),
        "model_profile": plan.get("model_profile"),
        "total_tasks": n_total,
        "p0_sealed_tasks": sealed_cnt,
        "gate_c_triggered_count": gate_c_cnt,
        "gate_d_triggered_count": gate_d_cnt,
        "gate_e_or_b_triggered_count": gate_any_cnt,
        "gate_e_trigger_rate_over_sealed": round(gate_any_cnt / sealed_cnt, 4) if sealed_cnt else 0.0,
        "singleton_p0_total": singleton_total,
        "singleton_p0_passthrough": singleton_passthrough,
        "singleton_protection_rate": round(singleton_passthrough / singleton_total, 4) if singleton_total else 1.0,
        "tasks": triage_rows,
    }
    out_file = stage1_dir / _triage_filename(round_tag)
    write_json(out_file, summary)
    return summary


def render_arm_b_free_review_prompt(
    *,
    task_md: str,
    p0: list[str],
    pass1_trace: dict[str, Any],
) -> str:
    """Equal-budget free second-pass review prompt for Control Arm `B` (zero v5 rules/tools)."""
    p0_json = json.dumps({"testcases": p0}, ensure_ascii=False, indent=2)
    touched = pass1_trace.get("touched_py_files") or []
    touched_line = ", ".join(touched[:12]) if touched else "(none recorded)"
    return (
        "Re-verify the initial test-localization draft below against the development task "
        "and the read-only base repository at /workspace.\n\n"
        "Investigate using local tools (grep, find, python3, and /scratch for temporary "
        "static-analysis scripts). Project runtime dependencies are intentionally not "
        "pre-installed in the container Python environment; use python3 for static/AST/text "
        "inspection of /workspace rather than importing project runtime libraries. "
        "Do not modify /workspace, run tests, install dependencies, or access external sources.\n\n"
        "Report existing source test functions or methods whose own contents require updates. "
        "Count each parameterized source method once. Exclude helpers, fixtures, newly added "
        "or deleted tests, and renames or moves of a test itself. Keep the initial draft "
        "unchanged unless repository evidence justifies adding a missed test or removing an "
        "unnecessary one.\n\n"
        "Your final answer must contain only a JSON object in this format:\n"
        '{"testcases": ["tests/test_example.py::TestExample.test_method"]}\n\n'
        "--- Initial Draft P0 ---\n"
        f"{p0_json}\n"
        f"Files inspected during Pass 1: {touched_line}\n\n"
        "--- Task Description (/task-input/task.md) ---\n"
        f"{task_md.strip()}\n"
    )


def render_v5_delta_prompt(
    *,
    arm: str,
    task_md: str,
    pack: dict[str, Any],
    mypy_available: bool = False,
) -> str:
    """Render structured evidence-driven delta-patch prompt for Arm `C`, `D`, or `E`."""
    if arm not in {"C", "D", "E"}:
        raise ValueError(f"Invalid delta arm: {arm!r}")
    p0: list[str] = pack["p0"]
    cands: dict[str, Any] = pack.get("candidates", {})
    clusters: list[dict[str, Any]] = pack.get("clusters", [])
    allow_add = arm in {"C", "E"} and bool(pack.get("gate_c_triggered") or arm == "C")
    allow_rem = arm in {"D", "E"} and bool(pack.get("gate_d_triggered") or arm == "D")

    lines: list[str] = [
        "Perform selective second-pass verification of the frozen initial test-localization draft P0.",
        "",
        "Environment & Evidence Rules:",
        "- /workspace is a read-only base snapshot; /scratch is writable for temporary AST/Python scripts.",
        "- Project runtime dependencies are intentionally not pre-installed; use python3 for static/AST inspection only.",
        "- Helper CLI `/run/v5-tools/verify_draft.py` is available:",
        "  * `python3 /run/v5-tools/verify_draft.py summary`",
        "  * `python3 /run/v5-tools/verify_draft.py inspect-cluster --cluster CL-01 --limit 15`",
        "  * `python3 /run/v5-tools/verify_draft.py check-patch /scratch/delta.json`",
    ]
    if mypy_available:
        lines.append(
            "- For type-annotation scope checks, offline `/run/fv-tools/fv.py mypy-diff` is also available."
        )

    lines.extend([
        "",
        "Three-State Epistemic Rule (CRITICAL):",
        "1. CONFIRMED_EDIT: Direct assertion/exception/signature/mock/annotation conflict or explicit task scope -> KEEP (or ADD if missing).",
        "2. CONFIRMED_NO_EDIT: Concrete source counterevidence proves this test method body needs NO edit -> REMOVE.",
        "3. INSUFFICIENT_EVIDENCE: Cannot prove must-edit AND cannot prove concrete counterevidence -> KEEP P0 UNCHANGED.",
        "Both additions and removals require independent `/workspace` `file:line` evidence.",
        "",
        f"--- Frozen Initial Draft P0 (count = {len(p0)}) ---",
    ])

    if len(p0) == 0:
        lines.append("P0 = [] (empty)")
    elif len(p0) <= 15:
        for cid in p0:
            cp = cands.get(cid, {})
            lines.append(
                f"- {cid} (line {cp.get('lineno', '?')}, cluster={cp.get('cluster_id', '?')}, "
                f"direct_body={cp.get('has_direct_in_body_target')}, "
                f"raises={cp.get('raises_targets', [])}, warns={cp.get('warns_targets', [])}, "
                f"parametrized={cp.get('is_parametrized')})"
            )
    else:
        lines.append(
            f"P0 contains {len(p0)} methods folded into {len(clusters)} AST equivalence clusters "
            "(use `verify_draft.py inspect-cluster` to inspect members):"
        )
        for cl in clusters[:12]:
            lines.append(
                f"- {cl['cluster_id']}: count={cl['count']}, dir={cl['directory']}, "
                f"directness={cl['directness']}, assertion={cl['assertion_kind']}, "
                f"samples={cl['sample_ids'][:3]}"
            )

    if allow_add:
        lines.extend([
            "",
            "--- Active Gate-C Omission Checks (Additions Permitted) ---",
            json.dumps(pack.get("gate_c_reasons", []), ensure_ascii=False, indent=2),
        ])
        if pack.get("structural_notes"):
            lines.extend([
                "Supplementary structural facts:",
                json.dumps(pack["structural_notes"], ensure_ascii=False, indent=2),
            ])
        lines.append(
            "Omission Guidance: Check each flagged gap against /workspace. Add an existing `def test_*` "
            "method ONLY if its own method body requires modification (or serves as the established "
            "parameterized/symmetric host for the requirement). If all existing tests remain valid without "
            "in-body edits (e.g. brand-new test or production-only fix), leave `\"add\": []`."
        )
    else:
        lines.extend([
            "",
            "--- Additions Disabled in This Arm ---",
            'You MUST set `"add": []`.',
        ])

    if allow_rem:
        lines.extend([
            "",
            "--- Active Gate-D Over-Selection Checks (Counterevidence Removals Permitted) ---",
            json.dumps(pack.get("gate_d_reasons", []), ensure_ascii=False, indent=2),
            "Allowed `counterevidence_type` values (cite exact `/workspace` `file:line` in `source_location`):",
            "- NORMALIZED_INPUT_NO_TRIGGER: Test input after base code normalization/conversion does not trigger the change.",
            "- COMPATIBLE_DEFAULT_PRESERVED: Optional backward-compatible addition leaves this default caller's semantics intact.",
            "- SHARED_FIXTURE_OR_HELPER_SUFFICIENT: Editing a shared fixture or test helper resolves all callers without editing this method body.",
            "- MODULE_LEVEL_IMPORT_SUFFICIENT: Editing top-level module imports/aliases suffices without editing this method body.",
            "- DISJOINT_SCOPE_OR_INTERFACE: Task changes an interface/module disjoint from what this test exercises.",
            "- ALREADY_HANDLED_OR_ORTHOGONAL: Test already handles the warning/error or asserts an orthogonal property.",
            "For large clusters, you may remove an entire cluster via `remove_clusters` while preserving specific methods in `keep_exceptions`.",
        ])
    else:
        lines.extend([
            "",
            "--- Removals Disabled in This Arm ---",
            'You MUST set `"remove": []` and `"remove_clusters": []`.',
        ])

    lines.extend([
        "",
        "Before finishing, validate your delta JSON with:",
        "`python3 /run/v5-tools/verify_draft.py check-patch /scratch/delta.json`",
        "",
        "Your final response MUST contain ONLY a valid JSON object matching this exact schema:",
        "{",
        '  "add": [',
        '    {"test_id": "path/to/test_x.py::TestA.test_b", "requirement": "...", "source_evidence": "pkg/mod.py:42", "edit_location": "path/to/test_x.py:88"}',
        "  ],",
        '  "remove": [',
        '    {"test_id": "path/to/test_x.py::test_c", "counterevidence_type": "NORMALIZED_INPUT_NO_TRIGGER", "counterevidence": "...", "source_location": "pkg/mod.py:105"}',
        "  ],",
        '  "remove_clusters": []',
        "}",
        "",
        "--- Task Description (/task-input/task.md) ---",
        task_md.strip(),
        "",
    ])
    return "\n".join(lines)


def _v5_p2_launch_cmd(model_profile: str) -> str:
    spec = resolve_model_profile(model_profile)
    catalog_parent = str(Path(spec.catalog_relpath).parent)
    return (
        "set -eu; "
        "export CODEX_HOME=/run/sdd-home/.codex-run; "
        f'mkdir -p "$CODEX_HOME/{catalog_parent}"; '
        'cp /run/sdd-home/.codex/config.toml "$CODEX_HOME/config.toml"; '
        f'cp /run/sdd-home/.codex/{spec.config_filename} "$CODEX_HOME/{spec.config_filename}"; '
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} "
        f'"$CODEX_HOME/{spec.catalog_relpath}"; '
        f"exec timeout --foreground --signal=TERM --kill-after=30s {TIMEOUT_SECONDS_P2}s "
        f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} "
        "--ephemeral --json --add-dir /scratch --output-last-message /output/final-response.txt "
        '-c \'shell_environment_policy.set.BASH_ENV="/run/native-shell-env.sh"\' '
        "--color never -C /workspace -"
    )


def render_v5_p2_compose(
    *,
    arm: str,
    project_name: str,
    task_id: str,
    workspace_dir: Path,
    scratch_dir: Path,
    task_input_dir: Path,
    output_dir: Path,
    runtime_dir: Path,
    seccomp_path: Path,
    haproxy_cfg_path: Path,
    entrypoint_path: Path,
    sitecustomize_path: Path,
    subnet_octet: int,
    masked_site_packages: list[str],
    include_secret: bool,
    model_profile: str,
    secret_file: Path | None = None,
    v5_tools_dir: Path | None = None,
    evidence_pack_path: Path | None = None,
    mount_fv_mypy: bool = False,
) -> dict[str, Any]:
    """Render isolated Stage-2 verification Compose definition on dedicated `10.247.<slot>.0/24`."""
    spec = resolve_model_profile(model_profile)
    subnet_prefix = f"10.247.{subnet_octet}."

    tmpfs_list = [
        "/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=1073741824",
        "/tmp:rw,nosuid,nodev,mode=1777,uid=1007,gid=1007,size=1073741824",
        "/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m",
        "/opt/sdd-tools:ro,nosuid,nodev,noexec,mode=0555,size=1m",
    ]
    for mask_path in masked_site_packages:
        tmpfs_list.append(f"{mask_path}:ro,nosuid,nodev,noexec,mode=0555,size=1m")

    native_shell_env_src = entrypoint_path.parent / "native-shell-env.sh"
    volumes: list[dict[str, Any]] = [
        {"type": "bind", "source": str(entrypoint_path), "target": "/run/baseline-entrypoint.sh", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(native_shell_env_src), "target": "/run/native-shell-env.sh", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(sitecustomize_path), "target": "/opt/sdd-policy/sitecustomize.py", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(workspace_dir), "target": "/workspace", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(scratch_dir), "target": "/scratch", "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(output_dir), "target": "/output", "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(task_input_dir), "target": "/task-input", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / "config.toml"), "target": "/run/sdd-home/.codex/config.toml", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.config_filename), "target": f"/run/sdd-home/.codex/{spec.config_filename}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/run/sdd-home/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/home/bench/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
    ]

    if arm in {"C", "D", "E"}:
        assert v5_tools_dir is not None and evidence_pack_path is not None
        volumes.extend([
            {"type": "bind", "source": str(v5_tools_dir), "target": "/run/v5-tools", "read_only": True, "bind": {"create_host_path": False}},
            {"type": "bind", "source": str(evidence_pack_path.parent), "target": "/run/v5-meta", "read_only": True, "bind": {"create_host_path": False}},
        ])
        if mount_fv_mypy and FV_RUNTIME_DIR.is_dir():
            volumes.extend([
                {"type": "bind", "source": str(PUBLIC_FV_SRC), "target": "/run/fv-tools", "read_only": True, "bind": {"create_host_path": False}},
                {"type": "bind", "source": str(FV_RUNTIME_DIR), "target": "/run/fv-runtime", "read_only": True, "bind": {"create_host_path": False}},
            ])

    env = {
        "BASH_ENV": "/run/native-shell-env.sh",
        "CODEX_HOME": "/run/sdd-home/.codex",
        "HOME": "/run/sdd-home",
        "LANG": "C.UTF-8",
        "NATIVE_RUN_ID": project_name,
        "NPM_CONFIG_CACHE": "/run/sdd-home/.cache/npm",
        "PATH": "/opt/sdd-policy/bin:/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
        "PIP_CACHE_DIR": "/run/sdd-home/.cache/pip",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONPATH": "/opt/sdd-policy",
        "PYTHONPYCACHEPREFIX": "/run/sdd-home/.cache/pycache",
        "PYTHONUNBUFFERED": "1",
        "SDD_AGENT_NO_TESTS": "1",
        "TOX_WORK_DIR": "/run/sdd-home/.cache/tox",
        "UV_CACHE_DIR": "/run/sdd-home/.cache/uv",
        "XDG_CACHE_HOME": "/run/sdd-home/.cache",
    }

    agent_svc: dict[str, Any] = {
        "profiles": ["v5-verify"],
        "cap_drop": ["ALL"],
        "cpus": 4,
        "command": ["sleep", "infinity"],
        "entrypoint": ["/bin/sh", "/run/baseline-entrypoint.sh"],
        "environment": env,
        "extra_hosts": [f"{spec.provider_host}={subnet_prefix}2"],
        "image": AGENT_IMAGE,
        "init": True,
        "labels": {
            "sdd.v5_arm": arm,
            "sdd.role": "agent",
            "sdd.stage": "detect-v5-p2",
            "sdd.task": task_id,
            "sdd.model_profile": spec.profile_name,
        },
        "mem_limit": "8589934592",
        "memswap_limit": "8589934592",
        "networks": {"v5-verify-private": {"ipv4_address": f"{subnet_prefix}3"}},
        "pids_limit": 512,
        "platform": "linux/amd64",
        "pull_policy": "never",
        "read_only": True,
        "restart": "no",
        "security_opt": [
            "no-new-privileges:true",
            f"seccomp={seccomp_path}",
            f"apparmor={APPARMOR_PROFILE}",
        ],
        "tmpfs": tmpfs_list,
        "user": "1007:1007",
        "volumes": volumes,
        "working_dir": "/workspace",
    }
    if include_secret:
        agent_svc["secrets"] = [{"source": spec.secret_name, "target": spec.secret_target}]
        agent_svc["depends_on"] = {"v5-verify-proxy": {"condition": "service_healthy"}}

    proxy_svc: dict[str, Any] = {
        "profiles": ["v5-verify"],
        "cap_drop": ["ALL"],
        "command": ["haproxy", "-W", "-db", "-f", "/usr/local/etc/haproxy/haproxy.cfg"],
        "cpus": 1,
        "healthcheck": {
            "test": ["CMD", "haproxy", "-c", "-f", "/usr/local/etc/haproxy/haproxy.cfg"],
            "interval": "2s",
            "timeout": "2s",
            "retries": 5,
        },
        "image": PROXY_IMAGE,
        "init": True,
        "mem_limit": "268435456",
        "memswap_limit": "268435456",
        "networks": {
            "v5-verify-private": {"ipv4_address": f"{subnet_prefix}2"},
            "v5-verify-uplink": {},
        },
        "pids_limit": 64,
        "platform": "linux/amd64",
        "pull_policy": "never",
        "read_only": True,
        "restart": "no",
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": ["/tmp:rw,nosuid,nodev,noexec,size=16777216"],
        "volumes": [
            {"type": "bind", "source": str(haproxy_cfg_path), "target": "/usr/local/etc/haproxy/haproxy.cfg", "read_only": True, "bind": {"create_host_path": False}}
        ],
    }

    doc: dict[str, Any] = {
        "name": project_name,
        "services": {
            "v5-verify-agent": agent_svc,
            "v5-verify-proxy": proxy_svc,
        },
        "networks": {
            "v5-verify-private": {
                "driver": "bridge",
                "internal": True,
                "ipam": {"config": [{"subnet": f"{subnet_prefix}0/24"}]},
            },
            "v5-verify-uplink": {"driver": "bridge"},
        },
    }
    if include_secret:
        eff_secret = resolve_secret_file(spec) if secret_file is None else secret_file
        doc["secrets"] = {
            spec.secret_name: {
                "name": f"{project_name}_{spec.secret_name}",
                "file": str(eff_secret),
            }
        }
    return doc


def _prepare_v5_tools_bundle(dst_dir: Path) -> None:
    """Assemble standalone stdlib-only `/run/v5-tools` directory for read-only container bind."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    for src_file in (
        PUBLIC_V5_SRC / "identity_resolver.py",
        PUBLIC_V5_SRC / "verify_draft.py",
        PUBLIC_FV_SRC / "repo_graph.py",
        PUBLIC_DETECT_SRC / "contract.py",
    ):
        shutil.copy2(src_file, dst_dir / src_file.name)
    (dst_dir / "verify_draft.py").chmod(0o555)
    _make_read_only_files(dst_dir)


def _strip_v5_entrypoint_fv_denial(native_ep: str) -> str:
    """Allow optional `/run/fv-tools` mount in Stage-2 typing tasks while preserving all isolation checks."""
    return native_ep.replace(
        'test ! -e /run/fv-tools || {\n  echo "/run/fv-tools must not be mounted in native baseline" >&2\n  exit 66\n}\n',
        "",
    )


def prepare_v5_arm_run(
    *,
    stage1_dir: Path,
    arm: str,
    output_dir: Path,
    round_tag: str = "",
    reuse_sealed_from_dir: Path | None = None,
    reuse_single_gate_c_dir: Path | None = None,
    reuse_single_gate_d_dir: Path | None = None,
) -> dict[str, Any]:
    """Prepare a Stage-2 verification directory (`B`, `C`, `D`, or `E`) branched from frozen `stage1_dir`."""
    if arm not in SUPPORTED_V5_ARMS:
        raise ValueError(f"Unsupported v5 arm: {arm!r}; expected one of {SUPPORTED_V5_ARMS}")
    if output_dir.exists():
        raise ValueError(f"Output directory already exists: {output_dir}")

    triage_path = stage1_dir / _triage_filename(round_tag)
    if not triage_path.is_file():
        raise FileNotFoundError(f"Run freeze_p0_and_triage on {stage1_dir} first (missing {triage_path})")
    triage = read_json(triage_path)
    s1_plan = read_json(stage1_dir / "plan.json")
    model_profile = s1_plan.get("model_profile", DEFAULT_MODEL_PROFILE)
    spec = resolve_model_profile(model_profile)

    output_dir.mkdir(parents=True)
    exec_root = output_dir / "execution-root"
    runtime_dst = exec_root / "runtime"
    src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
    shutil.copytree(src_runtime, runtime_dst)

    cfg_toml_path = runtime_dst / "config.toml"
    cfg_txt = cfg_toml_path.read_text(encoding="utf-8")
    assert "limit_tokens = 100000" in cfg_txt
    cfg_txt = cfg_txt.replace("limit_tokens = 100000", f"limit_tokens = {ROLLOUT_LIMIT_TOKENS_P2}")
    cfg_txt = re.sub(
        r"reminder_at_remaining_tokens\s*=\s*\[[^\]]+\]",
        f"reminder_at_remaining_tokens = {REMINDER_TOKENS_P2}",
        cfg_txt,
    )
    cfg_toml_path.write_text(cfg_txt, encoding="utf-8")
    parsed_toml = tomllib.loads(cfg_toml_path.read_text(encoding="utf-8"))
    assert parsed_toml["features"]["rollout_budget"]["limit_tokens"] == ROLLOUT_LIMIT_TOKENS_P2
    verify_profile_bundle(spec, runtime_dst, BENCH)

    v5_tools_dst = exec_root / "v5_tools"
    if arm in {"C", "D", "E"}:
        _prepare_v5_tools_bundle(v5_tools_dst)

    sec_dir = exec_root / "security"
    sec_dir.mkdir(parents=True)
    shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
    shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
    ep_file = sec_dir / "v5-entrypoint.sh"
    ep_txt = (
        PORTABLE_NATIVE_ENTRYPOINT
        if arm == "B"
        else _strip_v5_entrypoint_fv_denial(PORTABLE_NATIVE_ENTRYPOINT)
    )
    ep_file.write_text(ep_txt, encoding="utf-8")
    ep_file.chmod(0o555)
    nse_file = sec_dir / "native-shell-env.sh"
    nse_file.write_text(PORTABLE_NATIVE_SHELL_ENV, encoding="utf-8")
    nse_file.chmod(0o444)
    sc_file = sec_dir / "sitecustomize.py"
    sc_file.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
    sc_file.chmod(0o444)
    _make_read_only_files(sec_dir)

    masked_paths = detect_masked_benchmark_paths()
    targets: list[dict[str, Any]] = []
    triggered_count = 0
    passthrough_count = 0
    unsealed_p0_count = 0

    for row in triage["tasks"]:
        tid = row["task_id"]
        s1_tdir = Path(row["task_dir"])
        pack = read_json(s1_tdir / _meta_dirname(round_tag) / "p0-evidence-pack.json")

        t_dir = output_dir / "tasks" / tid
        plan_dir = t_dir / "planning-artifacts"
        out_attempt_dir = t_dir / "output"
        scratch_dir = t_dir / "scratch"
        meta_dir = t_dir / "v5-meta"
        for d in (plan_dir, out_attempt_dir, scratch_dir, meta_dir):
            d.mkdir(parents=True, exist_ok=True)
        for td in NATIVE_TECH_DIRS:
            (scratch_dir / td).mkdir(parents=True, exist_ok=True)
        os.chmod(plan_dir, 0o777)
        os.chmod(out_attempt_dir, 0o777)

        triggered = bool(row["p0_sealed"] and row["triggers_by_arm"][arm])
        mount_mypy = bool(
            arm in {"C", "D", "E"}
            and pack.get("task_signals", {}).get("mentions_typing_change")
        )
        pack_for_arm = {**pack, "arm": arm}
        pack_path = meta_dir / "p0-evidence-pack.json"
        write_json(pack_path, pack_for_arm)
        os.chmod(pack_path, 0o444)

        task_md = (s1_tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        if triggered:
            triggered_count += 1
            prompt_txt = (
                render_arm_b_free_review_prompt(
                    task_md=task_md,
                    p0=pack["p0"],
                    pass1_trace=pack.get("pass1_trace", {}),
                )
                if arm == "B"
                else render_v5_delta_prompt(
                    arm=arm,
                    task_md=task_md,
                    pack=pack_for_arm,
                    mypy_available=mount_mypy,
                )
            )
            (t_dir / "prompt.txt").write_text(prompt_txt, encoding="utf-8")
            cand_reuse_dir: Path | None = reuse_sealed_from_dir
            reuse_source_arm: str | None = None
            if cand_reuse_dir is None and arm == "E":
                if bool(row.get("gate_c_triggered")) and not bool(row.get("gate_d_triggered")) and reuse_single_gate_c_dir is not None:
                    cand_reuse_dir = reuse_single_gate_c_dir
                    reuse_source_arm = "C"
                elif bool(row.get("gate_d_triggered")) and not bool(row.get("gate_c_triggered")) and reuse_single_gate_d_dir is not None:
                    cand_reuse_dir = reuse_single_gate_d_dir
                    reuse_source_arm = "D"
            if cand_reuse_dir is not None:
                prev_td = cand_reuse_dir / "tasks" / tid
                prev_vf = prev_td / "output/v5-final.json"
                prev_seal = prev_td / "seal.json"
                prev_prompt = prev_td / "prompt.txt"
                prompt_matches = (
                    True
                    if reuse_source_arm is None
                    else (prev_prompt.is_file() and prev_prompt.read_text(encoding="utf-8") == prompt_txt)
                )
                if prompt_matches and prev_vf.is_file() and prev_seal.is_file() and read_json(prev_seal).get("p2_invoked") is True:
                    shutil.rmtree(out_attempt_dir, ignore_errors=True)
                    shutil.copytree(prev_td / "output", out_attempt_dir)
                    shutil.rmtree(plan_dir, ignore_errors=True)
                    shutil.copytree(prev_td / "planning-artifacts", plan_dir)
                    vf_doc = read_json(out_attempt_dir / "v5-final.json")
                    seal_doc = read_json(prev_seal)
                    if reuse_source_arm is not None:
                        vf_doc["arm"] = arm
                        vf_doc["reused_identical_single_gate_arm"] = reuse_source_arm
                        write_json(out_attempt_dir / "v5-final.json", vf_doc)
                        seal_doc["arm"] = arm
                        seal_doc["reused_identical_single_gate_arm"] = reuse_source_arm
                    write_json(t_dir / "seal.json", seal_doc)
                    with sqlite3.connect(output_dir / "ledger.sqlite3") as rdb:
                        rdb.execute("CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
                        rdb.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (tid, "DETECT_SEALED", json.dumps(seal_doc)))
        elif row["p0_sealed"]:
            passthrough_count += 1
            # Pre-seal deterministic passthrough P1 = P0 (zero Stage-2 LLM call)
            draft_doc = testcases_to_detection_draft(
                pack["p0"], reason=f"v5 arm-{arm} passthrough from frozen P0"
            )
            write_json(plan_dir / "detection-draft.json", draft_doc)
            write_json(out_attempt_dir / "v5-final.json", {
                "arm": arm,
                "mode": "PASSTHROUGH_P0",
                "p0": pack["p0"],
                "p1": pack["p0"],
                "p2_fallback": False,
            })
            write_json(t_dir / "seal.json", {
                "state": "DETECT_SEALED",
                "mode": "PASSTHROUGH_P0",
                "task_id": tid,
                "arm": arm,
                "p2_invoked": False,
                "p2_fallback": False,
                "finished_at": now_utc(),
            })
        else:
            unsealed_p0_count += 1
            write_json(t_dir / "seal.json", {
                "state": "FAILED_STAGE1_UNSEALED",
                "mode": "STAGE1_UNSEALED",
                "task_id": tid,
                "arm": arm,
                "p2_invoked": False,
                "p2_fallback": False,
                "finished_at": now_utc(),
            })

        targets.append({
            "task_id": tid,
            "repo": row["repo"],
            "task_dir": str(t_dir),
            "stage1_task_dir": str(s1_tdir),
            "workspace_dir": str(s1_tdir / "workspace"),
            "task_input_dir": str(s1_tdir / "experiment-inputs"),
            "p0_sealed": row["p0_sealed"],
            "triggered": triggered,
            "mount_fv_mypy": mount_mypy,
            "p0": row["p0"],
        })

    plan_doc = {
        "schema": "v5-arm-plan-v1",
        "created_at": now_utc(),
        "arm": arm,
        "stage1_dir": str(stage1_dir),
        "stage1_triage_sha256": sha256_file(triage_path),
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "rollout_limit_tokens_p2": ROLLOUT_LIMIT_TOKENS_P2,
        "timeout_seconds_p2": TIMEOUT_SECONDS_P2,
        "masked_site_packages": masked_paths,
        "total_targets": len(targets),
        "triggered_p2_targets": triggered_count,
        "passthrough_p0_targets": passthrough_count,
        "unsealed_p0_targets": unsealed_p0_count,
        "targets": targets,
    }
    write_json(output_dir / "plan.json", plan_doc)
    write_json(output_dir / "authorization.json", {
        "status": "UNAUTHORIZED_DRY_RUN",
        "formal_execution_authorized": False,
        "plan_sha256": sha256_file(output_dir / "plan.json"),
    })
    return plan_doc


def authorize_v5_arm(output_dir: Path, *, note: str = "Authorized by user") -> dict[str, Any]:
    plan = read_json(output_dir / "plan.json")
    spec = resolve_model_profile(plan["model_profile"])
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file: {secret_file}"
    auth = read_json(output_dir / "authorization.json")
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    auth["status"] = "AUTHORIZED"
    auth["formal_execution_authorized"] = True
    auth["authorized_at"] = now_utc()
    auth["authorization_note"] = note
    write_json(output_dir / "authorization.json", auth)
    return auth


def run_authorized_v5_arm(
    output_dir: Path,
    *,
    authorize_live: bool = False,
    max_parallel: int = 5,
    slot_base: int = 20,
) -> dict[str, Any]:
    """Execute triggered Stage-2 verification tasks with safe `P₁ = P₀` fallback on P2 errors."""
    if not authorize_live:
        raise RuntimeError("Pass --authorize-live-models explicitly to execute Stage-2 model calls")
    auth = read_json(output_dir / "authorization.json")
    if auth.get("formal_execution_authorized") is not True:
        raise RuntimeError("authorization.json is not authorized; refusing live model calls")
    plan = read_json(output_dir / "plan.json")
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")

    arm = plan["arm"]
    spec = resolve_model_profile(plan["model_profile"])
    secret_file = resolve_secret_file(spec)
    exec_root = output_dir / "execution-root"
    db_path = output_dir / "ledger.sqlite3"

    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.token_usage import record_usage

    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
        # Pre-populate passthrough & unsealed tasks idempotently
        for t in plan["targets"]:
            if not t["triggered"]:
                st = "DETECT_SEALED" if t["p0_sealed"] else "FAILED_STAGE1_UNSEALED"
                mode = "PASSTHROUGH_P0" if t["p0_sealed"] else "STAGE1_UNSEALED"
                db.execute(
                    "INSERT OR IGNORE INTO runs VALUES (?, ?, ?)",
                    (t["task_id"], st, json.dumps({"mode": mode, "p2_invoked": False})),
                )
        completed = {
            tid for tid, st in db.execute("SELECT task_id, state FROM runs")
            if st in {"DETECT_SEALED", "FAILED_STAGE1_UNSEALED"}
        }

    pending = [t for t in plan["targets"] if t["triggered"] and t["task_id"] not in completed]
    slots: queue.Queue[int] = queue.Queue()
    for s in range(1, max_parallel + 1):
        slots.put(slot_base + s)
    db_lock = threading.Lock()
    abort_event = threading.Event()

    def run_one(t: dict[str, Any]) -> tuple[str, str]:
        if abort_event.is_set():
            return t["task_id"], "ABORTED_API_REFUSAL"
        slot = slots.get()
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        ws_dir = Path(t["workspace_dir"])
        inp_dir = Path(t["task_input_dir"])
        proj = f"v5-{arm.lower()}-{tid.replace('_', '-')[:32]}-s{slot}"
        cfile = t_dir / "compose.run.yaml"
        try:
            out_dir = t_dir / "output"
            for f in out_dir.iterdir():
                f.unlink(missing_ok=True)
            for sc_child in (t_dir / "scratch").iterdir():
                if sc_child.name in NATIVE_TECH_DIRS:
                    continue
                if sc_child.is_dir():
                    shutil.rmtree(sc_child, ignore_errors=True)
                else:
                    sc_child.unlink(missing_ok=True)

            compose_doc = render_v5_p2_compose(
                arm=arm,
                project_name=proj,
                task_id=tid,
                workspace_dir=ws_dir,
                scratch_dir=t_dir / "scratch",
                task_input_dir=inp_dir,
                output_dir=out_dir,
                runtime_dir=exec_root / "runtime",
                seccomp_path=exec_root / "security/seccomp.json",
                haproxy_cfg_path=exec_root / "security/haproxy.cfg",
                entrypoint_path=exec_root / "security/v5-entrypoint.sh",
                sitecustomize_path=exec_root / "security/sitecustomize.py",
                subnet_octet=slot,
                masked_site_packages=plan["masked_site_packages"],
                include_secret=True,
                model_profile=spec.profile_name,
                secret_file=secret_file,
                v5_tools_dir=(exec_root / "v5_tools") if arm in {"C", "D", "E"} else None,
                evidence_pack_path=(t_dir / "v5-meta/p0-evidence-pack.json") if arm in {"C", "D", "E"} else None,
                mount_fv_mypy=bool(t.get("mount_fv_mypy")),
            )
            cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
            base_cmd = ["docker", "compose", "-f", str(cfile), "--profile", "v5-verify", "--project-name", proj]
            subprocess.run(
                base_cmd + ["up", "-d", "--wait", "--wait-timeout", "120", "v5-verify-proxy"],
                check=True,
                capture_output=True,
                text=True,
            )
            prompt_txt = (t_dir / "prompt.txt").read_text(encoding="utf-8")
            res = None
            for attempt in range(1, 4):
                res = subprocess.run(
                    base_cmd + [
                        "run", "--no-deps", "v5-verify-agent",
                        "/bin/sh", "-c", _v5_p2_launch_cmd(spec.profile_name),
                    ],
                    input=prompt_txt,
                    text=True,
                    capture_output=True,
                )
                err_txt = _extract_api_error_text(res.stdout, res.stderr)
                if res.returncode != 0 and res.returncode != 75 and ("429 too many" in err_txt.lower() or "rate_limit_exceeded" in err_txt):
                    if attempt < 3:
                        time.sleep(20 * attempt)
                        continue
                break
            assert res is not None
            (out_dir / "agent.jsonl").write_text(res.stdout, encoding="utf-8")
            (out_dir / "agent.stderr.log").write_text(res.stderr, encoding="utf-8")
            record_usage(out_dir / "agent.jsonl", exit_code=res.returncode)

            if _api_refusal(_extract_api_error_text(res.stdout, res.stderr), spec.profile_name):
                abort_event.set()
                return tid, "REFUSED_API_BALANCE_OR_KEY"

            pack = read_json(t_dir / "v5-meta/p0-evidence-pack.json")
            p0: list[str] = pack["p0"]
            final_txt_path = out_dir / "final-response.txt"
            final_txt = final_txt_path.read_text(encoding="utf-8") if final_txt_path.is_file() else ""
            if not final_txt.strip():
                fb = extract_last_agent_message_from_jsonl(res.stdout)
                if fb.strip():
                    final_txt = fb
                    final_txt_path.write_text(final_txt, encoding="utf-8")

            p2_fallback = False
            fallback_reason: str | None = None
            delta_detail: dict[str, Any] = {}

            try:
                if arm == "B":
                    raw_b = parse_native_final_response(final_txt)
                    id_b = id_res.resolve_test_identity_list(ws_dir, raw_b)
                    p1 = id_b["canonical_p0"]
                    delta_detail = {"raw_b_count": len(raw_b), "identity_counts": id_b["counts_by_status"]}
                else:
                    patch_obj = vd.parse_delta_patch_text(final_txt)
                    applied = vd.validate_and_apply_delta_patch(
                        repo_root=ws_dir,
                        p0=p0,
                        clusters=pack.get("clusters", []),
                        patch_obj=patch_obj,
                        arm=arm,
                        gate_c_triggered=bool(pack.get("gate_c_triggered", True)),
                        gate_d_triggered=bool(pack.get("gate_d_triggered", True)),
                    )
                    p1 = applied["p1"]
                    delta_detail = applied
            except ValueError as exc:
                # Safe deterministic fallback to valid P0 on Pass-2 timeout/fuse/parse failure
                p2_fallback = True
                fallback_reason = str(exc)
                p1 = list(p0)

            draft_path = t_dir / "planning-artifacts/detection-draft.json"
            write_json(
                draft_path,
                testcases_to_detection_draft(p1, reason=f"v5 arm-{arm} verified prediction"),
            )
            write_json(out_dir / "v5-final.json", {
                "arm": arm,
                "mode": "FALLBACK_P0" if p2_fallback else "VERIFIED_P2",
                "p0": p0,
                "p1": p1,
                "p2_fallback": p2_fallback,
                "fallback_reason": fallback_reason,
                "returncode": res.returncode,
                "delta_detail": delta_detail,
            })
            seal_doc = {
                "state": "DETECT_SEALED",
                "mode": "FALLBACK_P0" if p2_fallback else "VERIFIED_P2",
                "task_id": tid,
                "arm": arm,
                "p2_invoked": True,
                "p2_fallback": p2_fallback,
                "fallback_reason": fallback_reason,
                "returncode": res.returncode,
                "draft_sha256": sha256_file(draft_path),
                "finished_at": now_utc(),
            }
            write_json(t_dir / "seal.json", seal_doc)
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (tid, "DETECT_SEALED", json.dumps(seal_doc)))
            return tid, "DETECT_SEALED"
        finally:
            if cfile.is_file():
                try:
                    subprocess.run(
                        ["docker", "compose", "-f", str(cfile), "--profile", "v5-verify", "--project-name", proj, "down", "-v", "--remove-orphans"],
                        capture_output=True,
                        check=False,
                        timeout=60,
                    )
                except subprocess.TimeoutExpired:
                    subprocess.Popen(
                        ["docker", "compose", "-f", str(cfile), "--profile", "v5-verify", "--project-name", proj, "down", "-v", "--remove-orphans"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
            slots.put(slot)

    results: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = [pool.submit(run_one, t) for t in pending]
        for fut in as_completed(futs):
            tid, st = fut.result()
            results[tid] = st

    summary = {
        "arm": arm,
        "finished_at": now_utc(),
        "executed_p2_now": len(results),
        "total_targets": len(plan["targets"]),
        "triggered_p2_targets": plan["triggered_p2_targets"],
    }
    write_json(output_dir / "execution-status.json", {"stage": "FINISHED", **summary})
    return summary


# ----------------------- Gold-Blind Process-Metric & Paired Statistical Evaluator -----------------------

def _prf1f2(pred: set[str], gold: set[str]) -> tuple[float, float, float, float, int, int, int]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    if not pred and not gold:
        return 1.0, 1.0, 1.0, 1.0, 0, 0, 0
    p = tp / len(pred) if pred else 0.0
    r = tp / len(gold) if gold else 0.0
    f1 = (2 * p * r / (p + r)) if (p + r) > 0 else 0.0
    f2 = (5 * p * r / (4 * p + r)) if (4 * p + r) > 0 else 0.0
    return p, r, f1, f2, tp, fp, fn


def _aggregate_positive_scores(
    task_ids: list[str],
    preds_by_tid: dict[str, set[str]],
    golds_by_tid: dict[str, set[str]],
    sealed_by_tid: dict[str, bool],
) -> dict[str, Any]:
    n = len(task_ids)
    if n == 0:
        return {"n": 0}
    sum_p = sum_r = sum_f1 = sum_f2 = 0.0
    tot_tp = tot_fp = tot_fn = 0
    empty_sealed = 0
    sealed_cnt = 0
    perfect_cnt = 0
    zero_cnt = 0
    max_fp = 0
    ge20_cnt = 0

    for tid in task_ids:
        is_sealed = bool(sealed_by_tid.get(tid, False))
        pred = set(preds_by_tid.get(tid, set())) if is_sealed else set()
        gold = set(golds_by_tid[tid])
        if is_sealed:
            sealed_cnt += 1
            if not pred:
                empty_sealed += 1
        if len(pred) >= 20:
            ge20_cnt += 1
        p, r, f1, f2, tp, fp, fn = _prf1f2(pred, gold)
        sum_p += p
        sum_r += r
        sum_f1 += f1
        sum_f2 += f2
        tot_tp += tp
        tot_fp += fp
        tot_fn += fn
        max_fp = max(max_fp, fp)
        if abs(f1 - 1.0) < 1e-12:
            perfect_cnt += 1
        if f1 == 0.0:
            zero_cnt += 1

    mic_p = tot_tp / (tot_tp + tot_fp) if (tot_tp + tot_fp) else 0.0
    mic_r = tot_tp / (tot_tp + tot_fn) if (tot_tp + tot_fn) else 0.0
    mic_f1 = (2 * mic_p * mic_r / (mic_p + mic_r)) if (mic_p + mic_r) else 0.0
    mic_f2 = (5 * mic_p * mic_r / (4 * mic_p + mic_r)) if (4 * mic_p + mic_r) else 0.0

    return {
        "n": n,
        "sealed_count": sealed_cnt,
        "sealed_rate": round(sealed_cnt / n, 4),
        "macro_precision": round(sum_p / n, 4),
        "macro_recall": round(sum_r / n, 4),
        "macro_f1": round(sum_f1 / n, 4),
        "macro_f2": round(sum_f2 / n, 4),
        "micro_precision": round(mic_p, 4),
        "micro_recall": round(mic_r, 4),
        "micro_f1": round(mic_f1, 4),
        "micro_f2": round(mic_f2, 4),
        "TP": tot_tp,
        "FP": tot_fp,
        "FN": tot_fn,
        "empty_sealed_count": empty_sealed,
        "perfect_f1_count": perfect_cnt,
        "zero_f1_count": zero_cnt,
        "max_task_fp": max_fp,
        "long_list_ge20_count": ge20_cnt,
    }


def compute_paired_process_metrics(
    *,
    task_ids: list[str],
    p0_by_tid: dict[str, set[str]],
    p1_by_tid: dict[str, set[str]],
    golds_by_tid: dict[str, set[str]],
    p0_sealed_by_tid: dict[str, bool],
    n_resamples: int = 10_000,
    seed: int = 20261215,
) -> dict[str, Any]:
    """Compute +/-TP, +/-FP, Damage Rate, paired bootstrap CI, permutation p-value, and LOO range."""
    n = len(task_ids)
    if n == 0:
        return {"n": 0}

    added_tp = added_fp = removed_fp = removed_tp = 0
    zero_to_pos = pos_to_zero = 0
    p0_perfect = p0_perfect_damaged = sub_to_perfect = 0
    wins = ties = losses = 0
    f1_a_vec: list[float] = []
    f1_b_vec: list[float] = []

    for tid in task_ids:
        sealed = bool(p0_sealed_by_tid.get(tid, False))
        s0 = set(p0_by_tid.get(tid, set())) if sealed else set()
        s1 = set(p1_by_tid.get(tid, set())) if sealed else set()
        g = set(golds_by_tid[tid])

        added = s1 - s0
        removed = s0 - s1
        added_tp += len(added & g)
        added_fp += len(added - g)
        removed_tp += len(removed & g)
        removed_fp += len(removed - g)

        f1_0 = _prf1f2(s0, g)[2]
        f1_1 = _prf1f2(s1, g)[2]
        f1_a_vec.append(f1_0)
        f1_b_vec.append(f1_1)

        if f1_0 == 0.0 and f1_1 > 0.0:
            zero_to_pos += 1
        elif f1_0 > 0.0 and f1_1 == 0.0:
            pos_to_zero += 1

        if abs(f1_0 - 1.0) < 1e-12:
            p0_perfect += 1
            if f1_1 < 1.0 - 1e-12:
                p0_perfect_damaged += 1
        elif abs(f1_1 - 1.0) < 1e-12:
            sub_to_perfect += 1

        if f1_1 > f1_0 + 1e-12:
            wins += 1
        elif f1_1 < f1_0 - 1e-12:
            losses += 1
        else:
            ties += 1

    diffs = [b - a for a, b in zip(f1_a_vec, f1_b_vec)]
    obs_delta = sum(diffs) / n
    rng = random.Random(seed)

    boot_deltas: list[float] = []
    for _ in range(n_resamples):
        s = sum(diffs[rng.randrange(n)] for _ in range(n)) / n
        boot_deltas.append(s)
    boot_deltas.sort()
    ci_low = boot_deltas[int(0.025 * n_resamples)]
    ci_high = boot_deltas[int(0.975 * n_resamples)]

    non_zero_diffs = [d for d in diffs if abs(d) > 1e-12]
    if not non_zero_diffs:
        perm_p = 1.0
    else:
        extreme = 0
        obs_abs = abs(sum(non_zero_diffs))
        for _ in range(n_resamples):
            flipped = sum(d if rng.random() < 0.5 else -d for d in non_zero_diffs)
            if abs(flipped) >= obs_abs - 1e-12:
                extreme += 1
        perm_p = extreme / n_resamples

    loo_deltas: list[float] = []
    if n > 1:
        tot_diff = sum(diffs)
        for i in range(n):
            loo_deltas.append((tot_diff - diffs[i]) / (n - 1))

    add_tot = added_tp + added_fp
    rem_tot = removed_fp + removed_tp

    return {
        "n": n,
        "macro_f1_delta": round(obs_delta, 4),
        "bootstrap_95_ci": [round(ci_low, 4), round(ci_high, 4)],
        "two_sided_permutation_p": round(perm_p, 4),
        "win_tie_loss": [wins, ties, losses],
        "loo_macro_f1_delta_range": [
            round(min(loo_deltas), 4) if loo_deltas else round(obs_delta, 4),
            round(max(loo_deltas), 4) if loo_deltas else round(obs_delta, 4),
        ],
        "added_TP": added_tp,
        "added_FP": added_fp,
        "addition_precision": round(added_tp / add_tot, 4) if add_tot else None,
        "removed_FP": removed_fp,
        "removed_TP": removed_tp,
        "pruning_precision": round(removed_fp / rem_tot, 4) if rem_tot else None,
        "zero_to_positive_rescues": zero_to_pos,
        "positive_to_zero_regressions": pos_to_zero,
        "p0_perfect_total": p0_perfect,
        "p0_perfect_damaged": p0_perfect_damaged,
        "damage_rate": round(p0_perfect_damaged / p0_perfect, 4) if p0_perfect else 0.0,
        "upgraded_to_perfect": sub_to_perfect,
    }


def evaluate_negative_specificity(
    *,
    task_ids: list[str],
    p0_by_tid: dict[str, set[str]],
    arm_preds_by_tid: dict[str, set[str]],
    p0_sealed_by_tid: dict[str, bool],
) -> dict[str, Any]:
    """Evaluate True-Negative (`gold = []`) specificity keeping unsealed Stage-1 runs in denominator."""
    n = len(task_ids)
    if n == 0:
        return {"n": 0}
    sealed_cnt = 0
    true_empty_sealed = 0
    nonempty_fp_tasks = 0
    tot_fp_methods = 0
    degraded_from_p0 = 0
    rescued_to_empty_from_p0 = 0

    for tid in task_ids:
        sealed = bool(p0_sealed_by_tid.get(tid, False))
        if not sealed:
            # Unsealed Stage-1 failure is NEVER counted as true_empty!
            continue
        sealed_cnt += 1
        s0 = set(p0_by_tid.get(tid, set()))
        s1 = set(arm_preds_by_tid.get(tid, set()))
        if len(s1) == 0:
            true_empty_sealed += 1
            if len(s0) > 0:
                rescued_to_empty_from_p0 += 1
        else:
            nonempty_fp_tasks += 1
            tot_fp_methods += len(s1)
            if len(s0) == 0:
                degraded_from_p0 += 1

    return {
        "total_negative_tasks": n,
        "p0_sealed_count": sealed_cnt,
        "unsealed_failure_count": n - sealed_cnt,
        "true_empty_sealed_count": true_empty_sealed,
        "specificity_over_all": round(true_empty_sealed / n, 4),
        "nonempty_fp_task_count": nonempty_fp_tasks,
        "total_fp_methods": tot_fp_methods,
        "degraded_empty_to_fp_vs_A": degraded_from_p0,
        "pruned_fp_to_empty_vs_A": rescued_to_empty_from_p0,
    }


def _read_token_usage_summary(task_dirs: list[Path]) -> dict[str, Any]:
    tot_tokens = 0
    uncached_in = 0
    cached_in = 0
    out_tokens = 0
    counted = 0
    for td in task_dirs:
        uf = td / "output/token-usage.json"
        if not uf.is_file():
            continue
        doc = read_json(uf)
        totals = doc.get("totals") if isinstance(doc.get("totals"), dict) else doc
        if totals.get("input_tokens") is not None or totals.get("total_tokens") is not None:
            counted += 1
            in_tok = int(totals.get("input_tokens") or 0)
            c_tok = int(totals.get("cached_input_tokens") or 0)
            o_tok = int(totals.get("output_tokens") or 0)
            t_tok = int(totals.get("total_tokens") or (in_tok + o_tok))
            tot_tokens += t_tok
            cached_in += c_tok
            uncached_in += max(0, in_tok - c_tok)
            out_tokens += o_tok
    return {
        "usage_files_counted": counted,
        "total_tokens": tot_tokens,
        "uncached_input_tokens": uncached_in,
        "cached_input_tokens": cached_in,
        "output_tokens": out_tokens,
    }


def evaluate_v5_suite(
    *,
    stage1_dir: Path,
    data_root: Path,
    arm_dirs: dict[str, Path],
    is_negative_set: bool = False,
    round_tag: str = "",
) -> dict[str, Any]:
    """Aggregate-only Gold-blind evaluation across `A_raw`, `A (P₀)`, and supplied Stage-2 arms."""
    triage = read_json(stage1_dir / _triage_filename(round_tag))
    labels_path = data_root / "host-only/HOST-ten-repo-labels.json"
    if not labels_path.is_file():
        labels_path = data_root / "HOST-ten-repo-labels.json"
    labels_doc = read_json(labels_path)
    raw_labels = labels_doc.get("labels", labels_doc)

    golds_by_tid: dict[str, set[str]] = {}
    for tid, rec in raw_labels.items():
        if isinstance(rec, dict):
            g_list = rec.get("gold_testcases") or rec.get("testcases") or []
        elif isinstance(rec, list):
            g_list = rec
        else:
            g_list = []
        golds_by_tid[tid] = set(g_list)

    task_ids = [r["task_id"] for r in triage["tasks"]]
    with_issue_ids = [r["task_id"] for r in triage["tasks"] if r.get("has_inlined_issues")]
    without_issue_ids = [r["task_id"] for r in triage["tasks"] if not r.get("has_inlined_issues")]

    split_by_tid: dict[str, str] = {}
    repo_by_tid: dict[str, str] = {r["task_id"]: r["repo"] for r in triage["tasks"]}
    sm_path = data_root / "split-manifest.json"
    if sm_path.is_file():
        sm_doc = read_json(sm_path)
        for rec in sm_doc.get("records", []):
            split_by_tid[rec["task_id"]] = rec["split"]
            repo_by_tid.setdefault(rec["task_id"], rec["repo"])
    id_test_ids = [tid for tid in task_ids if split_by_tid.get(tid) == "id_test"]
    ood_test_ids = [tid for tid in task_ids if split_by_tid.get(tid) == "ood_test"]
    has_id_ood = bool(id_test_ids and ood_test_ids)
    repos_sorted = sorted({repo_by_tid[tid] for tid in task_ids if tid in repo_by_tid})

    p0_sealed = {r["task_id"]: bool(r["p0_sealed"]) for r in triage["tasks"]}
    a_raw_preds = {r["task_id"]: set(r.get("a_raw") or []) for r in triage["tasks"]}
    p0_preds = {r["task_id"]: set(r.get("p0") or []) for r in triage["tasks"]}

    stage1_usage = _read_token_usage_summary([Path(r["task_dir"]) for r in triage["tasks"]])

    arm_preds: dict[str, dict[str, set[str]]] = {}
    arm_telemetry: dict[str, dict[str, Any]] = {}
    for arm, adir in sorted(arm_dirs.items()):
        a_plan = read_json(adir / "plan.json")
        preds_here: dict[str, set[str]] = {}
        fallback_cnt = 0
        p2_dirs: list[Path] = []
        for t in a_plan["targets"]:
            tid = t["task_id"]
            td = Path(t["task_dir"])
            if t["triggered"]:
                p2_dirs.append(td)
            vf = td / "output/v5-final.json"
            if vf.is_file():
                vdoc = read_json(vf)
                preds_here[tid] = set(vdoc.get("p1") or [])
                if vdoc.get("p2_fallback"):
                    fallback_cnt += 1
            else:
                preds_here[tid] = set(p0_preds.get(tid, set()))
        arm_preds[arm] = preds_here
        arm_telemetry[arm] = {
            "triggered_p2_tasks": a_plan["triggered_p2_targets"],
            "trigger_rate": round(a_plan["triggered_p2_targets"] / len(task_ids), 4) if task_ids else 0.0,
            "p2_fallback_count": fallback_cnt,
            "pass2_token_usage": _read_token_usage_summary(p2_dirs),
        }

    if is_negative_set:
        neg_out: dict[str, Any] = {
            "schema": "v5-negative-aggregate-evaluation-v1",
            "evaluated_at": now_utc(),
            "total_tasks": len(task_ids),
            "stage1_token_usage": stage1_usage,
            "A_raw": evaluate_negative_specificity(
                task_ids=task_ids, p0_by_tid=a_raw_preds, arm_preds_by_tid=a_raw_preds, p0_sealed_by_tid=p0_sealed
            ),
            "A": evaluate_negative_specificity(
                task_ids=task_ids, p0_by_tid=p0_preds, arm_preds_by_tid=p0_preds, p0_sealed_by_tid=p0_sealed
            ),
            "arms": {
                arm: {
                    "specificity": evaluate_negative_specificity(
                        task_ids=task_ids, p0_by_tid=p0_preds, arm_preds_by_tid=preds, p0_sealed_by_tid=p0_sealed
                    ),
                    "telemetry": arm_telemetry[arm],
                }
                for arm, preds in arm_preds.items()
            },
        }
        if has_id_ood:
            neg_out["A_by_split"] = {
                "id_test": evaluate_negative_specificity(
                    task_ids=id_test_ids, p0_by_tid=p0_preds, arm_preds_by_tid=p0_preds, p0_sealed_by_tid=p0_sealed
                ),
                "ood_test": evaluate_negative_specificity(
                    task_ids=ood_test_ids, p0_by_tid=p0_preds, arm_preds_by_tid=p0_preds, p0_sealed_by_tid=p0_sealed
                ),
            }
            for arm, preds in arm_preds.items():
                neg_out["arms"][arm]["by_split"] = {
                    "id_test": evaluate_negative_specificity(
                        task_ids=id_test_ids, p0_by_tid=p0_preds, arm_preds_by_tid=preds, p0_sealed_by_tid=p0_sealed
                    ),
                    "ood_test": evaluate_negative_specificity(
                        task_ids=ood_test_ids, p0_by_tid=p0_preds, arm_preds_by_tid=preds, p0_sealed_by_tid=p0_sealed
                    ),
                }
        return neg_out

    out: dict[str, Any] = {
        "schema": "v5-positive-aggregate-evaluation-v1",
        "evaluated_at": now_utc(),
        "total_tasks": len(task_ids),
        "stage1_token_usage": stage1_usage,
        "A_raw": _aggregate_positive_scores(task_ids, a_raw_preds, golds_by_tid, p0_sealed),
        "A": {
            "all": _aggregate_positive_scores(task_ids, p0_preds, golds_by_tid, p0_sealed),
            "with_issue": _aggregate_positive_scores(with_issue_ids, p0_preds, golds_by_tid, p0_sealed),
            "without_issue": _aggregate_positive_scores(without_issue_ids, p0_preds, golds_by_tid, p0_sealed),
            "by_repo": {
                rp: _aggregate_positive_scores(
                    [tid for tid in task_ids if repo_by_tid.get(tid) == rp], p0_preds, golds_by_tid, p0_sealed
                )
                for rp in repos_sorted
            },
        },
        "arms": {},
        "contrasts": {},
    }
    if has_id_ood:
        out["A"]["id_test"] = _aggregate_positive_scores(id_test_ids, p0_preds, golds_by_tid, p0_sealed)
        out["A"]["ood_test"] = _aggregate_positive_scores(ood_test_ids, p0_preds, golds_by_tid, p0_sealed)

    for arm, preds in arm_preds.items():
        arm_entry: dict[str, Any] = {
            "all": _aggregate_positive_scores(task_ids, preds, golds_by_tid, p0_sealed),
            "with_issue": _aggregate_positive_scores(with_issue_ids, preds, golds_by_tid, p0_sealed),
            "without_issue": _aggregate_positive_scores(without_issue_ids, preds, golds_by_tid, p0_sealed),
            "by_repo": {
                rp: _aggregate_positive_scores(
                    [tid for tid in task_ids if repo_by_tid.get(tid) == rp], preds, golds_by_tid, p0_sealed
                )
                for rp in repos_sorted
            },
            "vs_A_process": compute_paired_process_metrics(
                task_ids=task_ids,
                p0_by_tid=p0_preds,
                p1_by_tid=preds,
                golds_by_tid=golds_by_tid,
                p0_sealed_by_tid=p0_sealed,
            ),
            "telemetry": arm_telemetry[arm],
        }
        if has_id_ood:
            arm_entry["id_test"] = _aggregate_positive_scores(id_test_ids, preds, golds_by_tid, p0_sealed)
            arm_entry["ood_test"] = _aggregate_positive_scores(ood_test_ids, preds, golds_by_tid, p0_sealed)
            arm_entry["vs_A_id_test"] = compute_paired_process_metrics(
                task_ids=id_test_ids, p0_by_tid=p0_preds, p1_by_tid=preds, golds_by_tid=golds_by_tid, p0_sealed_by_tid=p0_sealed
            )
            arm_entry["vs_A_ood_test"] = compute_paired_process_metrics(
                task_ids=ood_test_ids, p0_by_tid=p0_preds, p1_by_tid=preds, golds_by_tid=golds_by_tid, p0_sealed_by_tid=p0_sealed
            )
        out["arms"][arm] = arm_entry

    # Headline mechanistic contrast E - B when both E and B are present
    if "E" in arm_preds and "B" in arm_preds:
        out["contrasts"]["E_minus_B"] = compute_paired_process_metrics(
            task_ids=task_ids,
            p0_by_tid=arm_preds["B"],
            p1_by_tid=arm_preds["E"],
            golds_by_tid=golds_by_tid,
            p0_sealed_by_tid=p0_sealed,
        )
        if has_id_ood:
            out["contrasts"]["E_minus_B_id_test"] = compute_paired_process_metrics(
                task_ids=id_test_ids, p0_by_tid=arm_preds["B"], p1_by_tid=arm_preds["E"], golds_by_tid=golds_by_tid, p0_sealed_by_tid=p0_sealed
            )
            out["contrasts"]["E_minus_B_ood_test"] = compute_paired_process_metrics(
                task_ids=ood_test_ids, p0_by_tid=arm_preds["B"], p1_by_tid=arm_preds["E"], golds_by_tid=golds_by_tid, p0_sealed_by_tid=p0_sealed
            )

    return out


def prepare_v5_dev_model_stage1(
    *,
    suite_root: Path,
    model_profile: str,
    pos_data_root: Path,
    neg_data_root: Path,
) -> dict[str, Any]:
    """Idempotently prepare and offline-probe Stage-1 (`A`) directories for `Active Dev-33` and `Negative Dev-30`."""
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "pos_dev33__A_stage1"
    neg_s1 = m_root / "neg_dev30__A_stage1"

    for s1_dir, d_root in ((pos_s1, pos_data_root), (neg_s1, neg_data_root)):
        if not s1_dir.exists():
            prepare_baseline_split_run(
                data_root=d_root,
                split_name="dev",
                baseline_method="native",
                output_dir=s1_dir,
                subset_mode="active",
                model_profile=spec.profile_name,
            )
        if not (s1_dir / "offline-acceptance.json").is_file():
            run_baseline_offline_probes(s1_dir)

    return {
        "model_profile": spec.profile_name,
        "pos_stage1_dir": str(pos_s1),
        "neg_stage1_dir": str(neg_s1),
    }


def execute_v5_dev_model_suite(
    *,
    suite_root: Path,
    model_profile: str,
    pos_data_root: Path,
    neg_data_root: Path,
    authorize_live: bool = False,
    max_parallel: int = 5,
    slot_base: int = 20,
    round_tag: str = "",
    note: str = "Explicitly authorized by user for Milestone V5-2 Dev suite",
) -> dict[str, Any]:
    """Run authorized V5-2 Dev suite for one model (supporting non-destructive `round_tag` Stage-2 calibration)."""
    if not authorize_live:
        raise RuntimeError("Pass --authorize-live-models explicitly")
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "pos_dev33__A_stage1"
    neg_s1 = m_root / "neg_dev30__A_stage1"
    assert (pos_s1 / "offline-acceptance.json").is_file(), f"Run prepare-dev-stage1 first for {pos_s1}"
    assert (neg_s1 / "offline-acceptance.json").is_file(), f"Run prepare-dev-stage1 first for {neg_s1}"
    arm_prefix = f"{round_tag}_" if round_tag else ""
    eval_prefix = f"v5-{round_tag}-" if round_tag else "v5-"

    # 1. Stage-1 Positive Dev-33 (A) — idempotently skips all 33 if already sealed
    print(f"[{spec.profile_name}] Authorizing & running Stage-1 Active Dev-33 (A)...", flush=True)
    authorize_baseline_output(pos_s1, note=note)
    run_authorized_baseline_targets(
        pos_s1, authorize_live=True, max_parallel=max_parallel, slot_base=slot_base
    )
    print(f"[{spec.profile_name}] Triaging Active Dev-33 P0 (round={round_tag or 'r1'})...", flush=True)
    pos_triage = freeze_p0_and_triage(stage1_dir=pos_s1, data_root=pos_data_root, round_tag=round_tag)

    # 2. Stage-2 Positive Dev-33 Arms B, C, D, E
    pos_arm_dirs: dict[str, Path] = {}
    prev_b_dir = (m_root / "pos_dev33__arm_B") if round_tag and (m_root / "pos_dev33__arm_B").is_dir() else None
    for idx_a, arm in enumerate(("B", "C", "D", "E"), start=1):
        adir = m_root / f"pos_dev33__{arm_prefix}arm_{arm}"
        pos_arm_dirs[arm] = adir
        if not (adir / "plan.json").is_file():
            prepare_v5_arm_run(
                stage1_dir=pos_s1,
                arm=arm,
                output_dir=adir,
                round_tag=round_tag,
                reuse_sealed_from_dir=(prev_b_dir if arm == "B" else None),
            )
        authorize_v5_arm(adir, note=note)
        print(f"[{spec.profile_name}] Running Stage-2 Active Dev-33 Arm {arm} (round={round_tag or 'r1'})...", flush=True)
        run_authorized_v5_arm(
            adir,
            authorize_live=True,
            max_parallel=max_parallel,
            slot_base=slot_base + idx_a * 10,
        )

    pos_eval = evaluate_v5_suite(
        stage1_dir=pos_s1,
        data_root=pos_data_root,
        arm_dirs=pos_arm_dirs,
        is_negative_set=False,
        round_tag=round_tag,
    )
    write_json(m_root / f"{eval_prefix}pos-dev33-evaluation.json", pos_eval)

    # 3. Stage-1 Negative Dev-30 (A) + Stage-2 Arm E
    print(f"[{spec.profile_name}] Authorizing & running Stage-1 Negative Dev-30 (A)...", flush=True)
    authorize_baseline_output(neg_s1, note=note)
    run_authorized_baseline_targets(
        neg_s1, authorize_live=True, max_parallel=max_parallel, slot_base=slot_base + 50
    )
    print(f"[{spec.profile_name}] Triaging Negative Dev-30 P0 (round={round_tag or 'r1'})...", flush=True)
    neg_triage = freeze_p0_and_triage(stage1_dir=neg_s1, data_root=neg_data_root, round_tag=round_tag)

    neg_e_dir = m_root / f"neg_dev30__{arm_prefix}arm_E"
    if not (neg_e_dir / "plan.json").is_file():
        prepare_v5_arm_run(stage1_dir=neg_s1, arm="E", output_dir=neg_e_dir, round_tag=round_tag)
    authorize_v5_arm(neg_e_dir, note=note)
    print(f"[{spec.profile_name}] Running Stage-2 Negative Dev-30 Arm E (round={round_tag or 'r1'})...", flush=True)
    run_authorized_v5_arm(
        neg_e_dir,
        authorize_live=True,
        max_parallel=max_parallel,
        slot_base=slot_base + 60,
    )

    neg_eval = evaluate_v5_suite(
        stage1_dir=neg_s1,
        data_root=neg_data_root,
        arm_dirs={"E": neg_e_dir},
        is_negative_set=True,
        round_tag=round_tag,
    )
    write_json(m_root / f"{eval_prefix}neg-dev30-evaluation.json", neg_eval)

    combined = {
        "schema": "v5-dev-model-evaluation-v1",
        "round_tag": round_tag or "r1",
        "completed_at": now_utc(),
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "positive_dev33_triage_summary": {k: v for k, v in pos_triage.items() if k != "tasks"},
        "negative_dev30_triage_summary": {k: v for k, v in neg_triage.items() if k != "tasks"},
        "positive_dev33": pos_eval,
        "negative_dev30": neg_eval,
    }
    out_comb = m_root / f"{eval_prefix}dev-evaluation.json"
    write_json(out_comb, combined)
    print(f"[{spec.profile_name}] COMPLETE -> {out_comb}", flush=True)
    return combined


def write_v5_final_freeze_manifest(out_path: Path, *, note: str = "User approved V5-2 2-round Dev freeze") -> dict[str, Any]:
    """Write cryptographic freeze manifest locking v5 static verification rules & prompts before V5-3 Test runs."""
    v5_pub_dir = BENCH / "batch/public_v5"
    doc = {
        "schema": "v5-final-freeze-manifest-v1",
        "frozen_at": now_utc(),
        "note": note,
        "frozen_policy": {
            "stage1": "Isolated Native Codex free exploration (250k tokens, 2700s, 10-package + vendored masking)",
            "identity_canonicalization": "AST + MRO canonicalization (VALID_DIRECT, VALID_INHERITED_NORMALIZED, INVALID_*)",
            "gate_c": "Demand-coupled omission checks (C1..C5) with strict direct-impact CONFIRMED_EDIT prompt",
            "gate_d": "D1_DEPENDENCY_AVALANCHE (len(P0) >= 25 and len(files(P0)) >= 4) with counterevidence removal",
            "stage2_budget": {"rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_P2, "timeout_seconds": TIMEOUT_SECONDS_P2},
        },
        "locked_module_sha256": {
            "identity_resolver.py": sha256_file(v5_pub_dir / "identity_resolver.py"),
            "verify_draft.py": sha256_file(v5_pub_dir / "verify_draft.py"),
            "v5_verify_pipeline.py": sha256_file(Path(__file__).resolve()),
        },
    }
    write_json(out_path, doc)
    return doc


def verify_v5_final_freeze_manifest(freeze_path: Path) -> dict[str, Any]:
    """Assert locked SHA-256 digests of frozen v5 modules match `v5-final-freeze.json` prior to Test execution."""
    if not freeze_path.is_file():
        raise FileNotFoundError(f"Missing v5 freeze manifest: {freeze_path}")
    doc = read_json(freeze_path)
    expected = doc.get("locked_module_sha256") or {}
    v5_pub_dir = BENCH / "batch/public_v5"
    actual = {
        "identity_resolver.py": sha256_file(v5_pub_dir / "identity_resolver.py"),
        "verify_draft.py": sha256_file(v5_pub_dir / "verify_draft.py"),
        "v5_verify_pipeline.py": sha256_file(Path(__file__).resolve()),
    }
    for k, exp_hash in expected.items():
        if actual.get(k) != exp_hash:
            raise RuntimeError(f"Freeze hash mismatch on {k}: expected {exp_hash}, got {actual.get(k)}")
    return doc


def prepare_v5_test_model_stage1(
    *,
    suite_root: Path,
    model_profile: str,
    pos_data_root: Path,
    neg_data_root: Path,
) -> dict[str, Any]:
    """Idempotently prepare and offline-probe Stage-1 (`A`) directories for `T1 Active Test-93` and `T2 Negative Test-80`."""
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "pos_test93__A_stage1"
    neg_s1 = m_root / "neg_test80__A_stage1"

    for s1_dir, d_root in ((pos_s1, pos_data_root), (neg_s1, neg_data_root)):
        if not s1_dir.exists():
            prepare_baseline_split_run(
                data_root=d_root,
                split_name="test_all",
                baseline_method="native",
                output_dir=s1_dir,
                subset_mode="active",
                model_profile=spec.profile_name,
            )
        if not (s1_dir / "offline-acceptance.json").is_file():
            run_baseline_offline_probes(s1_dir)

    return {
        "model_profile": spec.profile_name,
        "pos_stage1_dir": str(pos_s1),
        "neg_stage1_dir": str(neg_s1),
    }


def execute_v5_test_model_suite(
    *,
    suite_root: Path,
    freeze_manifest: Path,
    model_profile: str,
    pos_data_root: Path,
    neg_data_root: Path,
    authorize_live: bool = False,
    max_parallel: int = 5,
    slot_base: int = 20,
    note: str = "Explicitly authorized by user for Milestone V5-3 frozen Test-93 + Neg-Test-80 evaluation",
) -> dict[str, Any]:
    """Run cryptographically frozen V5-3 Test suite (`T1 Active Test-93` A-E + `T2 Negative Test-80` A/E) for one model."""
    if not authorize_live:
        raise RuntimeError("Pass --authorize-live-models explicitly")
    freeze_doc = verify_v5_final_freeze_manifest(freeze_manifest)
    spec = resolve_model_profile(model_profile)
    m_root = suite_root / spec.profile_name
    pos_s1 = m_root / "pos_test93__A_stage1"
    neg_s1 = m_root / "neg_test80__A_stage1"
    assert (pos_s1 / "offline-acceptance.json").is_file(), f"Run prepare-test-stage1 first for {pos_s1}"
    assert (neg_s1 / "offline-acceptance.json").is_file(), f"Run prepare-test-stage1 first for {neg_s1}"

    # 1. Stage-1 T1 Active Test-93 (A)
    print(f"[{spec.profile_name}] Authorizing & running Stage-1 T1 Active Test-93 (A)...", flush=True)
    authorize_baseline_output(pos_s1, note=note)
    run_authorized_baseline_targets(
        pos_s1, authorize_live=True, max_parallel=max_parallel, slot_base=slot_base
    )
    print(f"[{spec.profile_name}] Triaging T1 Active Test-93 P0...", flush=True)
    pos_triage = freeze_p0_and_triage(stage1_dir=pos_s1, data_root=pos_data_root)

    # 2. Stage-2 T1 Active Test-93 Arms B, C, D, E (with exact prompt-verified single-gate C/D reuse for E)
    pos_arm_dirs: dict[str, Path] = {}
    for idx_a, arm in enumerate(("B", "C", "D", "E"), start=1):
        adir = m_root / f"pos_test93__arm_{arm}"
        pos_arm_dirs[arm] = adir
        if not (adir / "plan.json").is_file():
            prepare_v5_arm_run(
                stage1_dir=pos_s1,
                arm=arm,
                output_dir=adir,
                reuse_single_gate_c_dir=(pos_arm_dirs.get("C") if arm == "E" else None),
                reuse_single_gate_d_dir=(pos_arm_dirs.get("D") if arm == "E" else None),
            )
        authorize_v5_arm(adir, note=note)
        print(f"[{spec.profile_name}] Running Stage-2 T1 Active Test-93 Arm {arm}...", flush=True)
        run_authorized_v5_arm(
            adir,
            authorize_live=True,
            max_parallel=max_parallel,
            slot_base=slot_base + idx_a * 10,
        )

    pos_eval = evaluate_v5_suite(
        stage1_dir=pos_s1,
        data_root=pos_data_root,
        arm_dirs=pos_arm_dirs,
        is_negative_set=False,
    )
    write_json(m_root / "v5-pos-test93-evaluation.json", pos_eval)

    # 3. Stage-1 T2 Negative Test-80 (A) + Stage-2 Arm E
    print(f"[{spec.profile_name}] Authorizing & running Stage-1 T2 Negative Test-80 (A)...", flush=True)
    authorize_baseline_output(neg_s1, note=note)
    run_authorized_baseline_targets(
        neg_s1, authorize_live=True, max_parallel=max_parallel, slot_base=slot_base + 50
    )
    print(f"[{spec.profile_name}] Triaging T2 Negative Test-80 P0...", flush=True)
    neg_triage = freeze_p0_and_triage(stage1_dir=neg_s1, data_root=neg_data_root)

    neg_e_dir = m_root / "neg_test80__arm_E"
    if not (neg_e_dir / "plan.json").is_file():
        prepare_v5_arm_run(stage1_dir=neg_s1, arm="E", output_dir=neg_e_dir)
    authorize_v5_arm(neg_e_dir, note=note)
    print(f"[{spec.profile_name}] Running Stage-2 T2 Negative Test-80 Arm E...", flush=True)
    run_authorized_v5_arm(
        neg_e_dir,
        authorize_live=True,
        max_parallel=max_parallel,
        slot_base=slot_base + 60,
    )

    neg_eval = evaluate_v5_suite(
        stage1_dir=neg_s1,
        data_root=neg_data_root,
        arm_dirs={"E": neg_e_dir},
        is_negative_set=True,
    )
    write_json(m_root / "v5-neg-test80-evaluation.json", neg_eval)

    combined = {
        "schema": "v5-test-model-evaluation-v1",
        "completed_at": now_utc(),
        "freeze_manifest_sha256": sha256_file(freeze_manifest),
        "frozen_at": freeze_doc["frozen_at"],
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "positive_test93_triage_summary": {k: v for k, v in pos_triage.items() if k != "tasks"},
        "negative_test80_triage_summary": {k: v for k, v in neg_triage.items() if k != "tasks"},
        "positive_test93": pos_eval,
        "negative_test80": neg_eval,
    }
    out_comb = m_root / "v5-test-evaluation.json"
    write_json(out_comb, combined)
    print(f"[{spec.profile_name}] TEST COMPLETE -> {out_comb}", flush=True)
    return combined


def _main() -> int:
    parser = argparse.ArgumentParser(description="Native+Verify v5 pipeline CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tr = sub.add_parser("triage-p0", help="Canonicalize Stage-1 Native output into P0 and evaluate Gate-C/D")
    p_tr.add_argument("--stage1-dir", type=Path, required=True)
    p_tr.add_argument("--data-root", type=Path, required=True)

    p_pr = sub.add_parser("prepare-arm", help="Prepare Stage-2 arm directory (B, C, D, or E)")
    p_pr.add_argument("--stage1-dir", type=Path, required=True)
    p_pr.add_argument("--arm", choices=SUPPORTED_V5_ARMS, required=True)
    p_pr.add_argument("--output-dir", type=Path, required=True)

    p_au = sub.add_parser("authorize-arm", help="Authorize Stage-2 arm directory")
    p_au.add_argument("--output-dir", type=Path, required=True)
    p_au.add_argument("--note", default="Explicitly authorized by user")

    p_rn = sub.add_parser("run-arm", help="Run authorized Stage-2 arm targets")
    p_rn.add_argument("--output-dir", type=Path, required=True)
    p_rn.add_argument("--authorize-live-models", action="store_true")
    p_rn.add_argument("--max-parallel", type=int, default=5)
    p_rn.add_argument("--slot-base", type=int, default=20)

    p_ev = sub.add_parser("evaluate", help="Gold-blind aggregate & paired process-metric evaluation")
    p_ev.add_argument("--stage1-dir", type=Path, required=True)
    p_ev.add_argument("--data-root", type=Path, required=True)
    p_ev.add_argument("--arm", action="append", default=[], help="ARM=PATH pairs, e.g. B=/path/to/arm_b")
    p_ev.add_argument("--negative", action="store_true")
    p_ev.add_argument("--out", type=Path, required=True)

    p_pds = sub.add_parser("prepare-dev-stage1", help="Prepare & offline-probe Stage-1 Dev-33 + Neg-Dev-30")
    p_pds.add_argument("--suite-root", type=Path, required=True)
    p_pds.add_argument("--model-profile", required=True)
    p_pds.add_argument("--pos-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1"))
    p_pds.add_argument("--neg-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1"))

    p_rds = sub.add_parser("run-dev-model", help="Run authorized V5-2 Dev suite (Dev-33 A-E + Neg-Dev-30 A/E) for one model")
    p_rds.add_argument("--suite-root", type=Path, required=True)
    p_rds.add_argument("--model-profile", required=True)
    p_rds.add_argument("--pos-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1"))
    p_rds.add_argument("--neg-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1"))
    p_rds.add_argument("--authorize-live-models", action="store_true")
    p_rds.add_argument("--max-parallel", type=int, default=5)
    p_rds.add_argument("--slot-base", type=int, default=20)
    p_rds.add_argument("--round-tag", default="", help="Optional Stage-2 calibration round tag, e.g. r2")
    p_rds.add_argument("--note", default="Explicitly authorized by user for Milestone V5-2 Dev suite")

    p_wfz = sub.add_parser("write-freeze", help="Write cryptographic v5-final-freeze.json manifest")
    p_wfz.add_argument("--out", type=Path, required=True)
    p_wfz.add_argument("--note", default="User approved V5-2 2-round Dev freeze")

    p_pts = sub.add_parser("prepare-test-stage1", help="Prepare & offline-probe Stage-1 T1 Test-93 + T2 Neg-Test-80")
    p_pts.add_argument("--suite-root", type=Path, required=True)
    p_pts.add_argument("--model-profile", required=True)
    p_pts.add_argument("--pos-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1"))
    p_pts.add_argument("--neg-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1"))

    p_rts = sub.add_parser("run-test-model", help="Run frozen V5-3 Test suite (Test-93 A-E + Neg-Test-80 A/E) for one model")
    p_rts.add_argument("--suite-root", type=Path, required=True)
    p_rts.add_argument("--freeze-manifest", type=Path, required=True)
    p_rts.add_argument("--model-profile", required=True)
    p_rts.add_argument("--pos-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1"))
    p_rts.add_argument("--neg-data-root", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1"))
    p_rts.add_argument("--authorize-live-models", action="store_true")
    p_rts.add_argument("--max-parallel", type=int, default=5)
    p_rts.add_argument("--slot-base", type=int, default=20)
    p_rts.add_argument("--note", default="Explicitly authorized by user for Milestone V5-3 frozen Test-93 + Neg-Test-80 evaluation")

    args = parser.parse_args()
    if args.cmd == "triage-p0":
        res = freeze_p0_and_triage(stage1_dir=args.stage1_dir, data_root=args.data_root)
        print(json.dumps({k: v for k, v in res.items() if k != "tasks"}, indent=2))
        return 0
    if args.cmd == "prepare-arm":
        res = prepare_v5_arm_run(stage1_dir=args.stage1_dir, arm=args.arm, output_dir=args.output_dir)
        print(json.dumps({k: v for k, v in res.items() if k != "targets"}, indent=2))
        return 0
    if args.cmd == "authorize-arm":
        res = authorize_v5_arm(args.output_dir, note=args.note)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "run-arm":
        res = run_authorized_v5_arm(
            args.output_dir,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "evaluate":
        arm_map: dict[str, Path] = {}
        for pair in args.arm:
            k, v = pair.split("=", 1)
            arm_map[k.strip()] = Path(v.strip())
        res = evaluate_v5_suite(
            stage1_dir=args.stage1_dir,
            data_root=args.data_root,
            arm_dirs=arm_map,
            is_negative_set=args.negative,
        )
        write_json(args.out, res)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "prepare-dev-stage1":
        res = prepare_v5_dev_model_stage1(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            neg_data_root=args.neg_data_root,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "run-dev-model":
        res = execute_v5_dev_model_suite(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            neg_data_root=args.neg_data_root,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
            round_tag=args.round_tag,
            note=args.note,
        )
        print(json.dumps({
            "model_profile": res["model_profile"],
            "completed_at": res["completed_at"],
            "pos_A_macro_f1": res["positive_dev33"]["A"]["all"]["macro_f1"],
            "pos_B_macro_f1": res["positive_dev33"]["arms"]["B"]["all"]["macro_f1"],
            "pos_C_macro_f1": res["positive_dev33"]["arms"]["C"]["all"]["macro_f1"],
            "pos_D_macro_f1": res["positive_dev33"]["arms"]["D"]["all"]["macro_f1"],
            "pos_E_macro_f1": res["positive_dev33"]["arms"]["E"]["all"]["macro_f1"],
            "neg_A_specificity": res["negative_dev30"]["A"]["specificity_over_all"],
            "neg_E_specificity": res["negative_dev30"]["arms"]["E"]["specificity"]["specificity_over_all"],
        }, indent=2))
        return 0
    if args.cmd == "write-freeze":
        res = write_v5_final_freeze_manifest(args.out, note=args.note)
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "prepare-test-stage1":
        res = prepare_v5_test_model_stage1(
            suite_root=args.suite_root,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            neg_data_root=args.neg_data_root,
        )
        print(json.dumps(res, indent=2))
        return 0
    if args.cmd == "run-test-model":
        res = execute_v5_test_model_suite(
            suite_root=args.suite_root,
            freeze_manifest=args.freeze_manifest,
            model_profile=args.model_profile,
            pos_data_root=args.pos_data_root,
            neg_data_root=args.neg_data_root,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
            note=args.note,
        )
        print(json.dumps({
            "model_profile": res["model_profile"],
            "completed_at": res["completed_at"],
            "pos_A_macro_f1": res["positive_test93"]["A"]["all"]["macro_f1"],
            "pos_B_macro_f1": res["positive_test93"]["arms"]["B"]["all"]["macro_f1"],
            "pos_C_macro_f1": res["positive_test93"]["arms"]["C"]["all"]["macro_f1"],
            "pos_D_macro_f1": res["positive_test93"]["arms"]["D"]["all"]["macro_f1"],
            "pos_E_macro_f1": res["positive_test93"]["arms"]["E"]["all"]["macro_f1"],
            "neg_A_specificity": res["negative_test80"]["A"]["specificity_over_all"],
            "neg_E_specificity": res["negative_test80"]["arms"]["E"]["specificity"]["specificity_over_all"],
        }, indent=2))
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
