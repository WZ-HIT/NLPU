"""OpenSpec-Routed v1 experiment orchestrator (R1_pure + R2_b2_ti, OpenSpec-only, Scrapy 30 PRs).

Supports independent feature switches for future ablations (both ON by default in v1):
  --inline-issues / --no-inline-issues
  --routed-spec   / --no-routed-spec

Actions:
  setup      Copy frozen runtime into output/execution-root, pin artifacts & configs (0 model calls)
  prepare    Run prepare_round (scaffold + gold_audit + compose preflight) for selected groups (0 model calls)
  acceptance Verify all prepared inputs, task.md renders, config.yaml overlays, dry_run, and container probes (0 model calls)
  run        Execute authorized live Detect runs (requires authorization.json AND --authorize-live-models)
  compare    Host-only scoring vs historical pure OpenSpec (round-65f66ff1426e4c7d1f8da662) and frozen B2 OpenSpec
  status     Inspect SQLite journal status
"""

from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import queue
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import tomllib
from typing import Any

from . import (
    DEFAULT_FV_RUNTIME_DIR,
    DEFAULT_ISSUE_CACHE,
    EXPECTED_ISSUE_CACHE_SHA256,
    PILOT8_PRS,
    VERSION,
    VERSION_V2_FV,
)
from .issue_enrichment import load_verified_issue_cache, render_task_markdown
from .openspec_overlay import render_openspec_config_yaml, render_routed_prompt_overlay

PROJECT = Path(__file__).resolve().parents[2]
BENCH_REL = Path("sdd-bench/scrapy-sdd")
RUNTIME_REL = BENCH_REL / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"

B2_EXPERIMENT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/b2-experiment-20261120-v1")
B2_MATERIALS = Path("/data2/wangzuohit/NLPU-experiments/test-intention/b2-materials-20261120-v1")
V1_EXPERIMENT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v1-20261127")
PURE_HISTORICAL_METRICS = Path("/data2/wangzuohit/NLPU-experiments/test-intention/first30-v1/host-comparison/existing-baseline-metrics.json")
PURE_HISTORICAL_ROUND = "round-65f66ff1426e4c7d1f8da662"
DEFAULT_OUTPUT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v1-20261127")

ALL_GROUPS = ("R1_pure", "R2_b2_ti")
TERMINAL = {"DETECT_SEALED", "FAILED", "BLOCKED"}


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(tmp, path)


def progress(output: Path, stage: str, **extra: Any) -> None:
    payload = {"at": now(), "stage": stage, **extra}
    write_json(output / "execution-status.json", payload)
    print(json.dumps(payload, ensure_ascii=False), flush=True)


def execution_environment(output: Path) -> tuple[Path, Path]:
    root = (output / "execution-root").resolve()
    bench = root / BENCH_REL
    for candidate in (str(root), str(bench)):
        if candidate not in sys.path:
            sys.path.insert(0, candidate)
    temporary = output / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    os.environ["TMPDIR"] = str(temporary)
    os.environ["SDD_PREFLIGHT_TMPDIR"] = str(temporary)
    tempfile.tempdir = str(temporary)
    return root, bench


def refusal(text: str) -> bool:
    low = text.casefold()
    return any(tok in low for tok in ("insufficient balance", "insufficient_balance", "invalid api key", "invalid_api_key"))


class Journal:
    def __init__(self, path: Path) -> None:
        self.path = path
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS targets (key TEXT PRIMARY KEY, state TEXT NOT NULL, starts INTEGER NOT NULL, detail TEXT NOT NULL)")

    def rows(self) -> dict[str, dict[str, Any]]:
        with sqlite3.connect(self.path) as db:
            return {
                key: {"state": state, "starts": starts, "detail": json.loads(detail)}
                for key, state, starts, detail in db.execute("SELECT key, state, starts, detail FROM targets")
            }

    def start(self, key: str) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM targets WHERE key=?", (key,)).fetchone():
                raise ValueError(f"Duplicate target start refused: {key}")
            db.execute("INSERT INTO targets VALUES (?, ?, ?, ?)", (key, "DETECT_RUNNING", 1, json.dumps({"started_at": now()})))

    def terminal(self, key: str, state: str, detail: dict[str, Any]) -> None:
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state, starts FROM targets WHERE key=?", (key,)).fetchone()
            if row is None:
                db.execute("INSERT INTO targets VALUES (?, ?, ?, ?)", (key, state, 0, json.dumps(detail)))
            else:
                db.execute("UPDATE targets SET state=?, detail=? WHERE key=?", (state, json.dumps(detail), key))


def target_key(row: dict[str, Any]) -> str:
    return f"{row['group']}:{row['task_id']}:{row['method']}"


def _build_fv_runtime_manifest(runtime_dir: Path) -> dict[str, Any]:
    resolved = runtime_dir.resolve()
    if resolved.is_symlink() or not resolved.is_dir():
        raise ValueError(f"FV runtime directory missing or invalid: {runtime_dir}")
    key_files = ("z3/__init__.py", "z3/lib/libz3.so", "mypy/version.py")
    pinned: dict[str, str] = {}
    for rel in key_files:
        p = resolved / rel
        if p.is_symlink() or not p.is_file():
            raise ValueError(f"Required FV runtime file missing: {p}")
        pinned[rel] = sha(p)
    return {
        "schema_version": 1,
        "runtime_dir": str(resolved),
        "pinned_files": pinned,
    }


def setup(
    output: Path,
    *,
    groups: tuple[str, ...] = ALL_GROUPS,
    inline_issues: bool = True,
    routed_spec: bool = True,
    fv_tools: bool = False,
    fv_gate_policy: str = "stage1-route-gated-v1",
    fv_runtime_dir: Path = Path(DEFAULT_FV_RUNTIME_DIR),
    selected_prs: list[int] | None = None,
    issue_cache_source: Path = Path(DEFAULT_ISSUE_CACHE),
) -> None:
    if output.exists():
        raise ValueError(f"Use a fresh output directory; already exists: {output}")
    b2_plan = read_json(B2_EXPERIMENT / "plan.json")
    b2_acceptance = read_json(B2_MATERIALS / "acceptance.json")
    assert b2_acceptance["status"] == "PASS" and b2_acceptance["base_count"] == 22

    # Verify issue cache before copying
    expected_sha = EXPECTED_ISSUE_CACHE_SHA256 if issue_cache_source == Path(DEFAULT_ISSUE_CACHE) else None
    cache_records = load_verified_issue_cache(issue_cache_source, expected_sha256=expected_sha)
    all_b2_prs = list(b2_plan["prs"])
    assert len(all_b2_prs) == 30
    if selected_prs is not None:
        unknown = [pr for pr in selected_prs if pr not in set(all_b2_prs)]
        if unknown:
            raise ValueError(f"Selected PRs not in frozen B2 30-PR set: {unknown}")
        selected_set = set(selected_prs)
        prs = [pr for pr in all_b2_prs if pr in selected_set]
    else:
        prs = all_b2_prs
    missing_prs = [pr for pr in prs if ("scrapy/scrapy", pr) not in cache_records]
    if missing_prs:
        raise ValueError(f"Missing Scrapy PRs in verified issue cache: {missing_prs}")
    version_tag = VERSION_V2_FV if fv_tools else VERSION

    output.mkdir(parents=True)
    progress(
        output,
        "SETUP_COPYING_FROZEN_RUNTIME_NO_MODELS",
        version=version_tag,
        groups=list(groups),
        prs=len(prs),
        inline_issues=inline_issues,
        routed_spec=routed_spec,
        fv_tools=fv_tools,
    )
    oldroot = B2_EXPERIMENT / "execution-root"
    root = output / "execution-root"

    def ignore(directory: str, names: list[str]) -> set[str]:
        relative = Path(directory).relative_to(oldroot).as_posix()
        excluded = set(names) & {"__pycache__", ".pytest_cache"}
        if relative == "sdd-bench/scrapy-sdd/batch":
            excluded |= set(names) & {"runs"}
        if relative == "experiment-artifacts":
            excluded |= set(names)
        return excluded

    shutil.copytree(oldroot, root, ignore=ignore)

    # Overlay our branch's OpenSpec-Routed package + minimal opt-in batch hooks
    files_to_overlay = [
        Path("experiment/openspec_routed/__init__.py"),
        Path("experiment/openspec_routed/scorer.py"),
        Path("experiment/openspec_routed/issue_enrichment.py"),
        Path("experiment/openspec_routed/openspec_overlay.py"),
        Path("experiment/openspec_routed/runtime_probe.py"),
        Path("experiment/openspec_routed/experiment_v1.py"),
        Path("experiment/openspec_routed/experiment_v2_fv.py"),
        BENCH_REL / "batch/openspec_routed.py",
        BENCH_REL / "batch/dynamic_trace.py",
        BENCH_REL / "batch/scaffold.py",
        BENCH_REL / "batch/gold_audit.py",
        BENCH_REL / "batch/rounds.py",
        BENCH_REL / "batch/stages.py",
        BENCH_REL / "schemas/experiment-config-v2.schema.json",
    ]
    if fv_tools:
        files_to_overlay.extend([
            BENCH_REL / "batch/public_fv/__init__.py",
            BENCH_REL / "batch/public_fv/fv.py",
            BENCH_REL / "batch/public_fv/README.md",
        ])
    files: dict[str, str] = {}
    for rel in files_to_overlay:
        src = PROJECT / rel
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dst)
        files[rel.as_posix()] = sha(dst)

    # Verify frozen Codex runtime config matches B2 (deepseek-flash, high, rollout 100k)
    runtime = root / RUNTIME_REL
    common = tomllib.loads((runtime / "config.toml").read_text(encoding="utf-8"))
    profile = tomllib.loads((runtime / "deepseek-flash.config.toml").read_text(encoding="utf-8"))
    assert common["features"]["rollout_budget"]["limit_tokens"] == 100000
    assert profile["model"] == "deepseek-flash" and profile["model_reasoning_effort"] == "high"
    for cfg_name in ("config.toml", "deepseek-flash.config.toml"):
        rel = (RUNTIME_REL / cfg_name).as_posix()
        files[rel] = sha(root / rel)

    # Pin OpenSpec-Routed artifacts inside execution-root/experiment-artifacts/openspec-routed/
    art_dir = root / "experiment-artifacts/openspec-routed"
    art_dir.mkdir(parents=True, exist_ok=True)
    cache_dst = art_dir / "enriched_prs.jsonl"
    shutil.copyfile(issue_cache_source, cache_dst)
    cache_ref = {"path": cache_dst.relative_to(root).as_posix(), "sha256": sha(cache_dst)}
    files[cache_ref["path"]] = cache_ref["sha256"]

    use_stage1_gate = fv_tools and fv_gate_policy == "stage1-route-gated-v1"
    cfg_overlay_dst = art_dir / "openspec-config.yaml"
    cfg_overlay_dst.write_text(render_openspec_config_yaml(fv_tools=(fv_tools and not use_stage1_gate)), encoding="utf-8")
    cfg_overlay_ref = {"path": cfg_overlay_dst.relative_to(root).as_posix(), "sha256": sha(cfg_overlay_dst)}
    files[cfg_overlay_ref["path"]] = cfg_overlay_ref["sha256"]

    prompt_overlay_dst = art_dir / "prompt-overlay.txt"
    prompt_overlay_dst.write_text(render_routed_prompt_overlay(fv_tools=(fv_tools and not use_stage1_gate)), encoding="utf-8")
    prompt_overlay_ref = {"path": prompt_overlay_dst.relative_to(root).as_posix(), "sha256": sha(prompt_overlay_dst)}
    files[prompt_overlay_ref["path"]] = prompt_overlay_ref["sha256"]

    openspec_routed_cfg: dict[str, Any] = {
        "version": version_tag,
        "inline_issues": inline_issues,
        "routed_spec": routed_spec,
        "issue_cache": cache_ref,
    }
    if routed_spec:
        openspec_routed_cfg["config_overlay"] = cfg_overlay_ref
        openspec_routed_cfg["prompt_overlay"] = prompt_overlay_ref

    fv_manifest_ref: dict[str, str] | None = None
    if fv_tools:
        fv_manifest = _build_fv_runtime_manifest(fv_runtime_dir)
        fv_manifest_dst = art_dir / "fv-runtime-manifest.json"
        write_json(fv_manifest_dst, fv_manifest)
        fv_manifest_ref = {"path": fv_manifest_dst.relative_to(root).as_posix(), "sha256": sha(fv_manifest_dst)}
        files[fv_manifest_ref["path"]] = fv_manifest_ref["sha256"]
        openspec_routed_cfg["fv_tools"] = True
        openspec_routed_cfg["fv_gate_policy"] = fv_gate_policy
        openspec_routed_cfg["fv_runtime_manifest"] = fv_manifest_ref
        if use_stage1_gate:
            fv_cfg_dst = art_dir / "openspec-config-fv.yaml"
            fv_cfg_dst.write_text(render_openspec_config_yaml(fv_tools=True), encoding="utf-8")
            fv_cfg_ref = {"path": fv_cfg_dst.relative_to(root).as_posix(), "sha256": sha(fv_cfg_dst)}
            files[fv_cfg_ref["path"]] = fv_cfg_ref["sha256"]

            fv_prm_dst = art_dir / "prompt-overlay-fv.txt"
            fv_prm_dst.write_text(render_routed_prompt_overlay(fv_tools=True), encoding="utf-8")
            fv_prm_ref = {"path": fv_prm_dst.relative_to(root).as_posix(), "sha256": sha(fv_prm_dst)}
            files[fv_prm_ref["path"]] = fv_prm_ref["sha256"]

            openspec_routed_cfg["fv_config_overlay"] = fv_cfg_ref
            openspec_routed_cfg["fv_prompt_overlay"] = fv_prm_ref

    # Filter frozen B2 schedule rows first so we copy exact matching bases for R2_b2_ti
    prs_set = set(prs)
    b2_openspec_rows = [r for r in b2_plan["targets"] if r["method"] == "openspec" and r["pr"] in prs_set]
    assert len(b2_openspec_rows) == len(prs)
    selected_bases = {r["base_sha"] for r in b2_openspec_rows}

    # Copy frozen B2 materials if R2_b2_ti is enabled (exact selected bases only)
    b2_ti_artifacts: dict[str, dict[str, str]] = {}
    if "R2_b2_ti" in groups:
        for base, reference in b2_acceptance["artifacts"].items():
            if base not in selected_bases:
                continue
            src = B2_MATERIALS / "materials/B2" / base
            assert sha(src / "manifest.json") == reference["sha256"]
            dst = root / "experiment-artifacts/b2/B2" / base
            shutil.copytree(src, dst)
            manifest = dst / "manifest.json"
            rel = manifest.relative_to(root).as_posix()
            b2_ti_artifacts[base] = {"path": rel, "sha256": sha(manifest)}
            files[rel] = b2_ti_artifacts[base]["sha256"]

    # Build OpenSpec-only configs for each selected group
    bench = root / BENCH_REL
    base_config = read_json(root / b2_plan["configs"]["B2"])
    configs: dict[str, str] = {}
    prompts: dict[str, dict[str, str]] = {}

    if str(bench) not in sys.path:
        sys.path.insert(0, str(bench))
    from batch import stages

    for group in groups:
        exp_id = f"{version_tag}-{group.lower().replace('_', '-')}"
        cfg = {
            "schema_version": 2,
            "experiment_id": exp_id,
            "sources": base_config["sources"],
            "prs": prs,
            "methods": ["openspec"],
            "stages": ["detect"],
            "update_modes": [],
            "evaluation": {"kind": "detect-host", "localization_protocol": "testcase-v1"},
            "openspec_routed": openspec_routed_cfg,
        }
        if group == "R2_b2_ti":
            cfg["test_intention"] = {"entrypoint": "test-intentions/README.md", "artifacts": b2_ti_artifacts}
        cfg_path = bench / "batch/experiments" / f"{exp_id}.json"
        write_json(cfg_path, cfg)
        rel = cfg_path.relative_to(root).as_posix()
        configs[group] = rel
        files[rel] = sha(cfg_path)

        base_prompt = stages.detect_prompt("openspec", "testcase-v1")
        if group == "R2_b2_ti":
            base_prompt += stages.matched_material_prompt("B")
        prompt_text = base_prompt + (render_routed_prompt_overlay(fv_tools=(fv_tools and not use_stage1_gate)) if routed_spec else "")
        prompt_path = art_dir / f"effective-prompt-{group}.txt"
        prompt_path.write_text(prompt_text, encoding="utf-8")
        p_rel = prompt_path.relative_to(root).as_posix()
        files[p_rel] = sha(prompt_path)
        prompts[group] = {"path": p_rel, "sha256": sha(prompt_path)}
        if use_stage1_gate and routed_spec:
            fv_prompt_path = art_dir / f"effective-prompt-{group}-fv.txt"
            fv_prompt_path.write_text(base_prompt + render_routed_prompt_overlay(fv_tools=True), encoding="utf-8")
            fp_rel = fv_prompt_path.relative_to(root).as_posix()
            files[fp_rel] = sha(fv_prompt_path)
            prompts[f"{group}_fv"] = {"path": fp_rel, "sha256": sha(fv_prompt_path)}

    # Build deterministic schedule (OpenSpec only, preserving frozen B2 order)
    targets_schedule = []
    order = 0
    for group in groups:
        for row in b2_openspec_rows:
            order += 1
            targets_schedule.append({
                "group": group,
                "task_id": row["task_id"],
                "pr": row["pr"],
                "base_sha": row["base_sha"],
                "method": "openspec",
                "order": order,
            })

    plan = {
        "version": version_tag,
        "created_at": now(),
        "groups": list(groups),
        "methods": ["openspec"],
        "inline_issues": inline_issues,
        "routed_spec": routed_spec,
        "fv_tools": fv_tools,
        "fv_gate_policy": fv_gate_policy if fv_tools else None,
        "fv_runtime_manifest": fv_manifest_ref,
        "prs": prs,
        "targets": targets_schedule,
        "configs": configs,
        "prompts": prompts,
        "total_target_count": len(targets_schedule),
        "model": "deepseek-flash",
        "effort": "high",
        "rollout_per_target": 100000,
        "timeout_seconds": 2700,
        "formal_attempts": 1,
        "max_parallel": 1,
        "budget_policy": "existing_balance_no_topup",
        "topup_allowed": False,
        "issue_cache": {"source": str(issue_cache_source), **cache_ref},
        "b2_experiment_ref": str(B2_EXPERIMENT),
        "b2_materials_ref": str(B2_MATERIALS),
        "pure_historical_round": PURE_HISTORICAL_ROUND,
    }
    write_json(output / "plan.json", plan)
    write_json(output / "execution-lock.json", {"files": files, "plan_sha256": sha(output / "plan.json")})
    write_json(
        output / "authorization.json",
        {
            "status": "PREPARATION_ONLY",
            "formal_execution_authorized": False,
            "groups": list(groups),
            "target_limit": len(targets_schedule),
            "budget_policy": "existing_balance_no_topup",
            "retries_allowed": False,
            "topup_allowed": False,
            "plan_sha256": sha(output / "plan.json"),
        },
    )
    progress(output, "SETUP_COMPLETE_NO_MODELS", targets=len(targets_schedule), groups=list(groups))


def check(output: Path) -> dict[str, Any]:
    root = output / "execution-root"
    lock = read_json(output / "execution-lock.json")
    if sha(output / "plan.json") != lock["plan_sha256"]:
        raise ValueError("plan.json changed since lock")
    for rel, digest in lock["files"].items():
        if sha(root / rel) != digest:
            raise ValueError(f"Execution file drift: {rel}")
    return read_json(output / "plan.json")


def _parallel_preflights(output: Path, plan: dict[str, Any]):
    root, bench = execution_environment(output)
    from batch import compose_preflight, rounds

    compiled = {}
    for group in plan["groups"]:
        label = f"{plan['version']}-{group.lower().replace('_', '-')}-001"
        val = rounds.compile_round(root / plan["configs"][group], label, root=root)
        compiled[val["prepared_id"]] = (group, val)
    original_preflight = rounds.run_preflight
    original_run = compose_preflight._run
    locks = {f"{m}-{s}": threading.Lock() for m in ("openspec", "speckit", "cc-sdd") for s in ("detect", "update")}
    held = threading.local()
    finished: set[Path] = set()
    done: list[dict[str, str]] = []
    mutex = threading.Lock()

    def scheduled(argv: list[str], **kwargs: Any):
        profile = argv[argv.index("--profile") + 1] if "--profile" in argv else None
        action = "up" if "up" in argv else "down" if "down" in argv else None
        if profile and action == "up":
            locks[profile].acquire()
            held.profile = profile
        try:
            return original_run(argv, **kwargs)
        finally:
            if profile and action == "down" and getattr(held, "profile", None) == profile:
                held.profile = None
                locks[profile].release()

    compose_preflight._run = scheduled

    def prepare_all(**kwargs: Any):
        directory = kwargs["task"].parent
        if directory not in finished:
            group, val = compiled[directory.parent.name]

            def one(task: Path):
                source, _, ref = val["owners"][task.name]
                assert sha(task / "task.json") == source["task_manifest"]["sha256"]
                record = next(x for x in val["source_records"] if x["source"] == ref)
                if not (task / "isolation-audit.json").exists():
                    rounds.run_audit(task=task, plan_path=record["plan_path"], bench=bench, repository_root=root)
                if not (task / "preflight-summary.json").exists():
                    summary = original_preflight(task=task, bench=bench, repository_root=root, run_id=kwargs["run_id"])
                else:
                    summary = read_json(task / "preflight-summary.json")
                assert summary["runtime_preflight_status"] == "READY" and summary["model_request_sent"] is False
                with mutex:
                    done.append({"group": group, "task_id": task.name})
                    write_json(
                        output / "preflight-progress.json",
                        {"completed": len(done), "expected": plan["total_target_count"], "tasks": done, "provider_requests": 0},
                    )
                    print({"preflight_completed": len(done), "expected": plan["total_target_count"], "group": group, "task_id": task.name}, flush=True)
                return summary

            with ThreadPoolExecutor(max_workers=1) as pool:
                list(pool.map(one, sorted(directory.iterdir())))
            finished.add(directory)
        return read_json(kwargs["task"] / "preflight-summary.json")

    rounds.run_preflight = prepare_all
    return lambda: (setattr(rounds, "run_preflight", original_preflight), setattr(compose_preflight, "_run", original_run))


def prepare(output: Path) -> None:
    plan = check(output)
    root, bench = execution_environment(output)
    from batch.rounds import prepare_round

    refs = read_json(output / "prepared-groups.json") if (output / "prepared-groups.json").exists() else {}
    restore = _parallel_preflights(output, plan)
    try:
        for group in plan["groups"]:
            if group in refs:
                continue
            progress(output, "PREPARING_NO_MODELS", group=group)
            label = f"{plan['version']}-{group.lower().replace('_', '-')}-001"
            manifest = prepare_round(root / plan["configs"][group], label, root=root)
            assert manifest["target_count"] == len(plan["prs"])
            path = bench / "batch/runs" / manifest["prepared_id"] / "prepared-round.json"
            refs[group] = {"prepared_id": manifest["prepared_id"], "manifest": str(path), "sha256": sha(path)}
            write_json(output / "prepared-groups.json", refs)
            lock = read_json(output / "execution-lock.json")
            lock["files"][path.relative_to(root).as_posix()] = sha(path)
            for task in (path.parent / "tasks").iterdir():
                for item in task.rglob("*"):
                    if item.is_file() and item.relative_to(task).parts[0] not in ("runs", "runtime-inputs") and "__pycache__" not in item.parts:
                        lock["files"][item.relative_to(root).as_posix()] = sha(item)
            write_json(output / "execution-lock.json", lock)
    finally:
        restore()
    progress(output, "PREPARED_NO_MODELS", targets=plan["total_target_count"], groups=plan["groups"])


def prepared(output: Path) -> tuple[dict[str, Any], dict[str, Any], dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]]]:
    plan = check(output)
    root, bench = execution_environment(output)
    from batch.orchestrator import validate_prepared_manifest

    refs = read_json(output / "prepared-groups.json")
    targets: dict[tuple[str, str, str], tuple[dict[str, Any], dict[str, Any]]] = {}
    for group in plan["groups"]:
        ref = refs[group]
        path = Path(ref["manifest"])
        if sha(path) != ref["sha256"]:
            raise ValueError(f"Prepared manifest changed for {group}")
        cfg, group_targets = validate_prepared_manifest(path, bench, root)
        for t in group_targets:
            targets[(group, t["task_id"], t["method"])] = (cfg, t)
    expected_keys = {(r["group"], r["task_id"], r["method"]) for r in plan["targets"]}
    if set(targets) != expected_keys:
        raise ValueError("Prepared targets do not match plan")
    return plan, refs, targets


def _container_probe(
    output: Path,
    row: dict[str, Any],
    target: dict[str, Any],
    routed_spec: bool,
    *,
    fv_tools: bool = False,
    fv_runtime_dir: Path | None = None,
) -> dict[str, Any]:
    root = output / "execution-root"
    bench = root / BENCH_REL
    group, base = row["group"], row["base_sha"]
    task = target["task_manifest"].parent
    workspace = task / "runs/openspec/detect/workspace"
    planning_source = task / "runs/openspec/detect/planning-artifacts"
    planning = "/workspace/openspec/changes"
    script = root / "experiment/openspec_routed/runtime_probe.py"
    security = bench / "tasks/scrapy__scrapy__8073__test_only__600152fbc76dd5ba/seccomp-bubblewrap-0.12.0-moby-0.2.3-amd64.draft.json"
    image = read_json(bench / "batch/images" / base / "deployment-lock.json")["images"]["agent"]
    actual = subprocess.check_output(["docker", "image", "inspect", image["tag"], "--format", "{{.Id}}"], text=True).strip()
    if actual != image["image_id"]:
        raise ValueError(f"Agent image drift for base {base}")
    fv_mounts: list[str] = []
    if fv_tools:
        if fv_runtime_dir is None or not fv_runtime_dir.is_dir():
            raise ValueError(f"Missing verified fv_runtime_dir for container probe: {fv_runtime_dir}")
        fv_mounts = [
            "--mount", f"type=bind,source={bench / 'batch/public_fv'},target=/run/fv-tools,readonly",
            "--mount", f"type=bind,source={fv_runtime_dir},target=/run/fv-runtime,readonly",
        ]
    cmd = [
        "docker", "run", "--rm", "--network", "none", "--read-only", "--user", "1007:1007", "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges:true",
        "--security-opt", "apparmor=scrapy_sdd_codex_parent_11079cb1c85b",
        "--security-opt", f"seccomp={security}",
        "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777,size=256m",
        "--tmpfs", "/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=64m",
        "--mount", f"type=bind,source={bench / 'batch/public_detect'},target=/run/sdd-public,readonly",
        *fv_mounts,
        "--mount", f"type=bind,source={script},target=/run/routed-probe.py,readonly",
        "--mount", f"type=bind,source={workspace},target=/workspace,readonly",
        "--mount", f"type=bind,source={planning_source},target={planning}",
        "-e", "HOME=/run/sdd-home", "-e", "PYTHONDONTWRITEBYTECODE=1",
        "-e", "BASH_ENV=/run/sdd-public/shell-env.sh", "--workdir", "/workspace",
        "--entrypoint", "/opt/agent/bwrap/bin/bwrap", image["tag"],
        "--ro-bind", "/", "/", "--bind", planning, planning, "--tmpfs", "/tmp",
        "--dev", "/dev", "--proc", "/proc", "--unshare-net", "--",
        "/usr/local/bin/python3", "/run/routed-probe.py",
        "--inside", "--group", group, "--planning", planning,
        *(["--routed-spec"] if routed_spec else []),
        *(["--fv-tools"] if fv_tools else []),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    try:
        details = json.loads(res.stdout)
    except ValueError:
        details = {"pass": False, "stdout": res.stdout[-1500:]}
    rec = {
        "group": group, "base_sha": base, "method": "openspec", "task_id": row["task_id"],
        "fv_tools": fv_tools,
        "image_id": actual, "returncode": res.returncode, "probe": details,
        "stderr": res.stderr[-2000:], "model_requests": 0, "credentials_mounted": False,
    }
    fv_tag = "fv" if fv_tools else "nofv"
    write_json(output / "container-probes" / f"{group}-{base}-{fv_tag}-openspec.json", rec)
    print(json.dumps({"action": "container_probe", "group": group, "base": base, "fv_tools": fv_tools, "pass": res.returncode == 0 and bool(details.get("pass"))}), flush=True)
    return rec


def acceptance(output: Path, *, max_probe_bases: int | None = None) -> None:
    """Full offline acceptance + dry-run verification (ZERO model requests)."""
    plan, refs, targets = prepared(output)
    root, bench = execution_environment(output)
    from batch.openspec_routed import verify_workspace_and_prompt
    from batch.stages import _verify_initial_detect_workspace, detect_prompt, detect_targets, matched_material_prompt

    cache_records = load_verified_issue_cache(root / plan["issue_cache"]["path"], expected_sha256=plan["issue_cache"]["sha256"])
    records = []
    selected: dict[tuple[str, str, bool], tuple[dict[str, Any], dict[str, Any], bool]] = {}

    for row in plan["targets"]:
        _, target = targets[(row["group"], row["task_id"], row["method"])]
        task = target["task_manifest"].parent
        workspace = task / "runs/openspec/detect/workspace"
        _verify_initial_detect_workspace(task, "openspec", workspace)

        # Verify task.md matches deterministic render
        pub = read_json(task / "task.json")
        repo = f"{pub['repository']['owner']}/{pub['repository']['name']}"
        rendered = render_task_markdown(
            repository=repo, pr_id=pub["pr_id"], base_sha=pub["baseline"]["base_sha"],
            title=pub["title"], body=pub["body"],
            inline_issues=plan["inline_issues"], routed_spec=plan["routed_spec"],
            cache_record=cache_records[(repo, pub["pr_id"])],
        )
        assert (task / "experiment-inputs/task.md").read_bytes() == rendered["task_md"].encode("utf-8")

        # Verify prompt & workspace overlay
        binding = read_json(task / "openspec-routed.json")
        task_fv = bool(binding.get("task_fv_enabled", binding.get("fv_tools", False)))
        addendum = verify_workspace_and_prompt(task, workspace, "openspec", root)
        expected_prompt = detect_prompt("openspec", "testcase-v1")
        if row["group"] == "R2_b2_ti":
            assert (workspace / "test-intentions/manifest.json").is_file()
            expected_prompt += matched_material_prompt("B")
        else:
            assert not (workspace / "test-intentions").exists()
        expected_prompt += addendum
        prompt_key = f"{row['group']}_fv" if (task_fv and f"{row['group']}_fv" in plan["prompts"]) else row["group"]
        assert (root / plan["prompts"][prompt_key]["path"]).read_text(encoding="utf-8") == expected_prompt

        # Verify stages.detect_targets dry_run=True (zero model calls)
        dry = detect_targets(
            task_manifest=target["task_manifest"], method="openspec", run_id=target["run_id"],
            output=task / "runs/openspec/detect/executions" / target["run_id"] / "attempt-1",
            bench=bench, repository_root=root, dry_run=True, localization_protocol="testcase-v1",
        )
        assert dry["status"] == "DRY_RUN_READY" and dry["model_request_sent"] is False

        records.append({
            "group": row["group"], "task_id": row["task_id"], "pr": row["pr"],
            "inlined_issues": binding["inlined_issue_numbers"],
            "stage1_route": binding["readiness_score"]["stage1_route"] if binding.get("readiness_score") else None,
            "task_fv_enabled": task_fv,
            "score": binding["readiness_score"]["total_score"] if binding.get("readiness_score") else None,
            "dry_run": "DRY_RUN_READY",
            "status": "PASS",
        })
        selected.setdefault((row["group"], row["base_sha"], task_fv), (row, target, task_fv))

    write_json(output / "prepared-input-verification.json", {
        "status": "PASS", "targets": records, "target_count": len(records),
        "inline_issues": plan["inline_issues"], "routed_spec": plan["routed_spec"],
        "fv_enabled_targets": sum(1 for r in records if r["task_fv_enabled"]),
        "fv_gated_off_targets": sum(1 for r in records if not r["task_fv_enabled"]),
        "provider_requests": 0, "labels_read": False,
    })

    probe_items = list(selected.values())
    if max_probe_bases is not None:
        by_group: dict[str, list[tuple[dict[str, Any], dict[str, Any], bool]]] = {}
        for item in probe_items:
            by_group.setdefault(item[0]["group"], []).append(item)
        probe_items = [pair for g in plan["groups"] for pair in by_group.get(g, [])[:max_probe_bases]]

    fv_tools = bool(plan.get("fv_tools", False))
    fv_runtime_dir: Path | None = None
    if fv_tools:
        from batch.openspec_routed import _verify_fv_runtime_manifest
        fv_ref = plan["fv_runtime_manifest"]
        fv_runtime_dir = _verify_fv_runtime_manifest(root / fv_ref["path"])

    progress(output, "CONTAINER_PROBES_NO_MODELS", combinations=len(probe_items), fv_tools=fv_tools)
    with ThreadPoolExecutor(max_workers=3) as pool:
        probes = list(
            pool.map(
                lambda triple: _container_probe(
                    output,
                    triple[0],
                    triple[1],
                    plan["routed_spec"],
                    fv_tools=triple[2],
                    fv_runtime_dir=fv_runtime_dir if triple[2] else None,
                ),
                probe_items,
            )
        )
    if not all(
        r["returncode"] == 0
        and r["probe"].get("pass")
        and r["probe"].get("weights_verified")
        and (
            r["probe"].get("fv_tools_probe", {}).get("checked")
            if triple[2]
            else r["probe"].get("fv_tools_probe", {}).get("absent")
        )
        for r, triple in zip(probes, probe_items)
    ):
        failed = [r for r in probes if not (r["returncode"] == 0 and r["probe"].get("pass"))]
        raise ValueError(f"Container probe failed: {failed[:2]}")

    for _, target in targets.values():
        task = target["task_manifest"].parent
        _verify_initial_detect_workspace(task, "openspec", task / "runs/openspec/detect/workspace")
    check(output)
    write_json(output / "offline-acceptance.json", {
        "status": "PASS",
        "at": now(),
        "targets": len(records),
        "groups": plan["groups"],
        "container_combinations_probed": len(probes),
        "full_base_coverage": max_probe_bases is None,
        "execution_lock_sha256": sha(output / "execution-lock.json"),
        "provider_requests": 0,
        "credentials_mounted_in_probes": False,
    })
    progress(output, "READY_FOR_AUTHORIZED_RUN", targets=len(records), containers_probed=len(probes))


def status(output: Path) -> dict[str, Any]:
    plan = read_json(output / "plan.json")
    journal_path = output / "ledger.sqlite3"
    rows = Journal(journal_path).rows() if journal_path.exists() else {}
    return {
        "expected": plan["total_target_count"],
        "groups": plan["groups"],
        "states": dict(Counter(r["state"] for r in rows.values())),
        "terminal": sum(r["state"] in TERMINAL for r in rows.values()),
        "starts": sum(r["starts"] for r in rows.values()),
        "pending": plan["total_target_count"] - len(rows),
    }


def run(output: Path, *, authorize_live_models: bool = False) -> None:
    if not authorize_live_models:
        raise ValueError("Refusing live model run without explicit --authorize-live-models flag")
    plan, refs, targets = prepared(output)
    auth = read_json(output / "authorization.json")
    if (
        auth.get("status") != "AUTHORIZED_BY_USER"
        or auth.get("formal_execution_authorized") is not True
        or auth.get("plan_sha256") != sha(output / "plan.json")
    ):
        raise ValueError("authorization.json does not grant AUTHORIZED_BY_USER for this plan")
    acc = read_json(output / "offline-acceptance.json")
    if acc.get("status") != "PASS" or acc.get("execution_lock_sha256") != sha(output / "execution-lock.json"):
        raise ValueError("Valid offline-acceptance.json matching current execution-lock.json is required")

    root, bench = execution_environment(output)
    from batch.core import BatchError
    from batch.orchestrator import Ledger, _run_duration_lock
    from batch.stages import detect_targets

    with (output / "controller.lock").open("a") as controller, ExitStack() as stack:
        fcntl.flock(controller, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fields = Path(f"/proc/{os.getpid()}/stat").read_text(encoding="utf-8").split(") ", 1)[1].split()
        write_json(
            output / "workflow-process.json",
            {"pid": os.getpid(), "start_ticks": fields[19], "mode": "RUNNING_AUTHORIZED_OPENSPEC_ROUTED", "at": now()},
        )
        journal = Journal(output / "ledger.sqlite3")
        initial = journal.rows()
        if any(r["state"] == "DETECT_RUNNING" for r in initial.values()):
            raise ValueError("Interrupted DETECT_RUNNING target found; inspect manually before resuming")
        ledgers = {}
        for group, ref in refs.items():
            directory = Path(ref["manifest"]).parent
            stack.enter_context(_run_duration_lock(directory, ref["prepared_id"]))
            ledgers[group] = Ledger(directory / "ledger.jsonl", ref["prepared_id"], bench / "schemas/batch-ledger-event-v1.schema.json")

        pending_rows = [row for row in plan["targets"] if target_key(row) not in initial]
        work_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()
        for row in pending_rows:
            work_queue.put(row)
        # openspec-detect binds fixed Docker subnet 172.29.11.0/24; run strictly 1 openspec worker at a time.
        workers = 1 if plan.get("methods") == ["openspec"] else min(int(plan.get("max_parallel", 1)), max(1, len(pending_rows)))
        for _ in range(workers):
            work_queue.put(None)

        events: queue.Queue[tuple[str, Any, Any]] = queue.Queue()
        stopped = threading.Event()

        def worker() -> None:
            try:
                while not stopped.is_set():
                    row = work_queue.get()
                    if row is None:
                        return
                    _, target = targets[(row["group"], row["task_id"], row["method"])]
                    ack = threading.Event()
                    events.put(("start", row, ack))
                    while not ack.wait(1):
                        if stopped.is_set():
                            return
                    if not getattr(ack, "permitted", False):
                        return
                    destination = target["task_manifest"].parent / "runs/openspec/detect/executions" / target["run_id"] / "attempt-1"
                    try:
                        result = detect_targets(
                            task_manifest=target["task_manifest"], method="openspec", run_id=target["run_id"],
                            output=destination, bench=bench, repository_root=root,
                            dry_run=False, localization_protocol="testcase-v1",
                        )
                        events.put(("DETECT_SEALED", row, result))
                    except Exception as exc:
                        detail = exc.as_dict() if isinstance(exc, BatchError) else {"message": str(exc)}
                        logs = "\n".join(p.read_text(errors="replace") for p in (destination / "agent.jsonl", destination / "agent.stderr.log") if p.exists())
                        stop = refusal(logs + "\n" + json.dumps(detail))
                        if stop:
                            stopped.set()
                        events.put(("FAILED", row, {"error": detail, "stop_new_dispatch": stop}))
            finally:
                events.put(("finished", None, None))

        progress(output, "RUNNING_AUTHORIZED_OPENSPEC_ROUTED", pending=len(pending_rows), workers=workers)
        finished = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(worker) for _ in range(workers)]
            while finished < workers:
                try:
                    action, row, value = events.get(timeout=30)
                except queue.Empty:
                    print(json.dumps(status(output)), flush=True)
                    continue
                if action == "finished":
                    finished += 1
                    continue
                _, target = targets[(row["group"], row["task_id"], row["method"])]
                if action == "start":
                    if stopped.is_set():
                        detail = {"error": {"code": "DISPATCH_STOPPED"}, "formal_agent_started": False}
                        journal.terminal(target_key(row), "BLOCKED", detail)
                        ledgers[row["group"]].append("detect", target, "BLOCKED", 1, detail)
                        value.permitted = False
                        value.set()
                        continue
                    try:
                        check(output)
                        if sum(r["starts"] for r in journal.rows().values()) >= auth["target_limit"]:
                            raise ValueError("Authorized target limit reached")
                        journal.start(target_key(row))
                        for state in ("PLANNED", "PREFLIGHT_READY", "DETECT_RUNNING"):
                            ledgers[row["group"]].append("detect", target, state, 1, {"group": row["group"], "started": now()})
                    except BaseException:
                        stopped.set()
                        value.set()
                        raise
                    value.permitted = True
                    value.set()
                else:
                    journal.terminal(target_key(row), action, {"result": value})
                    ledgers[row["group"]].append("detect", target, action, 1, value)
                    print(json.dumps({"key": target_key(row), "state": action, "at": now()}), flush=True)
            for f in futures:
                f.result()

        for row in plan["targets"]:
            if target_key(row) in journal.rows():
                continue
            _, target = targets[(row["group"], row["task_id"], row["method"])]
            detail = {"error": {"code": "DISPATCH_STOPPED"}, "formal_agent_started": False}
            journal.terminal(target_key(row), "BLOCKED", detail)
            ledgers[row["group"]].append("detect", target, "BLOCKED", 1, detail)

        rows = journal.rows()
        if len(rows) != plan["total_target_count"] or any(r["state"] not in TERMINAL for r in rows.values()):
            raise ValueError("Terminal barrier failed")
        write_json(output / "terminal.json", {
            "targets": rows,
            "references": refs,
            "at": now(),
            "ledgers": {g: sha(Path(ref["manifest"]).parent / "ledger.jsonl") for g, ref in refs.items()},
        })
        progress(output, "ALL_TERMINAL_SCORING_ON_HOST")
        compare(output)


def _summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    positives = [r["testcase"] for r in rows if r["testcase"] is not None]
    tp = sum(m["tp"] for m in positives)
    fp = sum(m["fp"] for m in positives)
    fn = sum(m["fn"] for m in positives)
    no_pos_fp = sum(len(r["prediction"]["testcases"]) + len(r["prediction"]["invalid"]) for r in rows if r["status"] == "NO_POSITIVE_GOLD" and r["state"] in ("DETECT_SEALED", "EVALUATED"))
    return {
        "tasks": len(rows),
        "positive_tasks": len(positives),
        "completed": sum(r["state"] in ("DETECT_SEALED", "EVALUATED") for r in rows),
        "macro": {
            k: (sum(m[k] for m in positives) / len(positives) if positives else 0.0)
            for k in ("precision", "recall", "f1")
        },
        "micro_all": {
            "tp": tp, "fp": fp + no_pos_fp, "fn": fn,
            "precision": tp / (tp + fp + no_pos_fp) if (tp + fp + no_pos_fp) else 0.0,
            "recall": tp / (tp + fn) if (tp + fn) else 0.0,
            "f1": 2 * tp / (2 * tp + fp + no_pos_fp + fn) if (2 * tp + fp + no_pos_fp + fn) else 0.0,
        },
    }


def compare(output: Path) -> None:
    """Host-only scoring vs historical pure OpenSpec and frozen B2 OpenSpec."""
    terminal = read_json(output / "terminal.json")
    plan, refs, targets = prepared(output)
    if len(terminal["targets"]) != plan["total_target_count"] or any(r["state"] not in TERMINAL for r in terminal["targets"].values()):
        raise ValueError("All targets must reach terminal state before host scoring")
    root, bench = execution_environment(output)
    from batch.testcase_metrics import compute, validate

    report: dict[str, Any] = {"at": now(), "version": plan["version"], "groups": {}, "comparisons": {}}
    for group, ref in refs.items():
        assert sha(Path(ref["manifest"]).parent / "ledger.jsonl") == terminal["ledgers"][group]
        doc = compute(bench, ref["prepared_id"])
        validate(doc, bench)
        write_json(output / f"host-comparison/metrics-{group}.json", doc)

        # Attach readiness route metadata for stratified reporting
        by_route: dict[str, list[dict[str, Any]]] = {}
        task_ids = {r["task_id"] for r in doc["rows"]}
        for r in doc["rows"]:
            _, target = targets[(group, r["task_id"], r["method"])]
            binding = read_json(target["task_manifest"].parent / "openspec-routed.json")
            subtype = binding["readiness_score"]["completeness_subtype"] if binding.get("readiness_score") else "unscored"
            by_route.setdefault(subtype, []).append(r)

        report["groups"][group] = {
            "overall": _summarize_rows(doc["rows"]),
            "by_completeness_subtype": {k: _summarize_rows(v) for k, v in sorted(by_route.items())},
        }

        if group == "R1_pure" and PURE_HISTORICAL_METRICS.is_file():
            hist = read_json(PURE_HISTORICAL_METRICS)
            hist_os = [r for r in hist["rows"] if r["method"] == "openspec" and r["task_id"] in task_ids]
            hist_sum = _summarize_rows(hist_os)
            report["comparisons"]["R1_pure_vs_historical_pure_openspec"] = {
                "baseline": hist_sum["macro"],
                "routed": report["groups"][group]["overall"]["macro"],
                "delta": {k: report["groups"][group]["overall"]["macro"][k] - hist_sum["macro"][k] for k in ("precision", "recall", "f1")},
            }
        if group == "R2_b2_ti" and (B2_EXPERIMENT / "host-comparison/metrics-B2.json").exists():
            b2_doc = read_json(B2_EXPERIMENT / "host-comparison/metrics-B2.json")
            b2_os = [r for r in b2_doc["rows"] if r["method"] == "openspec" and r["task_id"] in task_ids]
            b2_sum = _summarize_rows(b2_os)
            report["comparisons"]["R2_b2_ti_vs_frozen_b2_openspec"] = {
                "baseline": b2_sum["macro"],
                "routed": report["groups"][group]["overall"]["macro"],
                "delta": {k: report["groups"][group]["overall"]["macro"][k] - b2_sum["macro"][k] for k in ("precision", "recall", "f1")},
            }
        v1_metrics = V1_EXPERIMENT / f"host-comparison/metrics-{group}.json"
        if plan["version"] != VERSION and v1_metrics.is_file():
            v1_doc = read_json(v1_metrics)
            v1_rows = [r for r in v1_doc["rows"] if r["task_id"] in task_ids]
            v1_sum = _summarize_rows(v1_rows)
            report["comparisons"][f"{group}_vs_openspec_routed_v1"] = {
                "baseline_v1": v1_sum["macro"],
                "current": report["groups"][group]["overall"]["macro"],
                "delta": {k: report["groups"][group]["overall"]["macro"][k] - v1_sum["macro"][k] for k in ("precision", "recall", "f1")},
            }

    results_name = f"results-{plan['version']}.json"
    write_json(output / "host-comparison" / results_name, report)
    write_json(output / "completion.json", {
        "status": "COMPLETE", "at": now(), "groups": plan["groups"],
        "targets": plan["total_target_count"],
        "results_sha256": sha(output / "host-comparison" / results_name),
    })
    progress(output, "COMPLETE", **status(output))


def parse_prs_arg(raw: str | None) -> list[int] | None:
    if not raw or raw == "all30":
        return None
    if raw == "pilot8":
        return list(PILOT8_PRS)
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def main(
    *,
    default_output: Path = DEFAULT_OUTPUT,
    default_fv_tools: bool = False,
    default_prs: str = "all30",
) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["setup", "prepare", "acceptance", "run", "compare", "status"])
    parser.add_argument("--output", type=Path, default=default_output)
    parser.add_argument("--groups", default="R1_pure,R2_b2_ti")
    parser.add_argument("--inline-issues", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--routed-spec", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--fv-tools", action=argparse.BooleanOptionalAction, default=default_fv_tools)
    parser.add_argument(
        "--fv-gate-policy",
        choices=("all", "stage1-route-gated-v1"),
        default="stage1-route-gated-v1",
        help="When --fv-tools is enabled: mount FV for all tasks or gate off 1B_SHORT_ANCHORED (stage1-route-gated-v1)",
    )
    parser.add_argument("--fv-runtime-dir", type=Path, default=Path(DEFAULT_FV_RUNTIME_DIR))
    parser.add_argument("--prs", default=default_prs, help="all30 | pilot8 | comma-separated PR IDs")
    parser.add_argument("--max-probe-bases", type=int, default=None)
    parser.add_argument("--authorize-live-models", action="store_true")
    args = parser.parse_args()

    if args.action == "setup":
        groups = tuple(g.strip() for g in args.groups.split(",") if g.strip())
        for g in groups:
            if g not in ALL_GROUPS:
                raise ValueError(f"Unknown group: {g}")
        setup(
            args.output,
            groups=groups,
            inline_issues=args.inline_issues,
            routed_spec=args.routed_spec,
            fv_tools=args.fv_tools,
            fv_gate_policy=args.fv_gate_policy,
            fv_runtime_dir=args.fv_runtime_dir,
            selected_prs=parse_prs_arg(args.prs),
        )
    elif args.action == "prepare":
        prepare(args.output)
    elif args.action == "acceptance":
        acceptance(args.output, max_probe_bases=args.max_probe_bases)
    elif args.action == "run":
        run(args.output, authorize_live_models=args.authorize_live_models)
    elif args.action == "compare":
        compare(args.output)
    elif args.action == "status":
        print(json.dumps(status(args.output), indent=2))


if __name__ == "__main__":
    main()
