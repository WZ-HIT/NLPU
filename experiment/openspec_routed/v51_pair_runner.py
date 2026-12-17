"""Isolated Stage-2 R/L/S paired execution runner for v5.1 (Work Orders P2 & P3).

Design invariants:
- Fail-closed preflight by default: refuses live dispatch unless `--authorize-live-models`
  is explicitly passed AND all plan/prompt/pilot/budget/credential/L-S-parity checks pass.
- Reuses `external_baselines.py` / `multirepo_runner.py` container isolation primitives
  (read-only `/workspace`, 10-package + vendored masking, `120k` rollout cap, `900s` timeout)
  without touching any frozen `v5` module.
- Executes each task in its randomized `arm_execution_order` with fresh context per arm.
- Applies `parse_stage2_delta` + `apply_stage2_delta` (`resolve_test_identity_list`),
  falling back cleanly to `P₁ = P₀` on timeout/parse/runtime error with explicit `failure_reason`.
- Preserves missing token usage as `None` (never fills `0`), writes per-arm ledger files for
  idempotent resume without silently retrying failed arms, and emits `paired-runs.jsonl`.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import subprocess
import time
import tomllib
from typing import Any, Callable

from .external_baselines import (
    PORTABLE_NATIVE_ENTRYPOINT,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
    render_baseline_compose,
)
from .model_profiles import resolve_model_profile, resolve_secret_file, verify_profile_bundle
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
from .v51_paired_stage2 import (
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    SUPPORTED_PAIRED_ARMS,
    TIMEOUT_SECONDS_S2,
    apply_stage2_delta,
    parse_stage2_delta,
)

# Signature for pluggable arm executor (mocked in offline tests; Docker container in live runs)
ArmExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]


def preflight_paired_run(
    *,
    plan_path: Path,
    pilot_ids_path: Path,
    model_profile: str,
    max_runs: int,
    expected_plan_sha256: str | None = None,
    require_credentials: bool = False,
) -> dict[str, Any]:
    """Fail-closed preflight validating plan, pilot IDs, prompts, L/S parity, budget, and credentials."""
    if not plan_path.is_file():
        raise FileNotFoundError(f"Missing paired-plan.json: {plan_path}")
    if not pilot_ids_path.is_file():
        raise FileNotFoundError(f"Missing pilot-ids.json: {pilot_ids_path}")

    actual_plan_sha = sha256_file(plan_path)
    if expected_plan_sha256 and actual_plan_sha != expected_plan_sha256:
        raise RuntimeError(f"paired-plan.json SHA-256 mismatch: expected {expected_plan_sha256}, got {actual_plan_sha}")

    spec = resolve_model_profile(model_profile)
    plan = read_json(plan_path)
    if plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(
            f"Model profile mismatch: plan has {plan.get('model_profile')!r}, requested {spec.profile_name!r}"
        )

    pilot_ids = read_json(pilot_ids_path)
    if not isinstance(pilot_ids, list) or not pilot_ids:
        raise ValueError("pilot-ids.json must be a non-empty JSON list of task IDs")
    if len(pilot_ids) != len(set(pilot_ids)):
        raise ValueError("Duplicate task IDs detected in pilot-ids.json")

    planned_arm_runs = len(pilot_ids) * len(SUPPORTED_PAIRED_ARMS)
    if planned_arm_runs > max_runs:
        raise RuntimeError(
            f"Budget cap exceeded: {len(pilot_ids)} tasks x 3 arms = {planned_arm_runs} runs > max_runs={max_runs}"
        )

    if require_credentials:
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file for {spec.profile_name}: {secret}")

    items_by_tid = {it["task_id"]: it for it in (plan.get("items") or [])}
    materials_dir = plan_path.parent
    validated_items: list[dict[str, Any]] = []

    for tid in pilot_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Pilot task_id {tid!r} not found in {plan_path}")
        it = items_by_tid[tid]
        if sorted(it.get("arm_execution_order") or []) != sorted(SUPPORTED_PAIRED_ARMS):
            raise RuntimeError(f"Invalid arm_execution_order for {tid}: {it.get('arm_execution_order')}")

        # Verify L/S equal rendered source contract if present
        l_sha = it.get("l_rendered_source_sha256")
        s_sha = it.get("s_rendered_source_sha256")
        if l_sha is not None or s_sha is not None:
            if not l_sha or l_sha != s_sha:
                raise RuntimeError(f"L/S rendered source SHA-256 mismatch for {tid}: L={l_sha} vs S={s_sha}")

        ws = Path(it["stage1_task_dir"]) / "workspace"
        if not ws.is_dir():
            raise FileNotFoundError(f"Missing base workspace for {tid}: {ws}")

        prompt_paths: dict[str, Path] = {}
        for arm in SUPPORTED_PAIRED_ARMS:
            pf = materials_dir / f"arm_{arm}" / "tasks" / tid / "prompt.txt"
            if not pf.is_file():
                raise FileNotFoundError(f"Missing prompt file for ({tid}, {arm}): {pf}")
            actual_p_sha = sha256_file(pf)
            expected_p_sha = (it.get("prompt_sha256_by_arm") or {}).get(arm)
            if actual_p_sha != expected_p_sha:
                raise RuntimeError(
                    f"Prompt SHA-256 tamper detected for ({tid}, {arm}): expected {expected_p_sha}, got {actual_p_sha}"
                )
            prompt_paths[arm] = pf

        validated_items.append({**it, "_prompt_paths": prompt_paths, "_workspace": ws})

    return {
        "status": "PREFLIGHT_PASS",
        "plan_sha256": actual_plan_sha,
        "pilot_ids_sha256": sha256_file(pilot_ids_path),
        "model_profile": spec.profile_name,
        "pilot_task_count": len(validated_items),
        "planned_arm_runs": planned_arm_runs,
        "max_runs": max_runs,
        "items": validated_items,
    }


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


def _read_usage_or_none(usage_path: Path) -> dict[str, Any]:
    """Read token usage JSON preserving `None` for any missing field (never fills 0)."""
    if not usage_path.is_file():
        return {"input_tokens": None, "cached_input_tokens": None, "uncached_input_tokens": None, "output_tokens": None}
    try:
        doc = read_json(usage_path)
    except Exception:
        return {"input_tokens": None, "cached_input_tokens": None, "uncached_input_tokens": None, "output_tokens": None}
    inp = doc.get("input_tokens")
    cached = doc.get("cached_input_tokens")
    uncached = (inp - cached) if (isinstance(inp, int) and isinstance(cached, int)) else doc.get("uncached_input_tokens")
    out = doc.get("output_tokens")
    return {
        "input_tokens": inp if isinstance(inp, int) else None,
        "cached_input_tokens": cached if isinstance(cached, int) else None,
        "uncached_input_tokens": uncached if isinstance(uncached, int) else None,
        "output_tokens": out if isinstance(out, int) else None,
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
    shutil.copy2(Path(job["stage1_task_dir"]) / "experiment-inputs/task.md", inp_dir / "task.md")
    _make_read_only_files(inp_dir)

    rt = job["runtime_bundle"]
    slot = int(job["slot"])
    proj = f"v51-s2-{arm.lower()}-{tid.replace('_', '-').lower()[:36]}-s{slot}"
    compose_doc = render_baseline_compose(
        project_name=proj,
        task_id=tid,
        baseline_method="native",
        workspace_dir=ws_dst,
        experiment_inputs_dir=inp_dir,
        output_dir=out_dir,
        runtime_dir=rt["runtime_dir"],
        seccomp_path=rt["seccomp_path"],
        haproxy_cfg_path=rt["haproxy_cfg_path"],
        entrypoint_path=rt["entrypoint_path"],
        sitecustomize_path=rt["sitecustomize_path"],
        masked_paths=detect_masked_benchmark_paths(),
        subnet_prefix=f"10.246.{slot}.",
        include_secret=True,
        scratch_dir=scratch_dir,
        model_profile=spec.profile_name,
    )
    compose_f = run_dir / "compose.run.yaml"
    import yaml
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
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "up", "-d", "baseline-detect-proxy"],
            check=True, capture_output=True, timeout=60,
        )
        cp = subprocess.run(
            [
                "docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect",
                "run", "--rm", "-T", "baseline-detect-agent", "/bin/sh", "-lc", cmd_str,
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
        subprocess.run(
            ["docker", "compose", "-f", str(compose_f), "--profile", "baseline-detect", "down", "-v", "--remove-orphans"],
            capture_output=True, check=False, timeout=60,
        )

    final_resp_f = out_dir / "final-response.txt"
    raw_text = ""
    if final_resp_f.is_file():
        raw_text = final_resp_f.read_text(encoding="utf-8", errors="replace")
    elif (out_dir / "agent.jsonl").is_file():
        raw_text = extract_last_agent_message_from_jsonl(out_dir / "agent.jsonl") or ""

    return {
        "returncode": rc,
        "raw_response": raw_text,
        "failure_reason": err_reason,
        "started_at": started,
        "finished_at": now_utc(),
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        "usage": _read_usage_or_none(out_dir / "token-usage.json"),
    }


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
    executor_fn: ArmExecutorFn | None = None,
) -> dict[str, Any]:
    """Run (or preflight-only) Stage-2 R/L/S paired verification with ledger resume and safe P₀ fallback."""
    pre = preflight_paired_run(
        plan_path=plan_path,
        pilot_ids_path=pilot_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        expected_plan_sha256=expected_plan_sha256,
        require_credentials=(authorize_live and executor_fn is None),
    )
    if not authorize_live:
        return {
            **{k: v for k, v in pre.items() if k != "items"},
            "dispatched_arm_runs": 0,
            "note": "Preflight passed. Pass --authorize-live-models to dispatch Stage-2 runs.",
        }

    output_dir.mkdir(parents=True, exist_ok=True)
    ledger_dir = output_dir / "ledger"
    ledger_dir.mkdir(parents=True, exist_ok=True)
    runtime_bundle = _prepare_stage2_runtime_bundle(output_dir / "runtime-bundle", model_profile) if executor_fn is None else {}
    run_fn = executor_fn or _default_container_arm_executor

    slots: queue.Queue[int] = queue.Queue()
    for s in range(max(1, max_parallel)):
        slots.put(slot_base + s)

    dispatched_count = 0
    reused_count = 0
    results_by_tid: dict[str, dict[str, Any]] = {}

    def run_single_task(item: dict[str, Any]) -> tuple[str, dict[str, Any], int, int]:
        tid = item["task_id"]
        ws = item["_workspace"]
        p0 = list(item["canonical_p0"])
        arms_out: dict[str, Any] = {}
        loc_disp = 0
        loc_reused = 0

        for arm in item["arm_execution_order"]:
            ledger_f = ledger_dir / f"{tid}__{arm}.json"
            if ledger_f.is_file():
                # Resume: preserve already-dispatched result (both success and recorded failure; never silently retry)
                arms_out[arm] = read_json(ledger_f)
                loc_reused += 1
                continue

            slot = slots.get()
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
            finally:
                slots.put(slot)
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
                "p1": merged["p1"],
                "fallback_to_p0": merged["fallback_to_p0"],
                "valid_add": merged["valid_add"],
                "valid_remove": merged["valid_remove"],
                "dropped_invalid_add": merged["dropped_invalid_add"],
                "conflict_canceled": merged["conflict_canceled"],
                "failure_reason": final_fail,
                "prompt_sha256": item["prompt_sha256_by_arm"][arm],
                "raw_output_sha256": hashlib.sha256(raw_txt.encode("utf-8")).hexdigest(),
                "notes": (delta_doc or {}).get("notes", ""),
                "started_at": raw_res.get("started_at"),
                "finished_at": raw_res.get("finished_at"),
                "elapsed_seconds": raw_res.get("elapsed_seconds"),
                "usage": raw_res.get("usage") or {
                    "input_tokens": None,
                    "cached_input_tokens": None,
                    "uncached_input_tokens": None,
                    "output_tokens": None,
                },
            }
            write_json(ledger_f, arm_rec)
            arms_out[arm] = arm_rec

        row = {
            "task_id": tid,
            "dataset": item["dataset"],
            "canonical_p0": p0,
            "arms": arms_out,
        }
        return tid, row, loc_disp, loc_reused

    if max_parallel <= 1:
        for it in pre["items"]:
            tid, row, d_cnt, r_cnt = run_single_task(it)
            results_by_tid[tid] = row
            dispatched_count += d_cnt
            reused_count += r_cnt
    else:
        with ThreadPoolExecutor(max_workers=max_parallel) as pool:
            futs = [pool.submit(run_single_task, it) for it in pre["items"]]
            for fut in as_completed(futs):
                tid, row, d_cnt, r_cnt = fut.result()
                results_by_tid[tid] = row
                dispatched_count += d_cnt
                reused_count += r_cnt

    runs_jsonl = output_dir / "paired-runs.jsonl"
    ordered_tids = [it["task_id"] for it in pre["items"]]
    with runs_jsonl.open("w", encoding="utf-8") as f_out:
        for tid in ordered_tids:
            f_out.write(json.dumps(results_by_tid[tid], ensure_ascii=False) + "\n")

    summary = {
        "schema": "v51-stage2-paired-run-completion-v1",
        "completed_at": now_utc(),
        "model_profile": pre["model_profile"],
        "plan_sha256": pre["plan_sha256"],
        "pilot_ids_sha256": pre["pilot_ids_sha256"],
        "task_count": len(ordered_tids),
        "dispatched_arm_runs": dispatched_count,
        "reused_ledger_arm_runs": reused_count,
        "paired_runs_jsonl": str(runs_jsonl),
        "paired_runs_sha256": sha256_file(runs_jsonl),
    }
    write_json(output_dir / "paired-run-completion.json", summary)
    return summary


def _main() -> int:
    parser = argparse.ArgumentParser(description="v5.1 Stage-2 R/L/S isolated paired runner (P2/P3)")
    parser.add_argument("--plan", type=Path, required=True, help="Path to materials/paired-plan.json")
    parser.add_argument("--pilot-ids", type=Path, required=True, help="Path to host/pilot-ids.json")
    parser.add_argument("--model-profile", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--max-runs", type=int, default=144)
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--slot-base", type=int, default=10)
    parser.add_argument("--expected-plan-sha256", default=None)
    parser.add_argument("--authorize-live-models", action="store_true")

    args = parser.parse_args()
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
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
