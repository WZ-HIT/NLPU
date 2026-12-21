"""Isolated Stage-2 R/L/S paired execution runner for v5.1 (Work Orders P2, P3 & P4.1).

Design invariants:
- Fail-closed preflight by default: refuses live dispatch unless `--authorize-live-models`
  is explicitly passed AND all plan/prompt/pilot/budget/credential/L-S-parity checks pass.
- Dedicated `--check-runtime` verifies templates, local Docker images, and credential
  existence/readability without printing keys or invoking any live model.
- Reuses `external_baselines.py::render_baseline_compose` with structural `10.246.<slot>.0/24`
  rewriting and active-subnet conflict detection, without touching any frozen `v5` module.
- Executes each task in its randomized `arm_execution_order` with fresh context per arm.
- Two-phase atomic ledger (`DISPATCHED` -> `COMPLETED`) with `fcntl.flock` concurrency lock:
  - Resumes only when full fingerprints (schema, mode, plan, pilot, P0, prompt, base, budget) match.
  - Marks any previously `DISPATCHED` but unfinished arm as `PENDING_RECONCILIATION` without
    silently re-dispatching.
- Preserves missing token usage as `None` (never fills `0`), falling back from
  `output/token-usage.json` to `agent.jsonl` `turn.completed` events with explicit status
  (`COMPLETE` | `PARTIAL` | `MISSING`).
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable, Iterator

import yaml

from .external_baselines import (
    NATIVE_TECH_DIRS,
    PORTABLE_NATIVE_ENTRYPOINT,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
    render_baseline_compose,
)
from .model_profiles import resolve_model_profile, resolve_secret_file, verify_profile_bundle
from .multirepo_runner import (
    AGENT_IMAGE,
    BENCH,
    PORTABLE_SITECUSTOMIZE,
    PROXY_IMAGE,
    REFERENCE_SECURITY_TASK,
    _hardlink_or_copy_tree,
    _make_read_only_files,
    detect_masked_benchmark_paths,
    now_utc,
    read_json,
    sha256_file,
    write_json,
)
from .v51_delivery_audit import audit_v2_task_prompts
from .v51_paired_stage2 import (
    ALLOWED_TRAIN_DATASETS,
    EVIDENCE_MODE_FIVE_ARM_Q0,
    EVIDENCE_MODE_LEGACY,
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    FIVE_ARM_PLAN_SCHEMA,
    FIVE_PAIRED_ARMS,
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    SUPPORTED_PAIRED_ARMS,
    TIMEOUT_SECONDS_S2,
    apply_stage2_delta,
    arm_fs_name,
    parse_stage2_delta,
    verify_assembled_five_arm_prompts,
)

# Signature for pluggable arm executor (mocked in offline tests; Docker container in live runs)
ArmExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]

STAGE2_SUBNET_SECOND_OCTET = 246
STAGE2_UPLINK_SECOND_OCTET = 247


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON via same-directory temp file + `os.replace`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@contextlib.contextmanager
def _acquire_runner_lock(output_dir: Path) -> Iterator[Path]:
    """Acquire non-blocking exclusive `fcntl.flock` to prevent concurrent runs on the same output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".v51-pair-runner.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                f"Another v51_pair_runner instance already holds lock {lock_path}; refusing concurrent launch."
            ) from exc
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "locked_at": now_utc()}) + "\n")
        fh.flush()
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def _validate_slot_range(slot_base: int, max_parallel: int) -> None:
    if not _is_strict_int(slot_base) or not _is_strict_int(max_parallel):
        raise ValueError(f"slot_base ({slot_base!r}) and max_parallel ({max_parallel!r}) must be integers")
    if max_parallel < 1:
        raise ValueError(f"max_parallel must be >= 1, got {max_parallel}")
    slot_end = slot_base + max_parallel - 1
    if slot_base < 1 or slot_end > 254:
        raise ValueError(
            f"Illegal subnet slot range [{slot_base}, {slot_end}]: all slots must lie within [1, 254]"
        )


def detect_active_docker_subnets() -> set[str]:
    """Return active Docker bridge/overlay IPAM subnet CIDRs (empty set if Docker unavailable)."""
    try:
        ls = subprocess.run(
            ["docker", "network", "ls", "-q"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if ls.returncode != 0:
            return set()
        net_ids = [ln.strip() for ln in ls.stdout.splitlines() if ln.strip()]
        if not net_ids:
            return set()
        insp = subprocess.run(
            ["docker", "network", "inspect", *net_ids],
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
        if insp.returncode != 0:
            return set()
        docs = json.loads(insp.stdout)
    except Exception:
        return set()
    subnets: set[str] = set()
    for net in docs if isinstance(docs, list) else []:
        ipam = (net or {}).get("IPAM") or {}
        for cfg in ipam.get("Config") or []:
            cidr = (cfg or {}).get("Subnet")
            if isinstance(cidr, str) and cidr.strip():
                subnets.add(cidr.strip())
    return subnets


def assert_subnet_available(subnet_cidr: str, active_subnets: set[str] | None = None) -> None:
    """Fail closed if `subnet_cidr` collides with an active Docker network."""
    active = detect_active_docker_subnets() if active_subnets is None else active_subnets
    if subnet_cidr in active:
        raise RuntimeError(
            f"Docker subnet collision: {subnet_cidr} is already in use by an active Docker network. "
            "Choose a different --slot-base or clean up stale networks."
        )


def _reclaim_dead_slot_resources(slot: int) -> list[str]:
    """Reclaim non-running `v51-s2-*-s<slot>-*` containers and orphaned networks for `slot`.

    Never touches running containers or resources outside `v51-s2-*` for `slot`.
    """
    reclaimed: list[str] = []
    slot_c_tag = f"-s{slot}-"
    slot_n_priv = f"-s{slot}_baseline-detect-private"
    slot_n_up = f"-s{slot}_baseline-detect-uplink"
    try:
        ps_run = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if ps_run.returncode != 0:
            return reclaimed
        running_on_slot = [
            nm.strip()
            for nm in ps_run.stdout.splitlines()
            if nm.strip().startswith("v51-s2-") and slot_c_tag in nm
        ]
        if running_on_slot:
            # Active running container owns this slot; refuse cleanup so subnet check fails closed.
            return reclaimed

        ps_all = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if ps_all.returncode == 0:
            dead_containers = [
                nm.strip()
                for nm in ps_all.stdout.splitlines()
                if nm.strip().startswith("v51-s2-") and slot_c_tag in nm
            ]
            if dead_containers:
                rm_cp = subprocess.run(
                    ["docker", "rm", "-f", *dead_containers],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if rm_cp.returncode == 0:
                    reclaimed.extend(dead_containers)

        net_ls = subprocess.run(
            ["docker", "network", "ls", "--format", "{{.Name}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        if net_ls.returncode == 0:
            orphan_nets = [
                nm.strip()
                for nm in net_ls.stdout.splitlines()
                if nm.strip().startswith("v51-s2-")
                and (nm.strip().endswith(slot_n_priv) or nm.strip().endswith(slot_n_up))
            ]
            if orphan_nets:
                nrm_cp = subprocess.run(
                    ["docker", "network", "rm", *orphan_nets],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if nrm_cp.returncode == 0:
                    reclaimed.extend(orphan_nets)
    except Exception:
        return reclaimed
    return reclaimed


def _hard_teardown_compose_project(*, compose_f: Path, project_name: str) -> str | None:
    """Tear down Stage-2 Compose stack with explicit container/network fallback cleanup."""
    cleanup_error: str | None = None
    need_fallback = False
    try:
        down_cp = subprocess.run(
            ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "down", "-v", "--remove-orphans"],
            capture_output=True,
            check=False,
            timeout=120,
        )
        if down_cp.returncode != 0:
            cleanup_error = f"compose_down_exit_{down_cp.returncode}"
            need_fallback = True
    except Exception as exc:
        cleanup_error = f"compose_down_exception:{type(exc).__name__}:{exc}"
        need_fallback = True

    if need_fallback:
        with contextlib.suppress(Exception):
            ps_q = subprocess.run(
                ["docker", "ps", "-aq", "--filter", f"label=com.docker.compose.project={project_name}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            cids = [ln.strip() for ln in (ps_q.stdout or "").splitlines() if ln.strip()] if ps_q.returncode == 0 else []
            targets = list(dict.fromkeys([*cids, f"{project_name}-agent-1", f"{project_name}-baseline-detect-proxy-1"]))
            subprocess.run(
                ["docker", "rm", "-f", *targets],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        with contextlib.suppress(Exception):
            subprocess.run(
                [
                    "docker",
                    "network",
                    "rm",
                    f"{project_name}_baseline-detect-private",
                    f"{project_name}_baseline-detect-uplink",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
    return cleanup_error


def build_stage2_compose_doc(
    *,
    project_name: str,
    task_id: str,
    model_profile: str,
    workspace_dir: Path,
    task_input_dir: Path,
    output_dir: Path,
    scratch_dir: Path,
    runtime_bundle: dict[str, Path],
    slot: int,
    masked_site_packages: list[str] | None = None,
    include_secret: bool = True,
    secret_file: Path | None = None,
    subnet_second_octet: int = STAGE2_SUBNET_SECOND_OCTET,
    uplink_second_octet: int = STAGE2_UPLINK_SECOND_OCTET,
) -> dict[str, Any]:
    """Construct real Stage-2 Compose config via `render_baseline_compose` with structural 10.246/10.247 rewrite."""
    if not _is_strict_int(slot) or not (1 <= slot <= 254):
        raise ValueError(f"Illegal Stage-2 subnet slot: {slot!r} (expected integer in 1..254)")
    if not _is_strict_int(subnet_second_octet) or not (0 <= subnet_second_octet <= 255):
        raise ValueError(f"Illegal subnet_second_octet: {subnet_second_octet!r}")
    if not _is_strict_int(uplink_second_octet) or not (0 <= uplink_second_octet <= 255) or uplink_second_octet == subnet_second_octet:
        raise ValueError(f"Illegal uplink_second_octet: {uplink_second_octet!r}")

    spec = resolve_model_profile(model_profile)
    masked = detect_masked_benchmark_paths() if masked_site_packages is None else list(masked_site_packages)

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
        secret_file=secret_file,
    )

    # Structural rewrite from default `10.245.<slot>.*` to `10.<subnet_second_octet>.<slot>.*`
    # across all four network/host fields, with explicit field-by-field assertions (no global string replace).
    prefix = f"10.{subnet_second_octet}.{slot}."
    expected_subnet = f"{prefix}0/24"
    expected_proxy_ip = f"{prefix}2"
    expected_agent_ip = f"{prefix}3"
    expected_extra_host = f"{spec.provider_host}={expected_proxy_ip}"

    ipam_cfgs = doc["networks"]["baseline-detect-private"]["ipam"]["config"]
    assert isinstance(ipam_cfgs, list) and len(ipam_cfgs) == 1
    ipam_cfgs[0]["subnet"] = expected_subnet

    expected_uplink_subnet = f"10.{uplink_second_octet}.{slot}.0/24"
    doc["networks"]["baseline-detect-uplink"]["ipam"] = {
        "config": [{"subnet": expected_uplink_subnet}]
    }

    proxy_net = doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]
    proxy_net["ipv4_address"] = expected_proxy_ip

    agent_svc = doc["services"]["baseline-detect-agent"]
    agent_svc["networks"]["baseline-detect-private"]["ipv4_address"] = expected_agent_ip

    extra_hosts = agent_svc["extra_hosts"]
    assert isinstance(extra_hosts, list) and len(extra_hosts) == 1
    assert extra_hosts[0].startswith(f"{spec.provider_host}="), extra_hosts
    agent_svc["extra_hosts"] = [expected_extra_host]

    # Field-by-field verification that no `10.245.` remnants remain on any rewritten field
    assert doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"] == expected_subnet
    assert doc["networks"]["baseline-detect-uplink"]["ipam"]["config"][0]["subnet"] == expected_uplink_subnet
    assert doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]["ipv4_address"] == expected_proxy_ip
    assert doc["services"]["baseline-detect-agent"]["networks"]["baseline-detect-private"]["ipv4_address"] == expected_agent_ip
    assert doc["services"]["baseline-detect-agent"]["extra_hosts"] == [expected_extra_host]
    if subnet_second_octet != 245:
        for val in (
            doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"],
            doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]["ipv4_address"],
            doc["services"]["baseline-detect-agent"]["networks"]["baseline-detect-private"]["ipv4_address"],
            doc["services"]["baseline-detect-agent"]["extra_hosts"][0],
        ):
            assert "10.245." not in val, f"Unexpected 10.245 remnant in {val}"

    return doc


def _prepare_stage2_runtime_bundle(runtime_root: Path, model_profile: str) -> dict[str, Path]:
    """Prepare isolated read-only runtime config (`120k` rollout cap) and security files for Stage-2 containers."""
    spec = resolve_model_profile(model_profile)
    runtime_dst = runtime_root / "runtime"
    sec_dir = runtime_root / "security"
    if not runtime_dst.exists():
        src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
        shutil.copytree(src_runtime, runtime_dst)
        cfg_toml = runtime_dst / "config.toml"
        txt = cfg_toml.read_text(encoding="utf-8")
        assert "limit_tokens = 100000" in txt
        txt = txt.replace("limit_tokens = 100000", f"limit_tokens = {ROLLOUT_LIMIT_TOKENS_S2}")
        txt = txt.replace("[25000, 10000]", str(REMINDER_TOKENS_S2))
        cfg_toml.write_text(txt, encoding="utf-8")
        parsed = tomllib.loads(cfg_toml.read_text(encoding="utf-8"))
        assert parsed["features"]["rollout_budget"]["limit_tokens"] == ROLLOUT_LIMIT_TOKENS_S2
        assert parsed["features"]["rollout_budget"]["reminder_at_remaining_tokens"] == REMINDER_TOKENS_S2
        verify_profile_bundle(spec, runtime_dst, BENCH)

    if not sec_dir.exists():
        sec_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
        shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
        ep_f = sec_dir / "baseline-entrypoint.sh"
        ep_f.write_text(PORTABLE_NATIVE_ENTRYPOINT, encoding="utf-8")
        ep_f.chmod(0o555)
        nse_f = sec_dir / "native-shell-env.sh"
        nse_f.write_text(PORTABLE_NATIVE_SHELL_ENV, encoding="utf-8")
        nse_f.chmod(0o444)
        sc_f = sec_dir / "sitecustomize.py"
        sc_f.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
        sc_f.chmod(0o444)
        _make_read_only_files(sec_dir)

    return {
        "runtime_dir": runtime_dst,
        "seccomp_path": sec_dir / "seccomp.json",
        "haproxy_cfg_path": sec_dir / "haproxy.cfg",
        "entrypoint_path": sec_dir / "baseline-entrypoint.sh",
        "sitecustomize_path": sec_dir / "sitecustomize.py",
    }


def check_stage2_runtime(*, model_profile: str) -> dict[str, Any]:
    """Offline environment readiness check: templates, Docker images, and credential readability (no live API calls)."""
    spec = resolve_model_profile(model_profile)
    checks: dict[str, Any] = {}
    blocking: list[str] = []

    # 1. Runtime templates & budget transform
    src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
    cfg_ok = False
    cfg_detail: dict[str, Any] = {
        "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
        "reminder_tokens": list(REMINDER_TOKENS_S2),
        "timeout_seconds": TIMEOUT_SECONDS_S2,
    }
    try:
        with tempfile.TemporaryDirectory(prefix="v51-rt-check-") as td:
            rt = _prepare_stage2_runtime_bundle(Path(td), spec.profile_name)
            parsed = tomllib.loads((rt["runtime_dir"] / "config.toml").read_text(encoding="utf-8"))
            rb = parsed["features"]["rollout_budget"]
            cfg_detail["parsed_limit_tokens"] = rb["limit_tokens"]
            cfg_detail["parsed_reminder_tokens"] = rb["reminder_at_remaining_tokens"]
            cfg_ok = (
                rb["limit_tokens"] == ROLLOUT_LIMIT_TOKENS_S2
                and rb["reminder_at_remaining_tokens"] == REMINDER_TOKENS_S2
                and rt["seccomp_path"].is_file()
                and rt["haproxy_cfg_path"].is_file()
            )
    except Exception as exc:
        cfg_detail["error"] = f"{type(exc).__name__}: {exc}"
        blocking.append(f"runtime_templates:{type(exc).__name__}")
    checks["runtime_templates"] = {"ok": cfg_ok, "source": str(src_runtime), **cfg_detail}
    if not cfg_ok and "runtime_templates" not in " ".join(blocking):
        blocking.append("runtime_templates:invalid_config")

    # 2. Docker & Compose availability
    docker_ok = False
    docker_info: dict[str, Any] = {}
    try:
        dc = subprocess.run(["docker", "compose", "version"], capture_output=True, text=True, check=False, timeout=10)
        docker_ok = dc.returncode == 0
        docker_info["compose_version"] = (dc.stdout or dc.stderr).strip()
    except Exception as exc:
        docker_info["error"] = f"{type(exc).__name__}: {exc}"
    checks["docker_compose"] = {"ok": docker_ok, **docker_info}
    if not docker_ok:
        blocking.append("docker_compose:unavailable")

    # 3. Local Docker images (pull_policy: never)
    images_check: dict[str, Any] = {}
    for label, img in (("agent_image", AGENT_IMAGE), ("proxy_image", PROXY_IMAGE)):
        present = False
        if docker_ok:
            try:
                cp = subprocess.run(
                    ["docker", "image", "inspect", img],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                present = cp.returncode == 0
            except Exception:
                present = False
        images_check[label] = {"image": img, "present": present}
        if not present:
            blocking.append(f"missing_image:{img}")
    checks["docker_images"] = {"ok": all(v["present"] for v in images_check.values()), **images_check}

    # 4. Credential file existence and readability (never read or print secret contents)
    secret_path = resolve_secret_file(spec)
    secret_exists = secret_path.is_file()
    secret_readable = False
    secret_nonempty = False
    if secret_exists:
        try:
            secret_nonempty = secret_path.stat().st_size > 0
            with secret_path.open("rb") as fh:
                fh.read(1)
            secret_readable = True
        except OSError:
            secret_readable = False
    cred_ok = secret_exists and secret_readable and secret_nonempty
    checks["credentials"] = {
        "ok": cred_ok,
        "path": str(secret_path),
        "exists": secret_exists,
        "readable": secret_readable,
        "nonempty": secret_nonempty,
    }
    if not cred_ok:
        blocking.append(f"credentials:unready:{secret_path}")

    return {
        "schema": "v51-stage2-runtime-check-v1",
        "checked_at": now_utc(),
        "model_profile": spec.profile_name,
        "ready_for_live_dispatch": len(blocking) == 0,
        "live_model_requests_made": 0,
        "container_probe_executed": False,
        "blocking_issues": blocking,
        "checks": checks,
    }


def _empty_usage(source: str = "none") -> dict[str, Any]:
    return {
        "input_tokens": None,
        "cached_input_tokens": None,
        "uncached_input_tokens": None,
        "output_tokens": None,
        "usage_status": "MISSING",
        "usage_source": source,
    }


def _classify_usage(
    inp: int | None,
    cached: int | None,
    uncached: int | None,
    out: int | None,
    *,
    source: str,
    turn_count: int | None = None,
) -> dict[str, Any]:
    if inp is not None and cached is not None and uncached is None:
        uncached = inp - cached
    present = [v for v in (inp, cached, uncached, out) if v is not None]
    if inp is not None and out is not None:
        status = "COMPLETE"
    elif present:
        status = "PARTIAL"
    else:
        status = "MISSING"
    rec: dict[str, Any] = {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "uncached_input_tokens": uncached,
        "output_tokens": out,
        "usage_status": status,
        "usage_source": source,
    }
    if turn_count is not None:
        rec["turn_count"] = turn_count
    return rec


def parse_agent_jsonl_usage(agent_jsonl_path: Path) -> dict[str, Any]:
    """Parse token usage from Codex `agent.jsonl` `turn.completed` events without double counting.

    - Preserves `None` for any field missing in any `turn.completed` event (never fills 0).
    - `cached_input_tokens` is a subset of `input_tokens`; `uncached_input_tokens = input - cached`.
    """
    if not agent_jsonl_path.is_file():
        return _empty_usage("none")

    seen_turn_ids: set[str] = set()
    turns: list[dict[str, Any]] = []
    try:
        text = agent_jsonl_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return _empty_usage("none")

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("type") != "turn.completed":
            continue
        turn_id = ev.get("turn_id") or ev.get("id")
        if isinstance(turn_id, str) and turn_id:
            if turn_id in seen_turn_ids:
                continue
            seen_turn_ids.add(turn_id)
        usage = ev.get("usage")
        if isinstance(usage, dict):
            turns.append(usage)

    if not turns:
        return _empty_usage("none")

    def _sum_field(key: str) -> int | None:
        total = 0
        for u in turns:
            val = u.get(key)
            if not _is_strict_int(val):
                return None
            total += val
        return total

    inp = _sum_field("input_tokens")
    cached = _sum_field("cached_input_tokens")
    out = _sum_field("output_tokens")
    uncached = (inp - cached) if (inp is not None and cached is not None) else _sum_field("uncached_input_tokens")
    return _classify_usage(inp, cached, uncached, out, source="agent.jsonl", turn_count=len(turns))


def _read_usage_or_none(usage_path: Path, agent_jsonl_path: Path | None = None) -> dict[str, Any]:
    """Read `output/token-usage.json` if present, else fall back to `agent.jsonl` `turn.completed`."""
    if usage_path.is_file():
        try:
            doc = read_json(usage_path)
            if isinstance(doc, dict):
                inp = doc.get("input_tokens") if _is_strict_int(doc.get("input_tokens")) else None
                cached = doc.get("cached_input_tokens") if _is_strict_int(doc.get("cached_input_tokens")) else None
                out = doc.get("output_tokens") if _is_strict_int(doc.get("output_tokens")) else None
                raw_uncached = doc.get("uncached_input_tokens")
                uncached = (
                    (inp - cached)
                    if (inp is not None and cached is not None)
                    else (raw_uncached if _is_strict_int(raw_uncached) else None)
                )
                return _classify_usage(inp, cached, uncached, out, source="token-usage.json")
        except Exception:
            pass
    if agent_jsonl_path is not None:
        return parse_agent_jsonl_usage(agent_jsonl_path)
    return _empty_usage("none")


def _normalize_usage(raw_usage: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_usage, dict):
        return _empty_usage("none")
    inp = raw_usage.get("input_tokens") if _is_strict_int(raw_usage.get("input_tokens")) else None
    cached = raw_usage.get("cached_input_tokens") if _is_strict_int(raw_usage.get("cached_input_tokens")) else None
    out = raw_usage.get("output_tokens") if _is_strict_int(raw_usage.get("output_tokens")) else None
    raw_uncached = raw_usage.get("uncached_input_tokens")
    uncached = (
        (inp - cached)
        if (inp is not None and cached is not None)
        else (raw_uncached if _is_strict_int(raw_uncached) else None)
    )
    src = str(raw_usage.get("usage_source") or ("executor" if any(v is not None for v in (inp, cached, uncached, out)) else "none"))
    tc = raw_usage.get("turn_count") if _is_strict_int(raw_usage.get("turn_count")) else None
    return _classify_usage(inp, cached, uncached, out, source=src, turn_count=tc)


def preflight_paired_run(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    max_runs: int,
    max_parallel: int = 1,
    slot_base: int = 10,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    require_credentials: bool = False,
    allow_partial_budget: bool = False,
) -> dict[str, Any]:
    """Fail-closed preflight validating plan, pilot IDs, prompts, parity, T9d binding, budget, slots, and credentials."""
    if not _is_strict_int(max_runs) or max_runs <= 0:
        raise ValueError(f"max_runs must be a positive integer, got {max_runs!r}")
    _validate_slot_range(slot_base, max_parallel)

    if not plan_path.is_file():
        raise FileNotFoundError(f"Missing paired-plan.json: {plan_path}")
    if not pilot_ids_path.is_file():
        raise FileNotFoundError(f"Missing pilot-ids.json: {pilot_ids_path}")

    actual_plan_sha = sha256_file(plan_path)
    if expected_plan_sha256 and actual_plan_sha != expected_plan_sha256:
        raise RuntimeError(
            f"paired-plan.json SHA-256 mismatch: expected {expected_plan_sha256}, got {actual_plan_sha}"
        )

    actual_pilot_sha = sha256_file(pilot_ids_path)
    if expected_pilot_ids_sha256 and actual_pilot_sha != expected_pilot_ids_sha256:
        raise RuntimeError(
            f"pilot-ids.json SHA-256 mismatch: expected {expected_pilot_ids_sha256}, got {actual_pilot_sha}"
        )

    spec = resolve_model_profile(model_profile)
    plan = read_json(plan_path)
    if plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(
            f"Model profile mismatch: plan has {plan.get('model_profile')!r}, requested {spec.profile_name!r}"
        )

    plan_schema = str(plan.get("schema") or "v51-stage2-paired-plan-v1")
    evidence_mode = str(plan.get("evidence_mode") or (EVIDENCE_MODE_LEGACY if plan_schema == "v51-stage2-paired-plan-v1" else ""))
    if plan_schema == "v51-stage2-paired-plan-v1":
        if evidence_mode != EVIDENCE_MODE_LEGACY:
            raise RuntimeError(f"Schema/mode mismatch: {plan_schema} cannot use evidence_mode={evidence_mode!r}")
        active_arms = SUPPORTED_PAIRED_ARMS
    elif plan_schema == "v51-stage2-paired-plan-v2":
        if evidence_mode != EVIDENCE_MODE_LOCATIONS_RELATIONS:
            raise RuntimeError(f"Schema/mode mismatch: {plan_schema} requires {EVIDENCE_MODE_LOCATIONS_RELATIONS!r}, got {evidence_mode!r}")
        active_arms = SUPPORTED_PAIRED_ARMS
    elif plan_schema == FIVE_ARM_PLAN_SCHEMA:
        if evidence_mode != EVIDENCE_MODE_FIVE_ARM_Q0:
            raise RuntimeError(f"Schema/mode mismatch: {plan_schema} requires {EVIDENCE_MODE_FIVE_ARM_Q0!r}, got {evidence_mode!r}")
        if tuple(plan.get("arms") or ()) != FIVE_PAIRED_ARMS:
            raise RuntimeError(f"Five-arm plan arms mismatch: expected {list(FIVE_PAIRED_ARMS)}, got {plan.get('arms')}")
        if plan.get("selection_mode") not in ("fixed_common", "c2_policy"):
            raise RuntimeError(f"Invalid selection_mode in five-arm plan: {plan.get('selection_mode')!r}")
        t9d_p = Path(str(plan.get("t9d_audit_path") or ""))
        if not t9d_p.is_file():
            raise FileNotFoundError(f"Missing bound T9d delivery audit report: {t9d_p}")
        if sha256_file(t9d_p) != plan.get("t9d_audit_sha256"):
            raise RuntimeError("T9d delivery audit report SHA-256 mismatch")
        t9d_doc = read_json(t9d_p)
        if t9d_doc.get("passed") is not True or int(t9d_doc.get("failed_configs") or 0) != 0:
            raise RuntimeError("Bound T9d delivery audit report did not pass")
        if str(t9d_doc.get("arms_text_sha256") or "") != str(plan.get("arms_text_sha256") or ""):
            raise RuntimeError("Bound arms_text_sha256 mismatch with T9d delivery audit report")
        active_arms = FIVE_PAIRED_ARMS
    else:
        raise RuntimeError(f"Unsupported paired-plan schema: {plan_schema!r}")

    pilot_ids = read_json(pilot_ids_path)
    if not isinstance(pilot_ids, list) or not pilot_ids or any(not isinstance(x, str) or not x for x in pilot_ids):
        raise ValueError("pilot-ids.json must be a non-empty JSON list of non-empty task ID strings")
    if len(pilot_ids) != len(set(pilot_ids)):
        raise ValueError("Duplicate task IDs detected in pilot-ids.json")

    planned_arm_runs = len(pilot_ids) * len(active_arms)
    if plan_schema != FIVE_ARM_PLAN_SCHEMA and planned_arm_runs > max_runs:
        raise RuntimeError(
            f"Budget cap exceeded: {len(pilot_ids)} tasks x {len(active_arms)} arms = {planned_arm_runs} runs > max_runs={max_runs}"
        )

    if require_credentials:
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file for {spec.profile_name}: {secret}")

    raw_items = plan.get("items") or []
    items_by_tid: dict[str, dict[str, Any]] = {}
    for it in raw_items:
        tid = it.get("task_id")
        if not isinstance(tid, str) or not tid:
            raise RuntimeError(f"Invalid task_id in plan: {tid!r}")
        if tid in items_by_tid:
            raise ValueError(f"Duplicate task_id {tid!r} detected in {plan_path}")
        items_by_tid[tid] = it

    materials_dir = plan_path.parent
    validated_items: list[dict[str, Any]] = []
    planned_unique_physical_runs = 0

    for tid in pilot_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Pilot task_id {tid!r} not found in {plan_path}")
        it = items_by_tid[tid]
        if sorted(it.get("arm_execution_order") or []) != sorted(active_arms):
            raise RuntimeError(f"Invalid arm_execution_order for {tid}: {it.get('arm_execution_order')}")

        if plan_schema == "v51-stage2-paired-plan-v1":
            l_sha = it.get("l_rendered_source_sha256")
            s_sha = it.get("s_rendered_source_sha256")
            if l_sha is not None or s_sha is not None:
                if not l_sha or l_sha != s_sha:
                    raise RuntimeError(f"L/S rendered source SHA-256 mismatch for {tid}: L={l_sha} vs S={s_sha}")
        elif plan_schema == "v51-stage2-paired-plan-v2":
            audit_res = audit_v2_task_prompts(
                item=it,
                materials_dir=materials_dir,
                model_profile=spec.profile_name,
            )
            if not audit_res["ok"]:
                raise RuntimeError(
                    f"v2 locations-relations-v1 preflight failed for {tid}: " + "; ".join(audit_res["errors"][:5])
                )
        else:
            dset = str(it.get("dataset") or "")
            if dset not in ALLOWED_TRAIN_DATASETS:
                raise RuntimeError(f"Illegal dataset partition {dset!r} for {tid}; training partitions only")
            p0_bytes = json.dumps(list(it.get("canonical_p0") or []), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if it.get("p0_sha256") and hashlib.sha256(p0_bytes).hexdigest() != it["p0_sha256"]:
                raise RuntimeError(f"p0_sha256 mismatch for {tid}")
            vres = verify_assembled_five_arm_prompts(item=it, materials_dir=materials_dir)
            if not vres["ok"]:
                raise RuntimeError(
                    f"v5.1.5 five-arm preflight failed for {tid}: " + "; ".join(vres["errors"][:5])
                )

        ws = Path(it["stage1_task_dir"]) / "workspace"
        if not ws.is_dir():
            raise FileNotFoundError(f"Missing base workspace for {tid}: {ws}")

        task_md = Path(it["stage1_task_dir"]) / "experiment-inputs/task.md"
        if it.get("task_md_sha256") and task_md.is_file():
            actual_tmd_sha = sha256_file(task_md)
            if actual_tmd_sha != it["task_md_sha256"]:
                raise RuntimeError(
                    f"task.md SHA-256 mismatch for {tid}: expected {it['task_md_sha256']}, got {actual_tmd_sha}"
                )

        prompt_paths: dict[str, Path] = {}
        uniq_shas: set[str] = set()
        for arm in active_arms:
            pf = materials_dir / f"arm_{arm_fs_name(arm)}" / "tasks" / tid / "prompt.txt"
            if not pf.is_file():
                raise FileNotFoundError(f"Missing prompt file for ({tid}, {arm}): {pf}")
            actual_p_sha = sha256_file(pf)
            expected_p_sha = (it.get("prompt_sha256_by_arm") or {}).get(arm)
            if actual_p_sha != expected_p_sha:
                raise RuntimeError(
                    f"Prompt SHA-256 tamper detected for ({tid}, {arm}): expected {expected_p_sha}, got {actual_p_sha}"
                )
            prompt_paths[arm] = pf
            uniq_shas.add(actual_p_sha)

        planned_unique_physical_runs += len(uniq_shas)
        validated_items.append({**it, "_prompt_paths": prompt_paths, "_workspace": ws})

    if plan_schema == FIVE_ARM_PLAN_SCHEMA and (not allow_partial_budget) and planned_unique_physical_runs > max_runs:
        raise RuntimeError(
            f"Budget cap exceeded: {len(pilot_ids)} tasks have {planned_unique_physical_runs} unique physical runs "
            f"({planned_arm_runs} logical arm runs) > max_runs={max_runs}"
        )

    return {
        "status": "PREFLIGHT_PASS",
        "plan_schema": plan_schema,
        "evidence_mode": evidence_mode,
        "arms": list(active_arms),
        "plan_sha256": actual_plan_sha,
        "pilot_ids_sha256": actual_pilot_sha,
        "model_profile": spec.profile_name,
        "pilot_task_count": len(validated_items),
        "planned_arm_runs": planned_arm_runs,
        "planned_unique_physical_runs": planned_unique_physical_runs,
        "max_runs": max_runs,
        "items": validated_items,
    }


def _default_container_arm_executor(job: dict[str, Any]) -> dict[str, Any]:
    """Execute one isolated Stage-2 arm inside a fresh read-only Codex Docker container."""
    tid = job["task_id"]
    arm = job["arm"]
    spec = resolve_model_profile(job["model_profile"])
    run_dir = Path(job["arm_run_dir"])
    ws_dst = run_dir / "workspace"
    out_dir = run_dir / "output"
    scratch_dir = run_dir / "scratch"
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
    dst_task_md = inp_dir / "task.md"
    if dst_task_md.exists() or dst_task_md.is_symlink():
        dst_task_md.unlink()
    shutil.copy2(Path(job["stage1_task_dir"]) / "experiment-inputs/task.md", dst_task_md)
    _make_read_only_files(inp_dir)

    rt = job["runtime_bundle"]
    slot = int(job["slot"])
    proj = f"v51-s2-{arm_fs_name(arm).lower()}-{tid.replace('_', '-').lower()[:36]}-s{slot}"
    compose_doc = build_stage2_compose_doc(
        project_name=proj,
        task_id=tid,
        model_profile=spec.profile_name,
        workspace_dir=ws_dst,
        task_input_dir=inp_dir,
        output_dir=out_dir,
        scratch_dir=scratch_dir,
        runtime_bundle=rt,
        slot=slot,
        include_secret=True,
    )
    subnet_cidr = compose_doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"]
    uplink_cidr = compose_doc["networks"]["baseline-detect-uplink"]["ipam"]["config"][0]["subnet"]
    active_nets = detect_active_docker_subnets()
    if subnet_cidr in active_nets or uplink_cidr in active_nets:
        _reclaim_dead_slot_resources(slot)
        active_nets = detect_active_docker_subnets()
    try:
        assert_subnet_available(subnet_cidr, active_subnets=active_nets)
        assert_subnet_available(uplink_cidr, active_subnets=active_nets)
    except Exception as exc:
        return {
            "returncode": -1,
            "raw_response": "",
            "failure_reason": f"pre_dispatch_subnet_collision:{type(exc).__name__}:{exc}",
            "cleanup_error": None,
            "agent_dispatched": False,
            "pre_dispatch_error": True,
            "slot_poisoned": True,
            "started_at": now_utc(),
            "finished_at": now_utc(),
            "elapsed_seconds": 0.0,
            "usage": _empty_usage("none"),
        }

    compose_f = run_dir / "compose.run.yaml"
    compose_f.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")

    catalog_parent = str(Path(spec.catalog_relpath).parent)
    cmd_str = (
        "set -eu; "
        "export CODEX_HOME=/run/sdd-home/.codex-run; "
        f"mkdir -p \"$CODEX_HOME/{catalog_parent}\"; "
        "cp /run/sdd-home/.codex/config.toml \"$CODEX_HOME/config.toml\"; "
        f"cp /run/sdd-home/.codex/{spec.config_filename} \"$CODEX_HOME/{spec.config_filename}\"; "
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} \"$CODEX_HOME/{spec.catalog_relpath}\"; "
        f"exec timeout --foreground --signal=TERM --kill-after=30s {TIMEOUT_SECONDS_S2}s "
        f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} "
        "--ephemeral --json --add-dir /scratch --output-last-message /output/final-response.txt "
        "-c 'shell_environment_policy.set.BASH_ENV=\"/run/native-shell-env.sh\"' "
        "--color never -C /workspace -"
    )
    prompt_bytes = Path(job["prompt_path"]).read_bytes()
    t0 = time.monotonic()
    started = now_utc()
    rc = -1
    err_reason: str | None = None
    cleanup_error: str | None = None
    agent_dispatched = False
    pre_dispatch_error = False
    slot_poisoned = False
    try:
        # Phase 1: Start sidecar proxy BEFORE dispatching agent (zero model API calls in this phase).
        proxy_up_err: Exception | None = None
        for attempt in range(2):
            try:
                subprocess.run(
                    ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "up", "-d", "baseline-detect-proxy"],
                    check=True,
                    capture_output=True,
                    timeout=180,
                )
                proxy_up_err = None
                break
            except Exception as exc:
                proxy_up_err = exc
                if attempt == 0:
                    _hard_teardown_compose_project(compose_f=compose_f, project_name=proj)
                    _reclaim_dead_slot_resources(slot)
                    time.sleep(2.0)

        if proxy_up_err is not None:
            pre_dispatch_error = True
            if isinstance(proxy_up_err, subprocess.TimeoutExpired):
                err_reason = "pre_dispatch_proxy_up_timeout_180s"
            else:
                err_reason = f"pre_dispatch_proxy_up_error:{type(proxy_up_err).__name__}:{proxy_up_err}"
        else:
            # Phase 2: Dispatch isolated Stage-2 agent container.
            agent_dispatched = True
            cp = subprocess.run(
                [
                    "docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect",
                    "run", "--rm", "--name", f"{proj}-agent-1", "-T", "baseline-detect-agent", "/bin/sh", "-c", cmd_str,
                ],
                input=prompt_bytes,
                capture_output=True,
                timeout=TIMEOUT_SECONDS_S2 + 90,
            )
            rc = cp.returncode
            (out_dir / "agent.jsonl").write_bytes(cp.stdout)
            (out_dir / "agent.stderr.log").write_bytes(cp.stderr)
            if rc == 124:
                err_reason = f"timeout_{TIMEOUT_SECONDS_S2}s"
            elif rc != 0:
                err_reason = f"container_exit_{rc}"
    except subprocess.TimeoutExpired:
        err_reason = f"host_timeout_{TIMEOUT_SECONDS_S2 + 90}s"
    except Exception as exc:
        err_reason = f"runtime_exception:{type(exc).__name__}:{exc}"
    finally:
        cleanup_error = _hard_teardown_compose_project(compose_f=compose_f, project_name=proj)
        if cleanup_error is not None:
            post_nets = detect_active_docker_subnets()
            if subnet_cidr in post_nets or uplink_cidr in post_nets:
                _reclaim_dead_slot_resources(slot)
                post_nets = detect_active_docker_subnets()
            slot_poisoned = (subnet_cidr in post_nets or uplink_cidr in post_nets)

    final_resp_f = out_dir / "final-response.txt"
    agent_jsonl_f = out_dir / "agent.jsonl"
    raw_text = ""
    if final_resp_f.is_file():
        raw_text = final_resp_f.read_text(encoding="utf-8", errors="replace")
    elif agent_jsonl_f.is_file():
        raw_text = extract_last_agent_message_from_jsonl(
            agent_jsonl_f.read_text(encoding="utf-8", errors="replace")
        ) or ""

    return {
        "returncode": rc,
        "raw_response": raw_text,
        "failure_reason": err_reason,
        "cleanup_error": cleanup_error,
        "agent_dispatched": agent_dispatched,
        "pre_dispatch_error": pre_dispatch_error,
        "slot_poisoned": slot_poisoned,
        "started_at": started,
        "finished_at": now_utc(),
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        "usage": _read_usage_or_none(out_dir / "token-usage.json", agent_jsonl_f),
    }


def _build_arm_fingerprint(
    *,
    pre: dict[str, Any],
    item: dict[str, Any],
    arm: str,
) -> dict[str, Any]:
    p0_bytes = json.dumps(list(item["canonical_p0"]), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {
        "schema": pre["plan_schema"],
        "evidence_mode": pre["evidence_mode"],
        "task_id": item["task_id"],
        "arm": arm,
        "model_profile": pre["model_profile"],
        "plan_sha256": pre["plan_sha256"],
        "pilot_ids_sha256": pre["pilot_ids_sha256"],
        "p0_sha256": hashlib.sha256(p0_bytes).hexdigest(),
        "prompt_sha256": item["prompt_sha256_by_arm"][arm],
        "base_sha": item.get("base_sha"),
        "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
        "timeout_seconds": TIMEOUT_SECONDS_S2,
    }


def _build_physical_exec_key(
    *,
    pre: dict[str, Any],
    item: dict[str, Any],
    arm: str,
) -> tuple[str, dict[str, Any]]:
    """Deterministic physical execution key shared ONLY by identical `(model, task, config, full_prompt_sha256)`."""
    p0_bytes = json.dumps(list(item["canonical_p0"]), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    phys_fp = {
        "schema": pre["plan_schema"],
        "evidence_mode": pre["evidence_mode"],
        "model_profile": pre["model_profile"],
        "task_id": item["task_id"],
        "base_sha": item.get("base_sha"),
        "p0_sha256": hashlib.sha256(p0_bytes).hexdigest(),
        "prompt_sha256": item["prompt_sha256_by_arm"][arm],
        "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
        "timeout_seconds": TIMEOUT_SECONDS_S2,
    }
    raw = json.dumps(phys_fp, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:24], phys_fp


def execute_paired_stage2(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    output_dir: Path,
    max_runs: int = 144,
    max_parallel: int = 1,
    slot_base: int = 10,
    authorize_live: bool = False,
    expected_plan_sha256: str | None = None,
    expected_pilot_ids_sha256: str | None = None,
    executor_fn: ArmExecutorFn | None = None,
    allow_partial_budget: bool = False,
) -> dict[str, Any]:
    """Run (or preflight-only) Stage-2 paired verification (`3-arm` or `5-arm`) with atomic ledger resume & dedup."""
    pre = preflight_paired_run(
        plan_path=plan_path,
        pilot_ids_path=pilot_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        max_parallel=max_parallel,
        slot_base=slot_base,
        expected_plan_sha256=expected_plan_sha256,
        expected_pilot_ids_sha256=expected_pilot_ids_sha256,
        require_credentials=(authorize_live and executor_fn is None),
        allow_partial_budget=allow_partial_budget,
    )
    if not authorize_live:
        return {
            **{k: v for k, v in pre.items() if k != "items"},
            "dispatched_arm_runs": 0,
            "dispatched_unique_physical_runs": 0,
            "note": "Preflight passed. Pass --authorize-live-models to dispatch Stage-2 runs.",
        }

    is_five_arm = (pre["plan_schema"] == FIVE_ARM_PLAN_SCHEMA)

    with _acquire_runner_lock(output_dir):
        ledger_dir = output_dir / "ledger"
        ledger_dir.mkdir(parents=True, exist_ok=True)
        runtime_bundle = (
            _prepare_stage2_runtime_bundle(output_dir / "runtime-bundle", model_profile)
            if executor_fn is None
            else {}
        )
        run_fn = executor_fn or _default_container_arm_executor

        slots: queue.Queue[int] = queue.Queue()
        live_slot_count = max(1, max_parallel)
        for s in range(live_slot_count):
            slots.put(slot_base + s)

        budget_lock = threading.Lock()
        infra_abort_reason: str | None = None
        # Count ALL existing physical executions in ledger_dir (completed, dispatched, pending) toward cumulative max_runs!
        existing_phys_keys: set[str] = {
            p.stem[len("phys_") :] for p in ledger_dir.glob("phys_*.json") if p.is_file()
        }
        cumulative_phys_used = len(existing_phys_keys)
        in_flight_phys_events: dict[str, threading.Event] = {}

        def _acquire_healthy_slot() -> int:
            while True:
                with budget_lock:
                    if infra_abort_reason is not None:
                        raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")
                    if live_slot_count <= 0:
                        raise RuntimeError("All Stage-2 Docker subnet slots were quarantined due to leaked networks.")
                try:
                    return slots.get(timeout=0.5)
                except queue.Empty:
                    continue

        def _release_or_quarantine_slot(slot: int, *, poisoned: bool) -> None:
            nonlocal live_slot_count, infra_abort_reason
            if not poisoned:
                slots.put(slot)
                return
            with budget_lock:
                live_slot_count = max(0, live_slot_count - 1)
                if live_slot_count <= 0 and infra_abort_reason is None:
                    infra_abort_reason = f"all_slots_poisoned_last_slot_{slot}"

        dispatched_count = 0
        reused_count = 0
        dedup_alias_reused_count = 0
        skipped_budget_count = 0
        pending_reconciliation: list[dict[str, str]] = []
        results_by_tid: dict[str, dict[str, Any]] = {}

        def _run_five_arm_task(item: dict[str, Any]) -> tuple[str, dict[str, Any], int, int, int, int, list[dict[str, str]]]:
            nonlocal cumulative_phys_used, infra_abort_reason
            tid = item["task_id"]
            ws = item["_workspace"]
            p0 = list(item["canonical_p0"])
            arms_out: dict[str, Any] = {}
            loc_disp = 0
            loc_reused = 0
            loc_alias_reused = 0
            loc_skipped_budget = 0
            loc_pending: list[dict[str, str]] = []

            for arm in item["arm_execution_order"]:
                fp = _build_arm_fingerprint(pre=pre, item=item, arm=arm)
                phys_key, phys_fp = _build_physical_exec_key(pre=pre, item=item, arm=arm)
                phys_f = ledger_dir / f"phys_{phys_key}.json"
                log_f = ledger_dir / f"{pre['model_profile']}__{tid}__{arm_fs_name(arm)}.json"

                # Check existing logical ledger fingerprint if present
                if log_f.is_file():
                    ex_log = read_json(log_f)
                    if ex_log.get("fingerprint") != fp:
                        raise RuntimeError(
                            f"Logical ledger fingerprint mismatch for ({tid}, {arm}): refusing modified-input resume."
                        )

                # Thread-safe physical ledger check & cumulative budget reservation!
                need_execute = False
                wait_ev: threading.Event | None = None
                budget_exceeded = False
                existing_phys: dict[str, Any] | None = None

                with budget_lock:
                    if phys_f.is_file():
                        existing_phys = read_json(phys_f)
                        if existing_phys.get("physical_fingerprint") != phys_fp:
                            raise RuntimeError(
                                f"Physical ledger fingerprint mismatch for ({tid}, {arm}, phys={phys_key})."
                            )
                        pst = existing_phys.get("status")
                        if pst == "DISPATCHED":
                            if phys_key in in_flight_phys_events:
                                wait_ev = in_flight_phys_events[phys_key]
                            else:
                                # Crashed mid-flight in a prior run -> promote to PENDING_RECONCILIATION; ALL aliases wait!
                                existing_phys = {
                                    **existing_phys,
                                    "status": "PENDING_RECONCILIATION",
                                    "reconciled_at": now_utc(),
                                    "p1": list(p0),
                                    "fallback_to_p0": True,
                                    "failure_reason": "pending_reconciliation_interrupted_dispatch",
                                }
                                _atomic_write_json(phys_f, existing_phys)
                    else:
                        if infra_abort_reason is not None:
                            raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")
                        if cumulative_phys_used >= max_runs:
                            budget_exceeded = True
                        else:
                            cumulative_phys_used += 1
                            existing_phys_keys.add(phys_key)
                            dispatched_phys = {
                                "status": "DISPATCHED",
                                "physical_key": phys_key,
                                "physical_fingerprint": phys_fp,
                                "source_arm": arm,
                                "task_id": tid,
                                "model_profile": pre["model_profile"],
                                "dispatched_at": now_utc(),
                            }
                            _atomic_write_json(phys_f, dispatched_phys)
                            in_flight_phys_events[phys_key] = threading.Event()
                            need_execute = True

                if wait_ev is not None:
                    wait_ev.wait()
                    if not phys_f.is_file():
                        raise RuntimeError(
                            f"Physical execution rolled back before dispatch for ({tid}, {arm}): {infra_abort_reason}"
                        )
                    existing_phys = read_json(phys_f)

                if budget_exceeded:
                    skip_rec = {
                        "status": "SKIPPED_BUDGET_CAP",
                        "fingerprint": fp,
                        "physical_key": phys_key,
                        "source_arm": None,
                        "reused_from_physical_key": None,
                        "dispatched_physically": False,
                        "p1": list(p0),
                        "fallback_to_p0": True,
                        "failure_reason": "budget_cap_reached",
                    }
                    arms_out[arm] = skip_rec
                    loc_skipped_budget += 1
                    continue

                if not need_execute:
                    assert existing_phys is not None
                    pst = existing_phys.get("status")
                    src_arm = str(existing_phys.get("source_arm") or arm)
                    if pst == "PENDING_RECONCILIATION":
                        pend_log = {
                            **existing_phys,
                            "status": "PENDING_RECONCILIATION",
                            "fingerprint": fp,
                            "arm": arm,
                            "physical_key": phys_key,
                            "source_arm": src_arm,
                            "reused_from_physical_key": (phys_key if src_arm != arm else None),
                            "dispatched_physically": False,
                        }
                        _atomic_write_json(log_f, pend_log)
                        arms_out[arm] = pend_log
                        loc_pending.append({"task_id": tid, "arm": arm, "physical_key": phys_key, "source_arm": src_arm})
                        continue
                    if pst != "COMPLETED":
                        raise RuntimeError(f"Unexpected physical ledger status {pst!r} for ({tid}, {arm}, phys={phys_key})")
                    reused_log = {
                        **existing_phys,
                        "status": "COMPLETED",
                        "fingerprint": fp,
                        "arm": arm,
                        "physical_key": phys_key,
                        "source_arm": src_arm,
                        "reused_from_physical_key": (phys_key if src_arm != arm else None),
                        "dispatched_physically": False,
                    }
                    _atomic_write_json(log_f, reused_log)
                    arms_out[arm] = reused_log
                    if src_arm != arm:
                        loc_alias_reused += 1
                    else:
                        loc_reused += 1
                    continue

                # Execute unique physical run!
                try:
                    slot = _acquire_healthy_slot()
                except Exception:
                    with budget_lock:
                        with contextlib.suppress(OSError):
                            phys_f.unlink()
                        existing_phys_keys.discard(phys_key)
                        cumulative_phys_used = max(0, cumulative_phys_used - 1)
                        ev = in_flight_phys_events.pop(phys_key, None)
                        if ev is not None:
                            ev.set()
                    raise

                slot_poisoned = False
                try:
                    raw_res = run_fn({
                        "task_id": tid,
                        "arm": arm,
                        "physical_key": phys_key,
                        "model_profile": model_profile,
                        "prompt_path": str(item["_prompt_paths"][arm]),
                        "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                        "base_workspace": str(ws),
                        "stage1_task_dir": item["stage1_task_dir"],
                        "arm_run_dir": str(output_dir / "runs" / tid / f"arm_{arm_fs_name(arm)}"),
                        "runtime_bundle": runtime_bundle,
                        "slot": slot,
                    })
                    slot_poisoned = bool(raw_res.get("slot_poisoned", False))
                except Exception as exc:
                    raw_res = {
                        "returncode": -1,
                        "raw_response": "",
                        "failure_reason": f"executor_exception:{type(exc).__name__}:{exc}",
                        "cleanup_error": None,
                        "started_at": now_utc(),
                        "finished_at": now_utc(),
                        "elapsed_seconds": None,
                        "usage": None,
                    }
                finally:
                    _release_or_quarantine_slot(slot, poisoned=slot_poisoned)

                if raw_res.get("pre_dispatch_error"):
                    fail_msg = str(raw_res.get("failure_reason") or "pre_dispatch_infra_error")
                    with budget_lock:
                        if infra_abort_reason is None:
                            infra_abort_reason = f"{tid}:{arm}:{fail_msg}"
                        with contextlib.suppress(OSError):
                            phys_f.unlink()
                        existing_phys_keys.discard(phys_key)
                        cumulative_phys_used = max(0, cumulative_phys_used - 1)
                        ev = in_flight_phys_events.pop(phys_key, None)
                        if ev is not None:
                            ev.set()
                    raise RuntimeError(
                        f"Pre-dispatch Docker infrastructure failure on ({tid}, {arm}) [0 model calls]: {fail_msg}"
                    )

                loc_disp += 1

                raw_txt = str(raw_res.get("raw_response") or "")
                exec_fail = raw_res.get("failure_reason")
                delta_doc: dict[str, Any] | None = None
                parse_err: str | None = None
                if not exec_fail:
                    delta_doc, parse_err = parse_stage2_delta(raw_txt)

                final_fail = exec_fail or parse_err
                merged = apply_stage2_delta(
                    repo_root=ws,
                    canonical_p0=p0,
                    delta=(None if final_fail else delta_doc),
                )
                phys_done = {
                    "status": "COMPLETED",
                    "physical_key": phys_key,
                    "physical_fingerprint": phys_fp,
                    "source_arm": arm,
                    "p1": merged["p1"],
                    "fallback_to_p0": merged["fallback_to_p0"],
                    "valid_add": merged["valid_add"],
                    "valid_remove": merged["valid_remove"],
                    "dropped_invalid_add": merged["dropped_invalid_add"],
                    "conflict_canceled": merged["conflict_canceled"],
                    "failure_reason": final_fail,
                    "cleanup_error": raw_res.get("cleanup_error"),
                    "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                    "raw_output_sha256": hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(),
                    "notes": (delta_doc or {}).get("notes", ""),
                    "started_at": raw_res.get("started_at"),
                    "finished_at": raw_res.get("finished_at"),
                    "elapsed_seconds": raw_res.get("elapsed_seconds"),
                    "usage": _normalize_usage(raw_res.get("usage")),
                }
                _atomic_write_json(phys_f, phys_done)
                with budget_lock:
                    ev = in_flight_phys_events.pop(phys_key, None)
                    if ev is not None:
                        ev.set()

                log_done = {
                    **phys_done,
                    "fingerprint": fp,
                    "arm": arm,
                    "reused_from_physical_key": None,
                    "dispatched_physically": True,
                }
                _atomic_write_json(log_f, log_done)
                arms_out[arm] = log_done

            row = {
                "task_id": tid,
                "dataset": item["dataset"],
                "canonical_p0": p0,
                "arms": arms_out,
            }
            return tid, row, loc_disp, loc_reused, loc_alias_reused, loc_skipped_budget, loc_pending

        def run_single_task(item: dict[str, Any]) -> tuple[str, dict[str, Any], int, int, int, int, list[dict[str, str]]]:
            nonlocal infra_abort_reason
            if is_five_arm:
                return _run_five_arm_task(item)

            tid = item["task_id"]
            ws = item["_workspace"]
            p0 = list(item["canonical_p0"])
            arms_out: dict[str, Any] = {}
            loc_disp = 0
            loc_reused = 0
            loc_pending: list[dict[str, str]] = []

            for arm in item["arm_execution_order"]:
                ledger_f = ledger_dir / f"{tid}__{arm}.json"
                fp = _build_arm_fingerprint(pre=pre, item=item, arm=arm)

                if ledger_f.is_file():
                    existing = read_json(ledger_f)
                    if existing.get("fingerprint") != fp:
                        raise RuntimeError(
                            f"Ledger fingerprint mismatch for ({tid}, {arm}): refusing cross-protocol or "
                            f"modified-input resume (ledger={existing.get('fingerprint')}, current={fp})."
                        )
                    st = existing.get("status")
                    if st == "DISPATCHED":
                        reconcile_rec = {
                            **existing,
                            "status": "PENDING_RECONCILIATION",
                            "reconciled_at": now_utc(),
                            "p1": list(p0),
                            "fallback_to_p0": True,
                            "failure_reason": "pending_reconciliation_interrupted_dispatch",
                        }
                        _atomic_write_json(ledger_f, reconcile_rec)
                        arms_out[arm] = reconcile_rec
                        loc_pending.append({"task_id": tid, "arm": arm})
                        continue
                    if st == "PENDING_RECONCILIATION":
                        arms_out[arm] = existing
                        loc_pending.append({"task_id": tid, "arm": arm})
                        continue
                    if st != "COMPLETED":
                        raise RuntimeError(f"Unknown ledger status {st!r} for ({tid}, {arm})")
                    arms_out[arm] = existing
                    loc_reused += 1
                    continue

                with budget_lock:
                    if infra_abort_reason is not None:
                        raise RuntimeError(f"Aborted due to Stage-2 infrastructure fault: {infra_abort_reason}")
                dispatched_rec = {
                    "status": "DISPATCHED",
                    "fingerprint": fp,
                    "task_id": tid,
                    "arm": arm,
                    "dispatched_at": now_utc(),
                }
                _atomic_write_json(ledger_f, dispatched_rec)

                try:
                    slot = _acquire_healthy_slot()
                except Exception:
                    with contextlib.suppress(OSError):
                        ledger_f.unlink()
                    raise

                slot_poisoned = False
                try:
                    raw_res = run_fn({
                        "task_id": tid,
                        "arm": arm,
                        "model_profile": model_profile,
                        "prompt_path": str(item["_prompt_paths"][arm]),
                        "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                        "base_workspace": str(ws),
                        "stage1_task_dir": item["stage1_task_dir"],
                        "arm_run_dir": str(output_dir / "runs" / tid / f"arm_{arm}"),
                        "runtime_bundle": runtime_bundle,
                        "slot": slot,
                    })
                    slot_poisoned = bool(raw_res.get("slot_poisoned", False))
                except Exception as exc:
                    raw_res = {
                        "returncode": -1,
                        "raw_response": "",
                        "failure_reason": f"executor_exception:{type(exc).__name__}:{exc}",
                        "cleanup_error": None,
                        "started_at": dispatched_rec["dispatched_at"],
                        "finished_at": now_utc(),
                        "elapsed_seconds": None,
                        "usage": None,
                    }
                finally:
                    _release_or_quarantine_slot(slot, poisoned=slot_poisoned)

                if raw_res.get("pre_dispatch_error"):
                    fail_msg = str(raw_res.get("failure_reason") or "pre_dispatch_infra_error")
                    with budget_lock:
                        if infra_abort_reason is None:
                            infra_abort_reason = f"{tid}:{arm}:{fail_msg}"
                    with contextlib.suppress(OSError):
                        ledger_f.unlink()
                    raise RuntimeError(
                        f"Pre-dispatch Docker infrastructure failure on ({tid}, {arm}) [0 model calls]: {fail_msg}"
                    )

                loc_disp += 1

                raw_txt = str(raw_res.get("raw_response") or "")
                exec_fail = raw_res.get("failure_reason")
                delta_doc: dict[str, Any] | None = None
                parse_err: str | None = None
                if not exec_fail:
                    delta_doc, parse_err = parse_stage2_delta(raw_txt)

                final_fail = exec_fail or parse_err
                merged = apply_stage2_delta(
                    repo_root=ws,
                    canonical_p0=p0,
                    delta=(None if final_fail else delta_doc),
                )
                arm_rec = {
                    "status": "COMPLETED",
                    "fingerprint": fp,
                    "p1": merged["p1"],
                    "fallback_to_p0": merged["fallback_to_p0"],
                    "valid_add": merged["valid_add"],
                    "valid_remove": merged["valid_remove"],
                    "dropped_invalid_add": merged["dropped_invalid_add"],
                    "conflict_canceled": merged["conflict_canceled"],
                    "failure_reason": final_fail,
                    "cleanup_error": raw_res.get("cleanup_error"),
                    "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                    "raw_output_sha256": hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(),
                    "notes": (delta_doc or {}).get("notes", ""),
                    "started_at": raw_res.get("started_at"),
                    "finished_at": raw_res.get("finished_at"),
                    "elapsed_seconds": raw_res.get("elapsed_seconds"),
                    "usage": _normalize_usage(raw_res.get("usage")),
                }
                _atomic_write_json(ledger_f, arm_rec)
                arms_out[arm] = arm_rec

            row = {
                "task_id": tid,
                "dataset": item["dataset"],
                "canonical_p0": p0,
                "arms": arms_out,
            }
            return tid, row, loc_disp, loc_reused, 0, 0, loc_pending

        if max_parallel <= 1:
            for it in pre["items"]:
                tid, row, d_cnt, r_cnt, a_cnt, s_cnt, p_list = run_single_task(it)
                results_by_tid[tid] = row
                dispatched_count += d_cnt
                reused_count += r_cnt
                dedup_alias_reused_count += a_cnt
                skipped_budget_count += s_cnt
                pending_reconciliation.extend(p_list)
        else:
            with ThreadPoolExecutor(max_workers=max_parallel) as pool:
                futs = [pool.submit(run_single_task, it) for it in pre["items"]]
                for fut in as_completed(futs):
                    tid, row, d_cnt, r_cnt, a_cnt, s_cnt, p_list = fut.result()
                    results_by_tid[tid] = row
                    dispatched_count += d_cnt
                    reused_count += r_cnt
                    dedup_alias_reused_count += a_cnt
                    skipped_budget_count += s_cnt
                    pending_reconciliation.extend(p_list)

        runs_jsonl = output_dir / "paired-runs.jsonl"
        ordered_tids = [it["task_id"] for it in pre["items"]]
        with runs_jsonl.open("w", encoding="utf-8") as f_out:
            for tid in ordered_tids:
                f_out.write(json.dumps(results_by_tid[tid], ensure_ascii=False) + "\n")

        summary = {
            "schema": "v51-stage2-paired-run-completion-v1",
            "completed_at": now_utc(),
            "model_profile": pre["model_profile"],
            "plan_schema": pre["plan_schema"],
            "evidence_mode": pre["evidence_mode"],
            "arms": pre["arms"],
            "plan_sha256": pre["plan_sha256"],
            "pilot_ids_sha256": pre["pilot_ids_sha256"],
            "task_count": len(ordered_tids),
            "logical_arm_results": len(ordered_tids) * len(pre["arms"]),
            "dispatched_arm_runs": dispatched_count,
            "dispatched_unique_physical_runs": dispatched_count,
            "reused_ledger_arm_runs": reused_count,
            "dedup_alias_reused_arm_runs": dedup_alias_reused_count,
            "skipped_budget_cap_arm_runs": skipped_budget_count,
            "cumulative_physical_runs_used": cumulative_phys_used,
            "pending_reconciliation_count": len(pending_reconciliation),
            "pending_reconciliation_arms": pending_reconciliation,
            "paired_runs_jsonl": str(runs_jsonl),
            "paired_runs_sha256": sha256_file(runs_jsonl),
        }
        _atomic_write_json(output_dir / "paired-run-completion.json", summary)
        return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 Stage-2 R/L/S isolated paired runner (P2/P3/P4.1)")
    parser.add_argument("--check-runtime", action="store_true", help="Check runtime templates, Docker images, and credential readability without invoking models")
    parser.add_argument("--plan", type=Path, default=None, help="Path to materials/paired-plan.json")
    parser.add_argument("--pilot-ids", type=Path, default=None, help="Path to host/pilot-ids.json")
    parser.add_argument("--model-profile", required=True)
    parser.add_argument("--output-dir", type=Path, default=None)
    parser.add_argument("--max-runs", type=int, default=144)
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--slot-base", type=int, default=10)
    parser.add_argument("--expected-plan-sha256", default=None)
    parser.add_argument("--expected-pilot-ids-sha256", default=None)
    parser.add_argument("--authorize-live-models", action="store_true")

    args = parser.parse_args()
    if args.check_runtime:
        res = check_stage2_runtime(model_profile=args.model_profile)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res["ready_for_live_dispatch"] else 2

    if not args.plan or not args.pilot_ids or not args.output_dir:
        parser.error("--plan, --pilot-ids, and --output-dir are required unless --check-runtime is set")

    res = execute_paired_stage2(
        plan_path=args.plan,
        pilot_ids_path=args.pilot_ids,
        model_profile=args.model_profile,
        output_dir=args.output_dir,
        max_runs=args.max_runs,
        max_parallel=args.max_parallel,
        slot_base=args.slot_base,
        authorize_live=args.authorize_live_models,
        expected_plan_sha256=args.expected_plan_sha256,
        expected_pilot_ids_sha256=args.expected_pilot_ids_sha256,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
