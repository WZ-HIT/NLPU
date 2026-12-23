"""v5.3 Physical-Capability-Gated 2x2 Factorial Runner, Telemetry Collector & Offline Isolation Probe.

Key Guarantees:
1. Physical Mount Capability Separation (`PORTABLE_V53_ENTRYPOINT`):
   - `spec_only` (`F0`, `F1`): mounts `/run/v53-spec:ro` ONLY; container entrypoint asserts
     `! -e /run/v53-verify` and `! -e /run/fv-runtime` (exits 68 on any capability leak).
   - `spec_and_verify` (`F0_plus`, `F1_plus`): mounts `/run/v53-spec:ro`, `/run/v53-verify:ro`,
     and optional `/run/fv-runtime:ro` (Z3).
   - `bare_free_review` (`Phase 4.5` `E`, `E_plus`): mounts NEITHER `/run/v53-spec` NOR `/run/v53-verify`.
2. Fail-Closed Preflight & Atomic Two-Phase Ledger (`DISPATCHED` -> `COMPLETED`):
   - Never makes live model API calls unless `--authorize-live-models` is explicitly passed.
   - Uses dedicated Docker IPAM subnets `10.248.<slot>.0/24` (private) and `10.249.<slot>.0/24` (uplink).
   - Content-addressed `physical_key` deduplication: `F1` and `F1_plus` share identical physical keys
     across `equal_370k` and `deployed_250k`, avoiding duplicate live API calls via `--shared-physical-ledger`.
   - Handles unsealed Stage-1 `P0` tasks cleanly: executes `F0 / F0_plus` normally on all 197 tasks,
     and records `MISSING_PREREQUISITE_P0` (`has_failure=True`, `0` API calls) on `F1 / F1_plus`.
3. Process Telemetry & Spec Quality Extraction (11 Metrics + Automatic Quality Rates):
   - Extracts all 11 process telemetry fields and automatic spec/modeling quality metrics from
     `/scratch` artifacts before container workspace teardown.
4. `--probe-isolation` Offline `--network none` Container Self-Test:
   - Boots real `--network none` Docker containers (zero secrets, zero network, zero model calls)
     across all mount modes to verify physical capability separation end-to-end.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable

import yaml

from .external_baselines import (
    NATIVE_TECH_DIRS,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
    parse_native_final_response,
    render_baseline_compose,
)
from .model_profiles import resolve_model_profile, resolve_secret_file, verify_profile_bundle
from .multirepo_runner import (
    AGENT_IMAGE,
    BENCH,
    FV_RUNTIME_DIR,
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
from .v51_pair_runner import (
    _atomic_write_json,
    _empty_usage,
    _is_strict_int,
    _normalize_usage,
    _read_usage_or_none,
    _validate_slot_range,
    assert_subnet_available,
    detect_active_docker_subnets,
)
from .v51_paired_stage2 import apply_stage2_delta, parse_stage2_delta
from .v53_factorial_prompts import (
    FACTORIAL_ARMS,
    TIMING_ABLATION_ARMS,
    V53_FACTORIAL_PLAN_SCHEMA,
    audit_four_arm_prompt_symmetry,
    prepare_v53_factorial_materials,
)

BATCH_DIR = BENCH / "batch"
PUBLIC_V5_SRC = BATCH_DIR / "public_v5"
PUBLIC_V53_SPEC_SRC = BATCH_DIR / "public_v53"
PUBLIC_V53_VERIFY_SRC = BATCH_DIR / "public_v53_verify"
for _p in (str(BATCH_DIR), str(BENCH), str(PUBLIC_V5_SRC)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_v53 import SPEC_ENGINE_VERSION  # type: ignore
from public_v53_verify import VERIFY_ENGINE_VERSION  # type: ignore

import identity_resolver as id_res  # type: ignore

V53_PRIVATE_SUBNET_OCTET = 248
V53_UPLINK_SUBNET_OCTET = 249

V53ArmExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]

PORTABLE_V53_ENTRYPOINT = """#!/bin/sh
set -eu

test "${HOME:-}" = /run/sdd-home || {
  echo "HOME must be a fresh /run/sdd-home tmpfs" >&2
  exit 65
}
test -d /workspace || {
  echo "/workspace mount missing" >&2
  exit 66
}
test ! -e /workspace/test-intentions || {
  echo "TI material must not be mounted in v5.3 factorial arms" >&2
  exit 66
}
test ! -e /run/sdd-public || {
  echo "/run/sdd-public must not be mounted in v5.3 factorial arms" >&2
  exit 66
}
test ! -e /run/fv-tools || {
  echo "Legacy /run/fv-tools must not be mounted in v5.3 factorial arms" >&2
  exit 66
}
test -d /scratch && test -w /scratch || {
  echo "/scratch must be writable" >&2
  exit 66
}
test -d /output && test -w /output || {
  echo "/output must be writable" >&2
  exit 66
}

expect_mode="${V53_EXPECT_MODE:-unset}"
case "$expect_mode" in
  spec_only)
    test -f /run/v53-spec/v53_tool.py || {
      echo "spec_only arm missing /run/v53-spec/v53_tool.py" >&2
      exit 68
    }
    test ! -e /run/v53-verify || {
      echo "CAPABILITY VIOLATION: /run/v53-verify mounted inside spec_only arm!" >&2
      exit 68
    }
    test ! -e /run/fv-runtime || {
      echo "CAPABILITY VIOLATION: /run/fv-runtime mounted inside spec_only arm!" >&2
      exit 68
    }
    ;;
  spec_and_verify)
    test -f /run/v53-spec/v53_tool.py || {
      echo "spec_and_verify arm missing /run/v53-spec/v53_tool.py" >&2
      exit 68
    }
    test -f /run/v53-verify/v53_verify.py || {
      echo "spec_and_verify arm missing /run/v53-verify/v53_verify.py" >&2
      exit 68
    }
    ;;
  bare_free_review)
    test ! -e /run/v53-spec && test ! -e /run/v53-verify && test ! -e /run/fv-runtime || {
      echo "CAPABILITY VIOLATION: formal tools mounted inside bare_free_review arm!" >&2
      exit 68
    }
    ;;
  *)
    echo "Unknown V53_EXPECT_MODE: $expect_mode" >&2
    exit 68
    ;;
esac

python3 - <<'PY'
import glob
import os
from pathlib import Path

assert os.statvfs("/workspace").f_flag & os.ST_RDONLY, "/workspace must be read-only"
assert not (os.statvfs("/scratch").f_flag & os.ST_RDONLY), "/scratch must be writable"
assert not (os.statvfs("/run/sdd-home").f_flag & os.ST_RDONLY), "HOME must be writable tmpfs"
ws = Path("/workspace")
assert any(ws.iterdir()), "/workspace is empty"
for d in (".git", ".agents"):
    p = ws / d
    assert p.is_dir() and not any(p.iterdir()), f"/workspace/{d} must be an empty directory"
sdd_bin = Path("/opt/sdd-tools")
assert not sdd_bin.exists() or not any(sdd_bin.iterdir()), "/opt/sdd-tools must be masked"
opt_scrapy = Path("/opt/scrapy-source")
assert not opt_scrapy.exists() or not any(opt_scrapy.iterdir()), "/opt/scrapy-source must be masked"

bench_prefixes = (
    "scrapy", "requests", "requests_file", "pandas", "matplotlib",
    "mpl_toolkits", "pylab", "ansible", "ansible_test", "django",
    "sklearn", "scikit_learn", "click", "fastapi", "networkx",
)
scan_roots = ["/opt", "/tmp"] + sorted(glob.glob("/usr/local/lib/python*")) + sorted(glob.glob("/usr/lib/python*"))
for scan_root in scan_roots:
    if not os.path.isdir(scan_root):
        continue
    for r, dirs, files in os.walk(scan_root):
        if r == "/opt/agent" or r.startswith("/opt/agent/"):
            dirs[:] = []
            continue
        base = os.path.basename(r).lower()
        if base == "scrapy-source" or any(
            base == p or base.startswith(p + "-") or base.startswith(p + ".")
            for p in bench_prefixes
        ):
            leaked = [fn for fn in files if fn.endswith((".py", ".pyc", ".pyo", ".so"))]
            if leaked:
                raise SystemExit(f"Container isolation violation at {r}: {leaked[:5]}")
PY

mkdir -p "$HOME" "$XDG_CACHE_HOME" "$CODEX_HOME"
marker="$HOME/.v53-stage-started"
( set -C; printf '%s\\n' "v53:${expect_mode}" > "$marker" ) 2>/dev/null || {
  echo "HOME is not fresh; refusing session reuse" >&2
  exit 67
}

umask 077
exec "$@"
"""


@contextlib.contextmanager
def _acquire_v53_lock(output_dir: Path):
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".v53-factorial-runner.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another v53_factorial_runner instance holds lock {lock_path}") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "locked_at": now_utc()}) + "\n")
        fh.flush()
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def prepare_v53_runtime_bundle(
    *,
    runtime_root: Path,
    model_profile: str,
    rollout_limit_tokens: int,
    reminder_tokens: list[int],
) -> dict[str, Path]:
    """Prepare isolated read-only Codex runtime config for a specific `(model_profile, rollout_limit_tokens)`."""
    spec = resolve_model_profile(model_profile)
    tag = f"{spec.profile_name}_{rollout_limit_tokens}"
    runtime_dst = runtime_root / f"runtime_{tag}"
    sec_dir = runtime_root / f"security_{spec.profile_name}"
    tools_dir = runtime_root / "v53_tools"
    spec_tool_dst = tools_dir / "v53_spec"
    verify_tool_dst = tools_dir / "v53_verify"

    if not runtime_dst.exists():
        src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
        shutil.copytree(src_runtime, runtime_dst)
        cfg_toml = runtime_dst / "config.toml"
        txt = cfg_toml.read_text(encoding="utf-8")
        assert "limit_tokens = 100000" in txt
        txt = txt.replace("limit_tokens = 100000", f"limit_tokens = {rollout_limit_tokens}")
        txt = txt.replace("[25000, 10000]", str(reminder_tokens))
        cfg_toml.write_text(txt, encoding="utf-8")
        parsed = tomllib.loads(cfg_toml.read_text(encoding="utf-8"))
        assert parsed["features"]["rollout_budget"]["limit_tokens"] == rollout_limit_tokens
        assert parsed["features"]["rollout_budget"]["reminder_at_remaining_tokens"] == reminder_tokens
        verify_profile_bundle(spec, runtime_dst, BENCH)
        _make_read_only_files(runtime_dst)

    if not sec_dir.exists():
        sec_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
        shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
        ep_f = sec_dir / "v53-entrypoint.sh"
        ep_f.write_text(PORTABLE_V53_ENTRYPOINT, encoding="utf-8")
        ep_f.chmod(0o555)
        nse_f = sec_dir / "native-shell-env.sh"
        nse_f.write_text(PORTABLE_NATIVE_SHELL_ENV, encoding="utf-8")
        nse_f.chmod(0o444)
        sc_f = sec_dir / "sitecustomize.py"
        sc_f.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
        sc_f.chmod(0o444)
        _make_read_only_files(sec_dir)

    if not spec_tool_dst.exists():
        shutil.copytree(PUBLIC_V53_SPEC_SRC, spec_tool_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(spec_tool_dst)

    if not verify_tool_dst.exists():
        shutil.copytree(PUBLIC_V53_VERIFY_SRC, verify_tool_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(verify_tool_dst)

    return {
        "runtime_dir": runtime_dst,
        "seccomp_path": sec_dir / "seccomp.json",
        "haproxy_cfg_path": sec_dir / "haproxy.cfg",
        "entrypoint_path": sec_dir / "v53-entrypoint.sh",
        "sitecustomize_path": sec_dir / "sitecustomize.py",
        "v53_spec_dir": spec_tool_dst,
        "v53_verify_dir": verify_tool_dst,
    }


def build_v53_compose_doc(
    *,
    project_name: str,
    task_id: str,
    model_profile: str,
    mount_mode: str,
    workspace_dir: Path,
    task_input_dir: Path,
    output_dir: Path,
    scratch_dir: Path,
    runtime_bundle: dict[str, Path],
    slot: int,
    include_secret: bool = True,
) -> dict[str, Any]:
    """Build Compose configuration enforcing physical capability mounts (`/run/v53-spec` vs `/run/v53-verify`)."""
    if mount_mode not in {"spec_only", "spec_and_verify", "bare_free_review"}:
        raise ValueError(f"Invalid mount_mode: {mount_mode!r}")

    spec = resolve_model_profile(model_profile)
    masked = detect_masked_benchmark_paths()
    doc = render_baseline_compose(
        baseline_method="native",
        project_name=project_name,
        task_id=task_id,
        workspace_dir=workspace_dir,
        planning_dir=None,
        scratch_dir=scratch_dir,
        task_input_dir=task_input_dir,
        output_dir=output_dir,
        runtime_dir=runtime_bundle["runtime_dir"],
        public_detect_dir=None,
        seccomp_path=runtime_bundle["seccomp_path"],
        haproxy_cfg_path=runtime_bundle["haproxy_cfg_path"],
        entrypoint_path=runtime_bundle["entrypoint_path"],
        sitecustomize_path=runtime_bundle["sitecustomize_path"],
        subnet_octet=slot,
        masked_site_packages=masked,
        include_secret=include_secret,
        model_profile=spec.profile_name,
    )

    # Rewrite IPAM subnets to `10.248.<slot>.0/24` (private) and `10.249.<slot>.0/24` (uplink)
    priv_prefix = f"10.{V53_PRIVATE_SUBNET_OCTET}.{slot}."
    doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"] = f"{priv_prefix}0/24"
    doc["networks"]["baseline-detect-uplink"]["ipam"] = {
        "config": [{"subnet": f"10.{V53_UPLINK_SUBNET_OCTET}.{slot}.0/24"}]
    }
    doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]["ipv4_address"] = f"{priv_prefix}2"
    agent_svc = doc["services"]["baseline-detect-agent"]
    agent_svc["networks"]["baseline-detect-private"]["ipv4_address"] = f"{priv_prefix}3"
    agent_svc["extra_hosts"] = [f"{spec.provider_host}={priv_prefix}2"]

    # Inject `V53_EXPECT_MODE` and exact physical tool mounts
    env = agent_svc.setdefault("environment", {})
    if isinstance(env, dict):
        env["V53_EXPECT_MODE"] = mount_mode
        if mount_mode == "spec_and_verify" and FV_RUNTIME_DIR.is_dir():
            env["FV_RUNTIME_DIR"] = "/run/fv-runtime"
    elif isinstance(env, list):
        env.append(f"V53_EXPECT_MODE={mount_mode}")
        if mount_mode == "spec_and_verify" and FV_RUNTIME_DIR.is_dir():
            env.append("FV_RUNTIME_DIR=/run/fv-runtime")

    vols: list[Any] = agent_svc.setdefault("volumes", [])
    if mount_mode in {"spec_only", "spec_and_verify"}:
        vols.append({
            "type": "bind",
            "source": str(runtime_bundle["v53_spec_dir"]),
            "target": "/run/v53-spec",
            "read_only": True,
            "bind": {"create_host_path": False},
        })
    if mount_mode == "spec_and_verify":
        vols.append({
            "type": "bind",
            "source": str(runtime_bundle["v53_verify_dir"]),
            "target": "/run/v53-verify",
            "read_only": True,
            "bind": {"create_host_path": False},
        })
        if FV_RUNTIME_DIR.is_dir():
            vols.append({
                "type": "bind",
                "source": str(FV_RUNTIME_DIR),
                "target": "/run/fv-runtime",
                "read_only": True,
                "bind": {"create_host_path": False},
            })

    return doc


def _compact_pair_record(p: dict[str, Any]) -> dict[str, Any]:
    return {
        "clause_id": p.get("clause_id"),
        "test_id": p.get("test_id"),
        "scope_status": p.get("scope_status"),
        "conflict_status": p.get("conflict_status"),
        "weak_assertion_status": p.get("weak_assertion_status"),
        "caller_preserved_status": p.get("caller_preserved_status"),
        "impact_state": p.get("impact_state"),
        "extension_state": p.get("extension_state"),
        "joint_decision": p.get("joint_decision"),
        "funnel_stage": p.get("funnel_stage"),
    }


def _hash_compact_pairs(pairs: list[dict[str, Any]]) -> str:
    norm = [_compact_pair_record(p) for p in pairs]
    raw = json.dumps(norm, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _summarize_compact_pairs(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    by_stage: Counter[str] = Counter()
    proven_formal = 0
    finite_conflict = 0
    hyp_no_old = 0
    weak_cnt = 0
    preserved_cnt = 0
    unknown_cnt = 0
    disjoint_cnt = 0
    in_scope_cnt = 0

    for p in pairs:
        fs = str(p.get("funnel_stage") or "unknown")
        by_stage[fs] += 1
        sc = str(p.get("scope_status") or "")
        if sc == "IN_SCOPE":
            in_scope_cnt += 1
        elif sc == "DISJOINT_SCOPE":
            disjoint_cnt += 1
        cs = str(p.get("conflict_status") or "")
        if cs == "PROVEN_CONFLICT":
            proven_formal += 1
        elif cs == "FINITE_SAMPLE_CONFLICT_WITNESS":
            finite_conflict += 1
        elif cs == "HYPOTHETICAL_CONFLICT_NO_OLD_MODEL":
            hyp_no_old += 1
        if p.get("weak_assertion_status") == "WEAK_ASSERTION":
            weak_cnt += 1
        if p.get("caller_preserved_status") == "PRESERVED_COUNTEREVIDENCE":
            preserved_cnt += 1
        if p.get("impact_state") == "UNKNOWN":
            unknown_cnt += 1

    total = len(pairs)
    s2 = total - by_stage["1_drop_unformalizable_clause"] - by_stage["2_drop_p2_test_uncertainty"]
    s3 = s2 - by_stage["2_drop_no_target_callsite"] - by_stage["2_drop_ambiguous_target_binding"]
    s4 = s3 - by_stage["3_branch_disjoint_scope"] - by_stage["3_drop_dynamic_or_unknown_scope"]
    s5 = s4 - by_stage["4_drop_no_origin_bound_assertion"]
    s5b = s5 - by_stage["5_drop_assertion_semantics_unmodeled"]
    s6 = s5b - by_stage["5b_drop_old_baseline_inconsistent"]
    s7 = s6 - by_stage["6_drop_unmodeled_new_behavior"] - by_stage["6_drop_unsatisfiable_new_spec"]
    s8 = s7 - (
        by_stage["7_branch_proven_conflict"]
        + by_stage["7_branch_finite_sample_conflict_witness"]
        + by_stage["7_branch_hypothetical_conflict_no_old_model"]
    )
    return {
        "pair_count": total,
        "in_scope_pair_count": in_scope_cnt,
        "disjoint_scope_pair_count": disjoint_cnt,
        "proven_conflict_formal_count": proven_formal,
        "finite_sample_conflict_witness_count": finite_conflict,
        "hypothetical_conflict_no_old_model_count": hyp_no_old,
        "valid_weak_witness_count": weak_cnt,
        "preserved_counterevidence_count": preserved_cnt,
        "unknown_verdict_count": unknown_cnt,
        "funnel": {
            "stage1_atomic_pairs": total,
            "stage2_formalizable_pairs": s2,
            "stage3_target_callsite_found_pairs": s3,
            "stage4_in_change_scope_pairs": s4,
            "stage5_assertion_origin_bound_pairs": s5,
            "stage5b_assertion_semantics_modeled_pairs": s5b,
            "stage6_old_behavior_consistent_pairs": s6,
            "stage7_new_spec_satisfiable_pairs": s7,
            "stage8_compatible_new_behavior_pairs": s8,
            "stage9_valid_weak_assertion_witness_pairs": by_stage["9_valid_weak_assertion_witness"],
            "stage_buckets": dict(sorted(by_stage.items())),
        },
    }


def extract_v53_scratch_telemetry(scratch_dir: Path, final_pred: list[str]) -> dict[str, Any]:
    """Extract multi-round, content-hash deduplicated process telemetry & 9-stage funnel from `/scratch` (Phase 2.1 Fix C)."""
    telemetry: dict[str, Any] = {
        "modeler_version": None,
        "modeler_versions_seen": [],
        "clause_total_count": 0,
        "clause_formalized_count": 0,
        "formalizability_rate": 0.0,
        "unsupported_assumption_count": 0,
        "unsupported_assumption_rate": 0.0,
        "searched_candidate_method_count": 0,
        "origin_bound_method_count": 0,
        "origin_semantics_modeled_method_count": 0,
        "origin_resolution_rate": 0.0,
        "origin_semantics_modeled_rate": 0.0,
        "verifier_invocation_count": 0,
        "saved_verification_report_file_count": 0,
        "unique_verification_report_hash_count": 0,
        "duplicate_saved_report_files_deduplicated": 0,
        "truncated_stdout_summary_files_ignored": 0,
        "satisfiability_rate": None,
        "proven_conflict_count": 0,
        "proven_conflict_formal_count": 0,
        "finite_sample_conflict_witness_count": 0,
        "hypothetical_conflict_no_old_model_count": 0,
        "valid_weak_witness_count": 0,
        "preserved_counterevidence_count": 0,
        "zero_callsite_disjoint_violation_count": 0,
        "zero_callsite_support_exclusion_count": 0,
        "unknown_verdict_count": 0,
        "post_verify_research_rounds": 0,
        "post_verify_new_candidate_count": 0,
        "final_evidence_backed_method_count": 0,
        "valid_contract_produced": False,
        "per_round_verification_results": [],
        "deduplicated_pair_summary": {},
        "final_effective_verification_summary": {},
        "ledger_reconciliation": {
            "telemetry_verify_events": 0,
            "saved_report_files": 0,
            "unique_report_hashes": 0,
            "duplicate_saved_files_ignored": 0,
            "truncated_stdout_summaries_ignored": 0,
            "unlogged_unique_saved_files": 0,
            "reconciled": True,
        },
    }
    if not scratch_dir.is_dir():
        return telemetry

    # 1. Discover all JSON artifacts in `/scratch` by schema (sorted chronologically by mtime)
    json_files = sorted(
        (p for p in scratch_dir.glob("*.json") if p.is_file()),
        key=lambda p: (p.stat().st_mtime, p.name),
    )
    validated_contracts: list[tuple[Path, dict[str, Any]]] = []
    raw_contracts: list[tuple[Path, dict[str, Any]]] = []
    test_model_docs: list[tuple[Path, dict[str, Any]]] = []
    saved_vr_docs: list[tuple[Path, dict[str, Any], str]] = []
    matrix_docs: list[tuple[Path, dict[str, Any]]] = []
    truncated_stdout_ignored = 0

    for jf in json_files:
        try:
            doc = read_json(jf)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        sch = str(doc.get("schema") or "")
        if doc.get("truncated_stdout") is True and (
            sch.startswith("v53-machine-verification-report-")
            or sch.startswith("v532-machine-verification-report-")
            or ("verification_metrics" in doc and "per_test_summary" in doc)
        ):
            truncated_stdout_ignored += 1
            continue
        if sch.startswith("v53-local-contract-") or ("quality_metrics" in doc and "ok" in doc):
            validated_contracts.append((jf, doc))
        elif (
            sch.startswith("v53-test-semantic-model-")
            or sch.startswith("v532-test-semantic-model-")
            or ("test_models" in doc and isinstance(doc.get("test_models"), list))
        ):
            test_model_docs.append((jf, doc))
        elif (
            sch.startswith("v53-machine-verification-report-")
            or sch.startswith("v532-machine-verification-report-")
            or ("pair_results" in doc and isinstance(doc.get("pair_results"), list))
        ):
            prs = doc.get("pair_results") or []
            if isinstance(prs, list):
                saved_vr_docs.append((jf, doc, _hash_compact_pairs(prs)))
        elif sch.startswith("v53-obligation-matrix-") or ("discovered_candidates" in doc and "cells" in doc):
            matrix_docs.append((jf, doc))
        elif "clauses" in doc and isinstance(doc.get("clauses"), list):
            raw_contracts.append((jf, doc))

    # Contract telemetry (latest validated contract wins)
    if validated_contracts:
        _, vc = validated_contracts[-1]
        telemetry["valid_contract_produced"] = bool(vc.get("ok"))
        qm = vc.get("quality_metrics") or {}
        telemetry["clause_total_count"] = int(qm.get("clause_total_count") or 0)
        telemetry["clause_formalized_count"] = int(qm.get("clause_formalized_p0_p1_count") or 0)
        telemetry["formalizability_rate"] = float(qm.get("formalizability_rate") or 0.0)
        telemetry["unsupported_assumption_count"] = int(qm.get("unsupported_assumption_count") or 0)
        telemetry["unsupported_assumption_rate"] = float(qm.get("unsupported_assumption_rate") or 0.0)
    elif raw_contracts:
        _, rc = raw_contracts[-1]
        telemetry["clause_total_count"] = len(rc.get("clauses") or [])

    # Test model telemetry across ALL saved test_models*.json files + telemetry events
    seen_modeled_ids: set[str] = set()
    seen_origin_ids: set[str] = set()
    seen_origin_sem_ids: set[str] = set()
    modeler_versions: set[str] = set()
    zero_callsite_test_ids: set[str] = set()
    nonzero_callsite_test_ids: set[str] = set()

    for _, tmd in test_model_docs:
        mv = tmd.get("modeler_version")
        if isinstance(mv, str) and mv:
            modeler_versions.add(mv)
        for m in tmd.get("test_models") or []:
            if not isinstance(m, dict) or not m.get("test_id"):
                continue
            tid_m = str(m["test_id"])
            seen_modeled_ids.add(tid_m)
            if m.get("has_verified_call_origin"):
                seen_origin_ids.add(tid_m)
            if m.get("has_modeled_origin_semantics"):
                seen_origin_sem_ids.add(tid_m)
            cs_all = [
                cs for inst in (m.get("execution_instances") or [])
                for cs in (inst.get("target_callsites") or [])
                if cs.get("binding_status", "RESOLVED") == "RESOLVED"
            ]
            if cs_all:
                nonzero_callsite_test_ids.add(tid_m)
                zero_callsite_test_ids.discard(tid_m)
            elif tid_m not in nonzero_callsite_test_ids:
                zero_callsite_test_ids.add(tid_m)

    # 2. Parse `.v53_telemetry.jsonl` for exact CLI invocation ledger & post-verify search tracking
    tlog_p = scratch_dir / ".v53_telemetry.jsonl"
    seen_verify_yet = False
    pre_verify_cands: set[str] = set()
    post_verify_cands: set[str] = set()
    post_verify_rounds = 0
    verify_events: list[dict[str, Any]] = []

    if tlog_p.is_file():
        try:
            for ln in tlog_p.read_text(encoding="utf-8", errors="replace").splitlines():
                if not ln.strip():
                    continue
                ev = json.loads(ln)
                ename = str(ev.get("event") or "")
                if ename == "model_tests":
                    mv = ev.get("modeler_version")
                    if isinstance(mv, str) and mv:
                        modeler_versions.add(mv)
                    ids = {str(x) for x in (ev.get("modeled_test_ids") or [])}
                    seen_modeled_ids.update(ids)
                    seen_origin_ids.update(str(x) for x in (ev.get("origin_bound_test_ids") or []))
                    seen_origin_sem_ids.update(str(x) for x in (ev.get("origin_semantics_modeled_test_ids") or []))
                    if seen_verify_yet:
                        new_after = ids - pre_verify_cands - post_verify_cands
                        if new_after:
                            post_verify_rounds += 1
                            post_verify_cands.update(new_after)
                    else:
                        pre_verify_cands.update(ids)
                elif ename == "machine_verify_check":
                    verify_events.append(ev)
                    seen_verify_yet = True
                elif ename == "update_obligations" and not seen_verify_yet:
                    it_num = int(ev.get("iteration") or 0)
                    if it_num >= 2:
                        post_verify_rounds = max(post_verify_rounds, it_num - 1)
        except Exception:
            pass

    # 3. Reconcile `verify_events` with `saved_vr_docs` using content SHA-256 deduplication
    saved_by_sha: dict[str, tuple[Path, dict[str, Any]]] = {}
    duplicate_saved_files = 0
    for jf, doc, r_sha in saved_vr_docs:
        if r_sha in saved_by_sha:
            duplicate_saved_files += 1
        else:
            saved_by_sha[r_sha] = (jf, doc)

    rounds_out: list[dict[str, Any]] = []
    logged_shas: set[str] = set()
    dedup_pairs_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    zero_cs_disjoint_violations = 0
    zero_cs_support_exclusions = 0

    # Match telemetry events first (authoritative invocation order)
    legacy_unhashed_idx = 0
    for r_idx, ev in enumerate(verify_events, start=1):
        r_sha = ev.get("report_sha256")
        cpairs = ev.get("compact_pairs")
        matched_doc: dict[str, Any] | None = None
        matched_file: str | None = None
        if isinstance(r_sha, str) and r_sha in saved_by_sha:
            fp_m, matched_doc = saved_by_sha[r_sha]
            matched_file = fp_m.name
        elif not isinstance(r_sha, str) and legacy_unhashed_idx < len(saved_vr_docs):
            fp_m, matched_doc, r_sha = saved_vr_docs[legacy_unhashed_idx]
            legacy_unhashed_idx += 1
            matched_file = fp_m.name

        if matched_doc is not None and not isinstance(cpairs, list):
            cpairs = [_compact_pair_record(p) for p in (matched_doc.get("pair_results") or [])]

        if isinstance(r_sha, str):
            logged_shas.add(r_sha)

        if isinstance(cpairs, list):
            for cp in cpairs:
                ck = (str(cp.get("clause_id") or ""), str(cp.get("test_id") or ""))
                dedup_pairs_by_key[ck] = cp
            r_sum = _summarize_compact_pairs(cpairs)
        else:
            r_sum = {
                "pair_count": int(ev.get("total_pairs") or 0),
                "proven_conflict_formal_count": int(ev.get("proven_conflict_count") or 0),
                "finite_sample_conflict_witness_count": int(ev.get("finite_sample_conflict_witness_count") or 0),
                "hypothetical_conflict_no_old_model_count": int(ev.get("hypothetical_conflict_no_old_model_count") or 0),
                "valid_weak_witness_count": int(ev.get("valid_weak_witness_count") or 0),
                "preserved_counterevidence_count": int(ev.get("preserved_counterevidence_count") or 0),
                "unknown_verdict_count": int(ev.get("unknown_count") or 0),
            }

        if matched_doc is not None:
            zero_cs_disjoint_violations += int(
                (matched_doc.get("verification_metrics") or {}).get("zero_callsite_disjoint_violation_count") or 0
            )
            for p_raw in matched_doc.get("pair_results") or []:
                if (
                    p_raw.get("scope_status") == "DISJOINT_SCOPE"
                    and (p_raw.get("four_step_trace") or {}).get("disjoint_reason") == "no_target_callsite_in_test"
                ):
                    zero_cs_disjoint_violations += 1
            for tid_s, pts in (matched_doc.get("per_test_summary") or {}).items():
                if pts.get("overall_recommendation") == "SUPPORT_EXCLUSION" and tid_s in zero_callsite_test_ids:
                    zero_cs_support_exclusions += 1

        rounds_out.append({
            "round_index": r_idx,
            "source": "cli_invocation",
            "report_sha256": r_sha,
            "saved_file": matched_file,
            "satisfiability_rate": ev.get("satisfiability_rate"),
            "summary": r_sum,
        })

    # Include any unique saved verification report file whose hash was not in telemetry events
    unlogged_unique_files = 0
    for r_sha, (jf, doc) in saved_by_sha.items():
        if r_sha in logged_shas:
            continue
        unlogged_unique_files += 1
        cpairs = [_compact_pair_record(p) for p in (doc.get("pair_results") or [])]
        for cp in cpairs:
            ck = (str(cp.get("clause_id") or ""), str(cp.get("test_id") or ""))
            dedup_pairs_by_key[ck] = cp
        zero_cs_disjoint_violations += int(
            (doc.get("verification_metrics") or {}).get("zero_callsite_disjoint_violation_count") or 0
        )
        for p_raw in doc.get("pair_results") or []:
            if (
                p_raw.get("scope_status") == "DISJOINT_SCOPE"
                and (p_raw.get("four_step_trace") or {}).get("disjoint_reason") == "no_target_callsite_in_test"
            ):
                zero_cs_disjoint_violations += 1
        for tid_s, pts in (doc.get("per_test_summary") or {}).items():
            if pts.get("overall_recommendation") == "SUPPORT_EXCLUSION" and tid_s in zero_callsite_test_ids:
                zero_cs_support_exclusions += 1
        rounds_out.append({
            "round_index": len(rounds_out) + 1,
            "source": "unlogged_saved_file",
            "report_sha256": r_sha,
            "saved_file": jf.name,
            "satisfiability_rate": (doc.get("verification_metrics") or {}).get("satisfiability_rate"),
            "summary": _summarize_compact_pairs(cpairs),
        })

    dedup_summary = _summarize_compact_pairs(list(dedup_pairs_by_key.values())) if dedup_pairs_by_key else {}

    # 4. Final effective verification summary (from the latest verification round / latest saved report)
    evidence_backed_ids: set[str] = set()
    final_eff: dict[str, Any] = {}
    latest_vr_doc: dict[str, Any] | None = saved_vr_docs[-1][1] if saved_vr_docs else None
    if rounds_out:
        last_r = rounds_out[-1]
        telemetry["satisfiability_rate"] = last_r.get("satisfiability_rate")
        final_eff = {
            "active_round_index": last_r["round_index"],
            "active_report_sha256": last_r["report_sha256"],
            "active_saved_file": last_r["saved_file"],
            "round_summary": last_r["summary"],
        }
    if latest_vr_doc is not None:
        pts_map = latest_vr_doc.get("per_test_summary") or {}
        rec_counts_all: Counter[str] = Counter()
        rec_counts_selected: Counter[str] = Counter()
        final_set = set(final_pred)
        for tid_s, tsum in pts_map.items():
            rec_name = str(tsum.get("overall_recommendation") or "UNKNOWN")
            rec_counts_all[rec_name] += 1
            if tid_s in final_set:
                rec_counts_selected[rec_name] += 1
            if tsum.get("has_conflict") or tsum.get("has_weak_assertion_witness") or tsum.get("is_extension_owner"):
                evidence_backed_ids.add(str(tid_s))
        final_eff["per_test_recommendations_all"] = dict(sorted(rec_counts_all.items()))
        final_eff["per_test_recommendations_in_final_pred"] = dict(sorted(rec_counts_selected.items()))

    if matrix_docs:
        _, matd = matrix_docs[-1]
        seen_modeled_ids.update(str(x) for x in (matd.get("discovered_candidates") or []))
        for tid_s, csum in (matd.get("candidate_joint_summary") or {}).items():
            if csum.get("overall_recommendation") in {
                "HIGH_PRIORITY_LOCALIZE_AND_PROTECT",
                "RETAIN_AND_VERIFY_WEAK_ASSERTION_UPDATE",
                "RETAIN_AND_CHECK_IN_PLACE_EXTENSION",
            }:
                evidence_backed_ids.add(str(tid_s))
        hist = matd.get("history") or []
        if not seen_verify_yet and len(hist) >= 2:
            post_verify_cands.update(
                cid for h in hist[1:] for cid in (h.get("newly_discovered_ids") or [])
            )

    n_searched = len(seen_modeled_ids)
    n_orig = len(seen_origin_ids)
    n_orig_sem = len(seen_origin_sem_ids)
    mv_sorted = sorted(modeler_versions)
    telemetry["modeler_versions_seen"] = mv_sorted
    telemetry["modeler_version"] = mv_sorted[-1] if len(mv_sorted) == 1 else (",".join(mv_sorted) if mv_sorted else None)
    telemetry["searched_candidate_method_count"] = n_searched
    telemetry["origin_bound_method_count"] = n_orig
    telemetry["origin_semantics_modeled_method_count"] = n_orig_sem
    telemetry["origin_resolution_rate"] = round(n_orig / n_searched, 4) if n_searched else 0.0
    telemetry["origin_semantics_modeled_rate"] = round(n_orig_sem / n_searched, 4) if n_searched else 0.0

    telemetry["verifier_invocation_count"] = len(verify_events)
    telemetry["saved_verification_report_file_count"] = len(saved_vr_docs)
    telemetry["unique_verification_report_hash_count"] = len(saved_by_sha)
    telemetry["duplicate_saved_report_files_deduplicated"] = duplicate_saved_files
    telemetry["truncated_stdout_summary_files_ignored"] = truncated_stdout_ignored

    if dedup_summary:
        telemetry["proven_conflict_formal_count"] = dedup_summary["proven_conflict_formal_count"]
        telemetry["proven_conflict_count"] = dedup_summary["proven_conflict_formal_count"]
        telemetry["finite_sample_conflict_witness_count"] = dedup_summary["finite_sample_conflict_witness_count"]
        telemetry["hypothetical_conflict_no_old_model_count"] = dedup_summary["hypothetical_conflict_no_old_model_count"]
        telemetry["valid_weak_witness_count"] = dedup_summary["valid_weak_witness_count"]
        telemetry["preserved_counterevidence_count"] = dedup_summary["preserved_counterevidence_count"]
        telemetry["unknown_verdict_count"] = dedup_summary["unknown_verdict_count"]

    telemetry["zero_callsite_disjoint_violation_count"] = zero_cs_disjoint_violations
    telemetry["zero_callsite_support_exclusion_count"] = zero_cs_support_exclusions
    telemetry["post_verify_research_rounds"] = post_verify_rounds
    telemetry["post_verify_new_candidate_count"] = len(post_verify_cands)
    telemetry["final_evidence_backed_method_count"] = len(set(final_pred) & evidence_backed_ids)
    telemetry["per_round_verification_results"] = rounds_out
    telemetry["deduplicated_pair_summary"] = dedup_summary
    telemetry["final_effective_verification_summary"] = final_eff
    telemetry["ledger_reconciliation"] = {
        "telemetry_verify_events": len(verify_events),
        "saved_report_files": len(saved_vr_docs),
        "unique_report_hashes": len(saved_by_sha),
        "duplicate_saved_files_ignored": duplicate_saved_files,
        "truncated_stdout_summaries_ignored": truncated_stdout_ignored,
        "unlogged_unique_saved_files": unlogged_unique_files,
        "reconciled": (unlogged_unique_files == 0),
    }
    return telemetry


def parse_and_canonicalize_v53_output(
    *,
    stage: str,
    repo_root: Path,
    raw_text: str,
    canonical_p0: list[str],
    container_error: str | None,
) -> dict[str, Any]:
    """Canonicalize Stage-1 (`{"testcases": [...]}`) or Stage-2 (`{"add": [...], "remove": [...]}`) outputs."""
    # Sanitize raw unescaped backslashes inside JSON notes/paths before parsing
    cleaned = re.sub(r'\\(?!(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))', r"\\\\", raw_text or "")

    if stage == "stage1":
        if container_error and not cleaned.strip():
            return {
                "sealed": False,
                "has_failure": True,
                "failure_reason": container_error,
                "final_pred": [],
                "raw_candidates": [],
                "valid_add": [],
                "valid_remove": [],
                "fallback_to_p0": False,
            }
        try:
            raw_tc = parse_native_final_response(cleaned)
        except ValueError as exc:
            return {
                "sealed": False,
                "has_failure": True,
                "failure_reason": container_error or f"stage1_parse_error:{exc}",
                "final_pred": [],
                "raw_candidates": [],
                "valid_add": [],
                "valid_remove": [],
                "fallback_to_p0": False,
            }
        resolved = id_res.resolve_test_identity_list(repo_root, raw_tc) if raw_tc else {"canonical_p0": []}
        canon = sorted(set(resolved["canonical_p0"]))
        return {
            "sealed": True,
            "has_failure": False,
            "failure_reason": None,
            "final_pred": canon,
            "raw_candidates": raw_tc,
            "valid_add": [],
            "valid_remove": [],
            "fallback_to_p0": False,
        }

    # Stage 2 delta merge (`F1`, `F1_plus`, `E`, `E_plus`)
    delta, parse_err = parse_stage2_delta(cleaned)
    if delta is None:
        return {
            "sealed": True,
            "has_failure": True,
            "failure_reason": container_error or f"stage2_parse_error:{parse_err}",
            "final_pred": list(canonical_p0),
            "raw_candidates": [],
            "valid_add": [],
            "valid_remove": [],
            "fallback_to_p0": True,
        }
    merged = apply_stage2_delta(repo_root=repo_root, canonical_p0=canonical_p0, delta=delta)
    return {
        "sealed": True,
        "has_failure": False,
        "failure_reason": None,
        "final_pred": list(merged["p1"]),
        "raw_candidates": list(delta.get("add") or []),
        "valid_add": list(merged["valid_add"]),
        "valid_remove": list(merged["valid_remove"]),
        "fallback_to_p0": False,
    }


def _validate_reusable_physical_record(
    doc: dict[str, Any],
    *,
    source_path: Path,
    expected_stage: str,
    expected_mount_mode: str,
    expected_prompt_sha256: str,
    require_engine_version: bool = True,
) -> None:
    """Fail-closed validation preventing stale/cross-version physical ledger reuse (e.g. Phase 2 v1 into v2.1)."""
    if doc.get("state") != "COMPLETED":
        raise RuntimeError(f"Physical ledger record {source_path} is not COMPLETED (state={doc.get('state')!r})")
    res = doc.get("result")
    if not isinstance(res, dict):
        raise RuntimeError(f"Physical ledger record {source_path} missing 'result' object")

    if res.get("stage") != expected_stage or res.get("mount_mode") != expected_mount_mode:
        raise RuntimeError(
            f"Physical ledger stage/mount mismatch in {source_path}: "
            f"got ({res.get('stage')!r}, {res.get('mount_mode')!r}), expected ({expected_stage!r}, {expected_mount_mode!r})"
        )
    if res.get("prompt_sha256") != expected_prompt_sha256:
        raise RuntimeError(
            f"Physical ledger prompt_sha256 mismatch in {source_path}: "
            f"got {res.get('prompt_sha256')!r}, expected {expected_prompt_sha256!r}"
        )

    if not require_engine_version or expected_mount_mode == "bare_free_review":
        return

    telem = res.get("telemetry")
    if not isinstance(telem, dict):
        raise RuntimeError(f"Physical ledger record {source_path} missing telemetry dict; refusing unsafe reuse")
    if not isinstance(telem.get("ledger_reconciliation"), dict):
        raise RuntimeError(
            f"Refusing to reuse pre-v2.1 physical ledger record {source_path} (missing v2.1 ledger_reconciliation)"
        )
    if int(telem.get("zero_callsite_disjoint_violation_count") or 0) != 0:
        raise RuntimeError(
            f"Refusing to reuse unsound physical ledger record {source_path} (zero_callsite_disjoint_violation_count > 0)"
        )
    if int(telem.get("zero_callsite_support_exclusion_count") or 0) != 0:
        raise RuntimeError(
            f"Refusing to reuse unsound physical ledger record {source_path} (zero_callsite_support_exclusion_count > 0)"
        )
    mvs = [str(x) for x in (telem.get("modeler_versions_seen") or []) if x]
    if mvs:
        if mvs != [SPEC_ENGINE_VERSION]:
            raise RuntimeError(
                f"Refusing to reuse physical ledger record {source_path}: "
                f"modeler_versions_seen={mvs!r} != [{SPEC_ENGINE_VERSION!r}]"
            )
    else:
        # Allowed ONLY when 0 candidate methods were modeled (e.g. clean empty task where model_tests wasn't called)
        if int(telem.get("searched_candidate_method_count") or 0) != 0:
            raise RuntimeError(
                f"Refusing to reuse physical ledger record {source_path}: "
                f"searched_candidate_method_count={telem.get('searched_candidate_method_count')} with missing modeler_version"
            )


def preflight_v53_factorial_run(
    *,
    plan_path: Path,
    task_ids_path: Path,
    model_profile: str,
    max_runs: int,
    max_parallel: int = 1,
    slot_base: int = 10,
    output_dir: Path | None = None,
    expected_plan_sha256: str | None = None,
    expected_task_ids_sha256: str | None = None,
    shared_physical_ledger_dir: Path | None = None,
    require_credentials: bool = False,
) -> dict[str, Any]:
    """Fail-closed preflight checking plan, prompt symmetry, SHA-256s, v2.1 physical dedup provenance, and budget."""
    if not _is_strict_int(max_runs) or max_runs < 0:
        raise ValueError(f"max_runs must be a non-negative integer, got {max_runs!r}")
    _validate_slot_range(slot_base, max_parallel)

    if not plan_path.is_file():
        raise FileNotFoundError(f"Missing plan: {plan_path}")
    if not task_ids_path.is_file():
        raise FileNotFoundError(f"Missing task_ids file: {task_ids_path}")

    actual_plan_sha = sha256_file(plan_path)
    if expected_plan_sha256 and actual_plan_sha != expected_plan_sha256:
        raise RuntimeError(f"Plan SHA-256 mismatch: expected {expected_plan_sha256}, got {actual_plan_sha}")
    actual_ids_sha = sha256_file(task_ids_path)
    if expected_task_ids_sha256 and actual_ids_sha != expected_task_ids_sha256:
        raise RuntimeError(f"task_ids SHA-256 mismatch: expected {expected_task_ids_sha256}, got {actual_ids_sha}")

    spec = resolve_model_profile(model_profile)
    plan = read_json(plan_path)
    if plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(f"Model profile mismatch: plan={plan.get('model_profile')!r} != {spec.profile_name!r}")

    schema = str(plan.get("schema") or "")
    if schema not in {V53_FACTORIAL_PLAN_SCHEMA, "v53-phase45-timing-plan-v1"}:
        raise RuntimeError(f"Unsupported v5.3 plan schema: {schema!r}")

    active_arms = tuple(plan.get("arms") or ())
    if schema == V53_FACTORIAL_PLAN_SCHEMA and active_arms != FACTORIAL_ARMS:
        raise RuntimeError(f"Expected arms {list(FACTORIAL_ARMS)}, got {list(active_arms)}")
    if schema == "v53-phase45-timing-plan-v1" and active_arms != TIMING_ABLATION_ARMS:
        raise RuntimeError(f"Expected timing arms {list(TIMING_ABLATION_ARMS)}, got {list(active_arms)}")

    selected_ids = read_json(task_ids_path)
    if not isinstance(selected_ids, list) or not selected_ids or len(selected_ids) != len(set(selected_ids)):
        raise ValueError("task_ids JSON must be a non-empty list of unique task_id strings")

    if require_credentials:
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file: {secret}")

    local_phys_dir = (output_dir / "physical-ledger") if output_dir is not None else None
    local_phys_docs: dict[str, tuple[Path, dict[str, Any]]] = {}
    if local_phys_dir and local_phys_dir.is_dir():
        for pf in local_phys_dir.glob("phys_*.json"):
            pdoc = read_json(pf)
            if pdoc.get("state") == "DISPATCHED":
                raise RuntimeError(f"Local physical key {pf.stem} is PENDING_RECONCILIATION in {pf}; refusing silent re-dispatch.")
            if pdoc.get("state") == "COMPLETED" and pdoc.get("physical_key"):
                local_phys_docs[str(pdoc["physical_key"])] = (pf, pdoc)

    shared_phys_docs: dict[str, tuple[Path, dict[str, Any]]] = {}
    if shared_physical_ledger_dir and shared_physical_ledger_dir.is_dir():
        for pf in shared_physical_ledger_dir.glob("phys_*.json"):
            try:
                pdoc = read_json(pf)
                if pdoc.get("state") == "COMPLETED" and pdoc.get("physical_key"):
                    shared_phys_docs[str(pdoc["physical_key"])] = (pf, pdoc)
            except Exception:
                pass

    items_by_tid = {str(it["task_id"]): it for it in (plan.get("items") or [])}
    materials_dir = plan_path.parent
    arm_configs = plan["arm_configs"]

    validated_items: list[dict[str, Any]] = []
    unique_new_phys_keys: set[str] = set()
    skipped_missing_p0 = 0
    reused_from_local_ledger = 0
    reused_from_shared_ledger = 0

    for tid in selected_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Task {tid!r} missing from {plan_path}")
        it = items_by_tid[tid]
        ws = Path(it["stage1_task_dir"]) / "workspace"
        tmd = Path(it["stage1_task_dir"]) / "experiment-inputs/task.md"
        if not ws.is_dir() or not tmd.is_file() or sha256_file(tmd) != it.get("task_md_sha256"):
            raise RuntimeError(f"Workspace or task.md hash verification failed for {tid}")

        prompts_loaded: dict[str, str] = {}
        prompt_paths: dict[str, Path] = {}
        for arm in active_arms:
            pf = materials_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
            expected_psha = str((it.get("prompt_sha256_by_arm") or {}).get(arm) or "")
            if not pf.is_file() or sha256_file(pf) != expected_psha:
                raise RuntimeError(f"Prompt missing or SHA-256 mismatch for ({tid}, {arm})")
            prompts_loaded[arm] = pf.read_text(encoding="utf-8")
            prompt_paths[arm] = pf

            acfg = arm_configs[arm]
            p0_ok = (
                bool((it.get("prerequisite_p0_sealed_by_arm") or {}).get(arm, True))
                if schema == "v53-phase45-timing-plan-v1"
                else (True if acfg["stage"] == "stage1" else bool(it.get("prerequisite_p0_sealed", True)))
            )
            pkey = (it.get("physical_key_by_arm") or {}).get(arm)
            if not p0_ok or pkey is None:
                skipped_missing_p0 += 1
            elif str(pkey) in local_phys_docs:
                fp_l, doc_l = local_phys_docs[str(pkey)]
                _validate_reusable_physical_record(
                    doc_l,
                    source_path=fp_l,
                    expected_stage=str(acfg["stage"]),
                    expected_mount_mode=str(acfg["mount_mode"]),
                    expected_prompt_sha256=expected_psha,
                )
                reused_from_local_ledger += 1
            elif str(pkey) in shared_phys_docs:
                fp_s, doc_s = shared_phys_docs[str(pkey)]
                _validate_reusable_physical_record(
                    doc_s,
                    source_path=fp_s,
                    expected_stage=str(acfg["stage"]),
                    expected_mount_mode=str(acfg["mount_mode"]),
                    expected_prompt_sha256=expected_psha,
                )
                reused_from_shared_ledger += 1
            else:
                unique_new_phys_keys.add(str(pkey))

        if schema == V53_FACTORIAL_PLAN_SCHEMA:
            sym = audit_four_arm_prompt_symmetry(prompts_loaded)
            if not sym["ok"]:
                raise RuntimeError(f"Symmetry audit failed during preflight on {tid}: {sym['errors']}")

        validated_items.append({**it, "_prompt_paths": prompt_paths, "_workspace": ws, "_task_md": tmd})

    if len(unique_new_phys_keys) > max_runs:
        raise RuntimeError(
            f"Budget cap exceeded: {len(unique_new_phys_keys)} new physical runs required > max_runs={max_runs}"
        )

    return {
        "status": "PREFLIGHT_PASS",
        "plan_schema": schema,
        "budget_regime": plan.get("budget_regime"),
        "model_profile": spec.profile_name,
        "spec_engine_version": SPEC_ENGINE_VERSION,
        "verify_engine_version": VERIFY_ENGINE_VERSION,
        "plan_sha256": actual_plan_sha,
        "task_ids_sha256": actual_ids_sha,
        "arms": list(active_arms),
        "arm_configs": arm_configs,
        "task_count": len(validated_items),
        "logical_arm_total": len(validated_items) * len(active_arms),
        "new_unique_physical_runs": len(unique_new_phys_keys),
        "reused_from_local_physical_ledger": reused_from_local_ledger,
        "reused_from_shared_physical_ledger": reused_from_shared_ledger,
        "skipped_missing_prerequisite_p0": skipped_missing_p0,
        "max_runs": max_runs,
        "items": validated_items,
    }


def execute_v53_factorial_arms(
    *,
    plan_path: Path,
    task_ids_path: Path,
    model_profile: str,
    output_dir: Path,
    max_runs: int,
    max_parallel: int = 1,
    slot_base: int = 10,
    authorize_live: bool = False,
    expected_plan_sha256: str | None = None,
    expected_task_ids_sha256: str | None = None,
    shared_physical_ledger_dir: Path | None = None,
    executor_fn: V53ArmExecutorFn | None = None,
) -> dict[str, Any]:
    """Execute (or preflight-only) v5.3 factorial arms with atomic ledger, physical dedup, and 11-metric telemetry."""
    pre = preflight_v53_factorial_run(
        plan_path=plan_path,
        task_ids_path=task_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        max_parallel=max_parallel,
        slot_base=slot_base,
        output_dir=output_dir,
        expected_plan_sha256=expected_plan_sha256,
        expected_task_ids_sha256=expected_task_ids_sha256,
        shared_physical_ledger_dir=shared_physical_ledger_dir,
        require_credentials=(authorize_live and executor_fn is None),
    )
    if not authorize_live:
        return {
            **{k: v for k, v in pre.items() if k != "items"},
            "live_model_calls_made": 0,
            "note": "Preflight passed. Pass --authorize-live-models to dispatch runs.",
        }

    with _acquire_v53_lock(output_dir):
        phys_ledger_dir = output_dir / "physical-ledger"
        logical_ledger_dir = output_dir / "logical-ledger"
        runtime_root = output_dir / "runtime-bundles"
        phys_ledger_dir.mkdir(parents=True, exist_ok=True)
        logical_ledger_dir.mkdir(parents=True, exist_ok=True)

        # Prepare runtime bundles per unique `(rollout_limit_tokens, reminder_tokens)`
        rt_by_limit: dict[int, dict[str, Path]] = {}
        if executor_fn is None:
            for acfg in pre["arm_configs"].values():
                lim = int(acfg["rollout_limit_tokens"])
                if lim not in rt_by_limit:
                    rt_by_limit[lim] = prepare_v53_runtime_bundle(
                        runtime_root=runtime_root,
                        model_profile=pre["model_profile"],
                        rollout_limit_tokens=lim,
                        reminder_tokens=list(acfg["reminder_tokens"]),
                    )

        phys_lock = threading.Lock()
        dispatched_phys = 0

        def _load_completed_phys(
            pkey: str,
            *,
            expected_stage: str,
            expected_mount_mode: str,
            expected_prompt_sha256: str,
        ) -> dict[str, Any] | None:
            for ldir in ([phys_ledger_dir] + ([shared_physical_ledger_dir] if shared_physical_ledger_dir else [])):
                fp = ldir / f"{pkey}.json"
                if fp.is_file():
                    doc = read_json(fp)
                    if doc.get("state") == "COMPLETED":
                        _validate_reusable_physical_record(
                            doc,
                            source_path=fp,
                            expected_stage=expected_stage,
                            expected_mount_mode=expected_mount_mode,
                            expected_prompt_sha256=expected_prompt_sha256,
                        )
                        return doc
                    if ldir == phys_ledger_dir and doc.get("state") == "DISPATCHED":
                        raise RuntimeError(f"Physical key {pkey} is PENDING_RECONCILIATION in {fp}; refusing silent re-dispatch.")
            return None

        slot_q: queue.Queue[int] = queue.Queue()
        for s in range(slot_base, slot_base + max_parallel):
            slot_q.put(s)

        total_logical = sum(len(it["arm_execution_order"]) for it in pre["items"])
        done_logical = 0

        def _run_one_arm(it: dict[str, Any], arm: str) -> tuple[str, str, dict[str, Any]]:
            nonlocal dispatched_phys, done_logical
            tid = str(it["task_id"])
            acfg = pre["arm_configs"][arm]
            stage = str(acfg["stage"])
            p0_list = (
                list((it.get("p0_by_arm") or {}).get(arm) or [])
                if pre["plan_schema"] == "v53-phase45-timing-plan-v1"
                else list(it.get("canonical_p0") or [])
            )
            p0_ok = (
                bool((it.get("prerequisite_p0_sealed_by_arm") or {}).get(arm, True))
                if pre["plan_schema"] == "v53-phase45-timing-plan-v1"
                else (True if stage == "stage1" else bool(it.get("prerequisite_p0_sealed", True)))
            )
            pkey = (it.get("physical_key_by_arm") or {}).get(arm)
            log_file = logical_ledger_dir / f"{pre['model_profile']}__{tid}__{arm}.json"

            if not p0_ok or pkey is None:
                rec = {
                    "arm": arm,
                    "stage": stage,
                    "status": "MISSING_PREREQUISITE_P0",
                    "sealed": False,
                    "has_failure": True,
                    "missing_prerequisite_p0": True,
                    "failure_reason": "stage1_native_p0_unsealed",
                    "final_pred": [],
                    "valid_add": [],
                    "valid_remove": [],
                    "fallback_to_p0": False,
                    "dispatched_physically": False,
                    "physical_key": None,
                    "prompt_sha256": it["prompt_sha256_by_arm"][arm],
                    "usage": _empty_usage("none"),
                    "telemetry": extract_v53_scratch_telemetry(Path("/nonexistent"), []),
                }
                _atomic_write_json(log_file, rec)
                with phys_lock:
                    done_logical += 1
                    cur_done = done_logical
                print(f"[v5.3] ({cur_done}/{total_logical}) {tid} {arm} status=MISSING_PREREQUISITE_P0", flush=True)
                return tid, arm, rec

            with phys_lock:
                cached_phys = _load_completed_phys(
                    pkey,
                    expected_stage=stage,
                    expected_mount_mode=str(acfg["mount_mode"]),
                    expected_prompt_sha256=str(it["prompt_sha256_by_arm"][arm]),
                )
                need_dispatch = (cached_phys is None)
                if need_dispatch:
                    if dispatched_phys >= max_runs:
                        raise RuntimeError(f"max_runs={max_runs} reached before dispatching ({tid}, {arm})")
                    dispatched_phys += 1
                    _atomic_write_json(
                        phys_ledger_dir / f"{pkey}.json",
                        {
                            "state": "DISPATCHED",
                            "physical_key": pkey,
                            "task_id": tid,
                            "source_arm": arm,
                            "dispatched_at": now_utc(),
                        },
                    )

            if not need_dispatch and cached_phys is not None:
                rec = {
                    **cached_phys["result"],
                    "arm": arm,
                    "dispatched_physically": False,
                    "reused_from_physical_key": pkey,
                }
                _atomic_write_json(log_file, rec)
                with phys_lock:
                    done_logical += 1
                    cur_done = done_logical
                print(
                    f"[v5.3] ({cur_done}/{total_logical}) {tid} {arm} status={rec.get('status')} (reused)",
                    flush=True,
                )
                return tid, arm, rec

            slot = slot_q.get()
            try:
                run_dir = output_dir / "runs" / tid / arm
                scratch_dir = run_dir / "scratch"
                scratch_dir.mkdir(parents=True, exist_ok=True)
                job = {
                    "task_id": tid,
                    "arm": arm,
                    "stage": stage,
                    "mount_mode": acfg["mount_mode"],
                    "rollout_limit_tokens": int(acfg["rollout_limit_tokens"]),
                    "timeout_seconds": int(acfg["timeout_seconds"]),
                    "model_profile": pre["model_profile"],
                    "base_workspace": it["_workspace"],
                    "stage1_task_dir": it["stage1_task_dir"],
                    "prompt_path": it["_prompt_paths"][arm],
                    "canonical_p0": p0_list,
                    "arm_run_dir": run_dir,
                    "scratch_dir": scratch_dir,
                    "runtime_bundle": rt_by_limit.get(int(acfg["rollout_limit_tokens"])),
                    "slot": slot,
                }
                exec_fn = executor_fn or _default_v53_container_executor
                raw_exec = exec_fn(job)
            finally:
                slot_q.put(slot)

            if raw_exec.get("pre_dispatch_error") and not raw_exec.get("agent_dispatched", True):
                with phys_lock:
                    dispatched_phys = max(0, dispatched_phys - 1)
                    with contextlib.suppress(OSError):
                        (phys_ledger_dir / f"{pkey}.json").unlink()
                raise RuntimeError(
                    f"Pre-dispatch Docker fault before agent launch on ({tid}, {arm}): {raw_exec.get('failure_reason')}"
                )

            parsed_out = parse_and_canonicalize_v53_output(
                stage=stage,
                repo_root=Path(it["_workspace"]),
                raw_text=str(raw_exec.get("raw_response") or ""),
                canonical_p0=p0_list,
                container_error=raw_exec.get("failure_reason"),
            )
            telemetry = extract_v53_scratch_telemetry(run_dir / "scratch", parsed_out["final_pred"])
            usage = _normalize_usage(raw_exec.get("usage"))

            res_rec = {
                "arm": arm,
                "stage": stage,
                "mount_mode": acfg["mount_mode"],
                "status": "FAILED_FALLBACK" if parsed_out["has_failure"] else "OK",
                "sealed": parsed_out["sealed"],
                "has_failure": parsed_out["has_failure"],
                "missing_prerequisite_p0": False,
                "failure_reason": parsed_out["failure_reason"],
                "final_pred": parsed_out["final_pred"],
                "valid_add": parsed_out["valid_add"],
                "valid_remove": parsed_out["valid_remove"],
                "fallback_to_p0": parsed_out["fallback_to_p0"],
                "dispatched_physically": True,
                "reused_from_physical_key": None,
                "physical_key": pkey,
                "prompt_sha256": it["prompt_sha256_by_arm"][arm],
                "elapsed_seconds": raw_exec.get("elapsed_seconds"),
                "started_at": raw_exec.get("started_at"),
                "finished_at": raw_exec.get("finished_at"),
                "usage": usage,
                "telemetry": telemetry,
            }
            _atomic_write_json(
                phys_ledger_dir / f"{pkey}.json",
                {
                    "state": "COMPLETED",
                    "physical_key": pkey,
                    "completed_at": now_utc(),
                    "result": res_rec,
                },
            )
            _atomic_write_json(log_file, res_rec)
            with phys_lock:
                done_logical += 1
                cur_done = done_logical
            print(
                f"[v5.3] ({cur_done}/{total_logical}) {tid} {arm} status={res_rec['status']} "
                f"pred={len(res_rec['final_pred'])} clauses={telemetry['clause_total_count']} "
                f"verif={telemetry['verifier_invocation_count']} elapsed={res_rec['elapsed_seconds']}s",
                flush=True,
            )
            return tid, arm, res_rec

        # Schedule across (round_idx, task) so every task's randomized arm permutation is interleaved
        # while avoiding task-level tail blocking across concurrent slots.
        scheduled_jobs: list[tuple[dict[str, Any], str]] = []
        max_arms = max((len(it["arm_execution_order"]) for it in pre["items"]), default=0)
        for r_idx in range(max_arms):
            for it in pre["items"]:
                if r_idx < len(it["arm_execution_order"]):
                    scheduled_jobs.append((it, it["arm_execution_order"][r_idx]))

        arms_by_tid: dict[str, dict[str, Any]] = {it["task_id"]: {} for it in pre["items"]}
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futs = [pool.submit(_run_one_arm, it, arm) for it, arm in scheduled_jobs]
            for fut in as_completed(futs):
                tid_r, arm_r, rec_r = fut.result()
                arms_by_tid[tid_r][arm_r] = rec_r

        ordered_rows = [
            {
                "task_id": it["task_id"],
                "dataset": it["dataset"],
                "prerequisite_p0_sealed": it.get("prerequisite_p0_sealed", True),
                "canonical_p0": it.get("canonical_p0") or [],
                "arms": {a: arms_by_tid[it["task_id"]][a] for a in pre["arms"]},
            }
            for it in pre["items"]
        ]
        runs_jsonl = output_dir / "factorial-runs.jsonl"
        with runs_jsonl.open("w", encoding="utf-8") as fh:
            for r in ordered_rows:
                fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")

        comp_doc = {
            "schema": "v53-factorial-run-completion-v1",
            "completed_at": now_utc(),
            "model_profile": pre["model_profile"],
            "budget_regime": pre["budget_regime"],
            "task_count": len(ordered_rows),
            "dispatched_physical_runs": dispatched_phys,
            "runs_jsonl": str(runs_jsonl),
            "runs_jsonl_sha256": sha256_file(runs_jsonl),
        }
        _atomic_write_json(output_dir / "factorial-completion.json", comp_doc)
        return comp_doc


_DOCKER_LIFECYCLE_LOCK = threading.Lock()


def _reclaim_dead_v53_slot_resources(slot: int) -> None:
    """Reclaim non-running `v53-*` containers and orphaned networks for `slot`."""
    slot_tag = f"-s{slot}"
    try:
        ps_run = subprocess.run(["docker", "ps", "--format", "{{.Names}}"], capture_output=True, text=True, check=False, timeout=15)
        if ps_run.returncode != 0:
            return
        if any(nm.strip().startswith("v53-") and (f"{slot_tag}-" in nm or nm.strip().endswith(slot_tag)) for nm in ps_run.stdout.splitlines()):
            return
        ps_all = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=False, timeout=15)
        if ps_all.returncode == 0:
            dead = [
                nm.strip()
                for nm in ps_all.stdout.splitlines()
                if nm.strip().startswith("v53-") and (f"{slot_tag}-" in nm or nm.strip().endswith(slot_tag))
            ]
            if dead:
                subprocess.run(["docker", "rm", "-f", *dead], capture_output=True, check=False, timeout=30)
        net_ls = subprocess.run(["docker", "network", "ls", "--format", "{{.Name}}"], capture_output=True, text=True, check=False, timeout=15)
        if net_ls.returncode == 0:
            orphans = [
                nm.strip()
                for nm in net_ls.stdout.splitlines()
                if nm.strip().startswith("v53-")
                and (nm.strip().endswith(f"{slot_tag}_baseline-detect-private") or nm.strip().endswith(f"{slot_tag}_baseline-detect-uplink"))
            ]
            if orphans:
                subprocess.run(["docker", "network", "rm", *orphans], capture_output=True, check=False, timeout=30)
    except Exception:
        pass


def _hard_teardown_v53_compose_project(compose_f: Path, project_name: str) -> None:
    with contextlib.suppress(Exception):
        subprocess.run(
            ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "down", "-v", "--remove-orphans"],
            capture_output=True,
            timeout=60,
        )
    with contextlib.suppress(Exception):
        ps_all = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=False, timeout=15)
        if ps_all.returncode == 0:
            rem = [nm.strip() for nm in ps_all.stdout.splitlines() if nm.strip().startswith(project_name)]
            if rem:
                subprocess.run(["docker", "rm", "-f", *rem], capture_output=True, check=False, timeout=30)
    with contextlib.suppress(Exception):
        subprocess.run(
            ["docker", "network", "rm", f"{project_name}_baseline-detect-private", f"{project_name}_baseline-detect-uplink"],
            capture_output=True,
            check=False,
            timeout=30,
        )


def _default_v53_container_executor(job: dict[str, Any]) -> dict[str, Any]:
    """Run one isolated v5.3 arm inside a read-only Codex container with physical capability mounts."""
    tid = job["task_id"]
    arm = job["arm"]
    spec = resolve_model_profile(job["model_profile"])
    run_dir = Path(job["arm_run_dir"])
    ws_dst = run_dir / "workspace"
    out_dir = run_dir / "output"
    scratch_dir = Path(job["scratch_dir"])
    inp_dir = run_dir / "experiment-inputs"
    for d in (ws_dst, out_dir, scratch_dir, inp_dir):
        d.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o777)
    os.chmod(scratch_dir, 0o777)

    if not any(ws_dst.iterdir()):
        _hardlink_or_copy_tree(Path(job["base_workspace"]), ws_dst)
        _prepare_native_workspace(ws_dst, scratch_dir)
    else:
        for tech_d in NATIVE_TECH_DIRS:
            (scratch_dir / tech_d).mkdir(parents=True, exist_ok=True)

    dst_tmd = inp_dir / "task.md"
    if dst_tmd.exists() or dst_tmd.is_symlink():
        dst_tmd.unlink()
    shutil.copy2(Path(job["stage1_task_dir"]) / "experiment-inputs/task.md", dst_tmd)
    if job["stage"] == "stage2":
        p0_f = inp_dir / "p0.json"
        if p0_f.exists():
            p0_f.unlink()
        p0_f.write_text(json.dumps(list(job["canonical_p0"]), indent=2) + "\n", encoding="utf-8")
    _make_read_only_files(inp_dir)

    slot = int(job["slot"])
    timeout_s = int(job["timeout_seconds"])
    proj = f"v53-{arm.lower().replace('_', '')}-{tid.replace('_', '-').lower()[:34]}-s{slot}"
    compose_doc = build_v53_compose_doc(
        project_name=proj,
        task_id=tid,
        model_profile=spec.profile_name,
        mount_mode=job["mount_mode"],
        workspace_dir=ws_dst,
        task_input_dir=inp_dir,
        output_dir=out_dir,
        scratch_dir=scratch_dir,
        runtime_bundle=job["runtime_bundle"],
        slot=slot,
        include_secret=True,
    )
    priv_cidr = compose_doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"]
    up_cidr = compose_doc["networks"]["baseline-detect-uplink"]["ipam"]["config"][0]["subnet"]
    with _DOCKER_LIFECYCLE_LOCK:
        active = detect_active_docker_subnets()
        if priv_cidr in active or up_cidr in active:
            _reclaim_dead_v53_slot_resources(slot)
            active = detect_active_docker_subnets()
        try:
            assert_subnet_available(priv_cidr, active_subnets=active)
            assert_subnet_available(up_cidr, active_subnets=active)
        except Exception as exc:
            return {
                "raw_response": "",
                "failure_reason": f"pre_dispatch_subnet_collision:{type(exc).__name__}:{exc}",
                "agent_dispatched": False,
                "pre_dispatch_error": True,
                "started_at": now_utc(),
                "finished_at": now_utc(),
                "elapsed_seconds": 0.0,
                "usage": _empty_usage("none"),
            }

    compose_f = run_dir / "compose.v53.yaml"
    compose_f.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")

    catalog_parent = str(Path(spec.catalog_relpath).parent)
    cmd_str = (
        "set -eu; "
        "export CODEX_HOME=/run/sdd-home/.codex-run; "
        f"mkdir -p \"$CODEX_HOME/{catalog_parent}\"; "
        "cp /run/sdd-home/.codex/config.toml \"$CODEX_HOME/config.toml\"; "
        f"cp /run/sdd-home/.codex/{spec.config_filename} \"$CODEX_HOME/{spec.config_filename}\"; "
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} \"$CODEX_HOME/{spec.catalog_relpath}\"; "
        f"exec timeout --foreground --signal=TERM --kill-after=30s {timeout_s}s "
        f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} "
        "--ephemeral --json --add-dir /scratch --output-last-message /output/final-response.txt "
        "-c 'shell_environment_policy.set.BASH_ENV=\"/run/native-shell-env.sh\"' "
        "--color never -C /workspace -"
    )
    prompt_bytes = Path(job["prompt_path"]).read_bytes()
    t0 = time.monotonic()
    started = now_utc()
    err_reason: str | None = None
    agent_dispatched = False
    pre_dispatch_error = False
    try:
        proxy_err: Exception | None = None
        for attempt in range(2):
            try:
                with _DOCKER_LIFECYCLE_LOCK:
                    subprocess.run(
                        ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "up", "-d", "baseline-detect-proxy"],
                        check=True,
                        capture_output=True,
                        timeout=180,
                    )
                proxy_err = None
                break
            except Exception as exc:
                proxy_err = exc
                if attempt == 0:
                    with _DOCKER_LIFECYCLE_LOCK:
                        _hard_teardown_v53_compose_project(compose_f, proj)
                        _reclaim_dead_v53_slot_resources(slot)
                    time.sleep(2.0)

        if proxy_err is not None:
            pre_dispatch_error = True
            err_reason = f"pre_dispatch_proxy_up_error:{type(proxy_err).__name__}:{proxy_err}"
        else:
            agent_dispatched = True
            cp = subprocess.run(
                [
                    "docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect",
                    "run", "--rm", "--name", f"{proj}-agent-1", "-T", "baseline-detect-agent", "/bin/sh", "-c", cmd_str,
                ],
                input=prompt_bytes,
                capture_output=True,
                timeout=timeout_s + 90,
            )
            (out_dir / "agent.jsonl").write_bytes(cp.stdout)
            (out_dir / "agent.stderr.log").write_bytes(cp.stderr)
            if cp.returncode == 124:
                err_reason = f"timeout_{timeout_s}s"
            elif cp.returncode != 0:
                err_reason = f"container_exit_{cp.returncode}"
    except subprocess.TimeoutExpired:
        err_reason = f"host_timeout_{timeout_s + 90}s"
    except Exception as exc:
        err_reason = f"runtime_exception:{type(exc).__name__}:{exc}"
    finally:
        with _DOCKER_LIFECYCLE_LOCK:
            _hard_teardown_v53_compose_project(compose_f, proj)
            _reclaim_dead_v53_slot_resources(slot)

    final_f = out_dir / "final-response.txt"
    agent_f = out_dir / "agent.jsonl"
    raw_txt = final_f.read_text(encoding="utf-8", errors="replace") if final_f.is_file() else ""
    if not raw_txt.strip() and agent_f.is_file():
        raw_txt = extract_last_agent_message_from_jsonl(agent_f.read_text(encoding="utf-8", errors="replace")) or ""

    usage = _read_usage_or_none(out_dir / "token-usage.json", agent_f)
    with contextlib.suppress(OSError):
        shutil.rmtree(ws_dst)

    return {
        "raw_response": raw_txt,
        "failure_reason": err_reason,
        "agent_dispatched": agent_dispatched,
        "pre_dispatch_error": pre_dispatch_error,
        "started_at": started,
        "finished_at": now_utc(),
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        "usage": usage,
    }


def run_v53_container_isolation_probe(*, sample_workspace: Path, model_profile: str = "deepseek-flash") -> dict[str, Any]:
    """Boot real `--network none` Docker containers (0 secrets, 0 API calls) verifying physical mount isolation."""
    masked = detect_masked_benchmark_paths()
    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix="v53-iso-probe-") as td:
        root = Path(td)
        rt = prepare_v53_runtime_bundle(
            runtime_root=root / "rt",
            model_profile=model_profile,
            rollout_limit_tokens=250_000,
            reminder_tokens=[25_000, 10_000],
        )
        ws = root / "ws"
        scratch = root / "scratch"
        out_d = root / "out"
        inp_d = root / "inp"
        for d in (scratch, out_d, inp_d):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(scratch, 0o777)
        os.chmod(out_d, 0o777)
        shutil.copytree(sample_workspace, ws)
        _prepare_native_workspace(ws, scratch)
        (inp_d / "task.md").write_text("## Title\nProbe\n\n## Body\nOffline isolation probe.\n", encoding="utf-8")
        _make_read_only_files(inp_d)

        for mode, inner_cmd in (
            (
                "spec_only",
                "test ! -e /run/v53-verify && test ! -e /run/fv-runtime && python3 /run/v53-spec/v53_tool.py selftest",
            ),
            (
                "spec_and_verify",
                "python3 /run/v53-spec/v53_tool.py selftest && python3 /run/v53-verify/v53_verify.py selftest",
            ),
            (
                "bare_free_review",
                "test ! -e /run/v53-spec && test ! -e /run/v53-verify && echo '{\"bare_ok\": true}'",
            ),
        ):
            cmd: list[str] = [
                "docker", "run", "--rm", "--network", "none",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
                "--tmpfs", "/run/sdd-home:rw,noexec,nosuid,size=64m,mode=1777",
                "-e", "HOME=/run/sdd-home",
                "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
                "-e", "CODEX_HOME=/run/sdd-home/.codex",
                "-e", f"V53_EXPECT_MODE={mode}",
                "-e", "PYTHONPATH=/run/sitecustomize-dir",
                "-v", f"{ws}:/workspace:ro",
                "-v", f"{scratch}/.git:/workspace/.git:ro",
                "-v", f"{scratch}/.agents:/workspace/.agents:ro",
                "-v", f"{inp_d}:/task-input:ro",
                "-v", f"{scratch}:/scratch:rw",
                "-v", f"{out_d}:/output:rw",
                "-v", f"{rt['entrypoint_path']}:/run/v53-entrypoint.sh:ro",
                "-v", f"{rt['sitecustomize_path']}:/run/sitecustomize-dir/sitecustomize.py:ro",
                "--tmpfs", "/opt/sdd-tools:ro,size=1m",
            ]
            for mp in masked:
                cmd.extend(["--tmpfs", f"{mp}:ro,size=1m"])
            if mode in {"spec_only", "spec_and_verify"}:
                cmd.extend(["-v", f"{rt['v53_spec_dir']}:/run/v53-spec:ro"])
            if mode == "spec_and_verify":
                cmd.extend(["-v", f"{rt['v53_verify_dir']}:/run/v53-verify:ro"])
                if FV_RUNTIME_DIR.is_dir():
                    cmd.extend(["-e", "FV_RUNTIME_DIR=/run/fv-runtime", "-v", f"{FV_RUNTIME_DIR}:/run/fv-runtime:ro"])

            cmd.extend(["--entrypoint", "/run/v53-entrypoint.sh", AGENT_IMAGE, "/bin/sh", "-c", inner_cmd])
            cp = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
            results[mode] = {
                "ok": cp.returncode == 0,
                "returncode": cp.returncode,
                "stdout": cp.stdout.strip(),
                "stderr": cp.stderr.strip(),
            }

        # Negative fault-injection check: mounting `/run/v53-verify` into `spec_only` MUST be blocked (exit 68)!
        fault_cmd: list[str] = [
            "docker", "run", "--rm", "--network", "none",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "--tmpfs", "/run/sdd-home:rw,noexec,nosuid,size=64m,mode=1777",
            "-e", "HOME=/run/sdd-home",
            "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
            "-e", "CODEX_HOME=/run/sdd-home/.codex",
            "-e", "V53_EXPECT_MODE=spec_only",
            "-v", f"{ws}:/workspace:ro",
            "-v", f"{scratch}/.git:/workspace/.git:ro",
            "-v", f"{scratch}/.agents:/workspace/.agents:ro",
            "-v", f"{inp_d}:/task-input:ro",
            "-v", f"{scratch}:/scratch:rw",
            "-v", f"{out_d}:/output:rw",
            "-v", f"{rt['entrypoint_path']}:/run/v53-entrypoint.sh:ro",
            "-v", f"{rt['v53_spec_dir']}:/run/v53-spec:ro",
            "-v", f"{rt['v53_verify_dir']}:/run/v53-verify:ro",
            "--tmpfs", "/opt/sdd-tools:ro,size=1m",
            "--entrypoint", "/run/v53-entrypoint.sh", AGENT_IMAGE, "/bin/sh", "-c", "echo leaked",
        ]
        f_cp = subprocess.run(fault_cmd, capture_output=True, text=True, check=False, timeout=60)
        results["fault_injection_verify_in_spec_only_blocked"] = {
            "ok": f_cp.returncode == 68,
            "returncode": f_cp.returncode,
            "stderr": f_cp.stderr.strip(),
        }

    all_ok = all(v["ok"] for v in results.values())
    return {
        "schema": "v53-container-isolation-probe-v1",
        "probed_at": now_utc(),
        "live_model_calls_made": 0,
        "passed": all_ok,
        "modes": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--stage1-model-root", type=Path, required=True)
    p_prep.add_argument("--task-ids", type=Path, required=True)
    p_prep.add_argument("--output-dir", type=Path, required=True)
    p_prep.add_argument("--model-profile", default="deepseek-flash")
    p_prep.add_argument("--budget-regime", choices=("equal_370k", "deployed_250k"), default="equal_370k")

    p_run = sub.add_parser("run")
    p_run.add_argument("--plan", type=Path, required=True)
    p_run.add_argument("--task-ids", type=Path, required=True)
    p_run.add_argument("--output-dir", type=Path, required=True)
    p_run.add_argument("--model-profile", default="deepseek-flash")
    p_run.add_argument("--max-runs", type=int, required=True)
    p_run.add_argument("--max-parallel", type=int, default=1)
    p_run.add_argument("--slot-base", type=int, default=10)
    p_run.add_argument("--shared-physical-ledger", type=Path, default=None)
    p_run.add_argument("--authorize-live-models", action="store_true")

    p_probe = sub.add_parser("probe-isolation")
    p_probe.add_argument("--sample-workspace", type=Path, required=True)
    p_probe.add_argument("--model-profile", default="deepseek-flash")

    args = parser.parse_args()
    if args.command == "prepare":
        tids = read_json(args.task_ids)
        doc = prepare_v53_factorial_materials(
            stage1_model_root=args.stage1_model_root,
            output_dir=args.output_dir,
            task_ids=tids,
            model_profile=args.model_profile,
            budget_regime=args.budget_regime,
        )
        print(json.dumps({"status": "PREPARED", "task_count": doc["task_count"], "plan": str(args.output_dir / "factorial-plan.json")}, indent=2))
        return 0
    if args.command == "probe-isolation":
        res = run_v53_container_isolation_probe(sample_workspace=args.sample_workspace, model_profile=args.model_profile)
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1

    res = execute_v53_factorial_arms(
        plan_path=args.plan,
        task_ids_path=args.task_ids,
        model_profile=args.model_profile,
        output_dir=args.output_dir,
        max_runs=args.max_runs,
        max_parallel=args.max_parallel,
        slot_base=args.slot_base,
        authorize_live=args.authorize_live_models,
        shared_physical_ledger_dir=args.shared_physical_ledger,
    )
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
