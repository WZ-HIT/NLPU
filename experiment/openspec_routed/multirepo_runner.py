"""Multi-repository OpenSpec-Routed v2.4 / v3 orchestrator (250k rollout fuse, zero leakage).

Supports all 10 Python repositories (top-level and nested test layouts) using:
- Verified `.git`-stripped full base snapshots mounted read-only at `/workspace`
- `ti_toolkit` `full18` static TI bundles with strictly `Train-Only` fitted weights
- Pre-PR `< pr.createdAt` same-repo Issue enrichment + deterministic 0-10 Stage-1 Readiness Card
- Stage-1 gated `/run/fv-tools/fv.py` (`1B_SHORT_ANCHORED` disables FV; `1A`/`1C` enables FV)
- Portable `public_detect/contract.py` supporting both `tests/...` and `<pkg>/.../tests/...`
- Unified `250,000` rollout token safety fuse across `Train / Dev / ID-Test / OOD-Test`
- Non-overlapping Docker subnet pool (`10.244.<slot>.0/24`) for safe `max_parallel=3` execution
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import functools
import glob
import hashlib
import json
import os
from pathlib import Path
import queue
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tomllib
from typing import Any
import yaml

from .issue_enrichment import load_verified_issue_cache, render_task_markdown
from .model_profiles import (
    CLI_MODEL_PROFILE_CHOICES,
    DEFAULT_MODEL_PROFILE,
    MODEL_PROFILES,
    SUPPORTED_MODEL_PROFILES,
    ModelProfileSpec,
    resolve_model_profile,
    resolve_secret_file,
    verify_profile_bundle,
)
from .openspec_overlay import render_openspec_config_yaml, render_routed_prompt_overlay
from .openspec_v3_overlay import render_openspec_v3_config_yaml, render_v3_prompt_overlay
from .openspec_v4_overlay import render_openspec_v4_config_yaml, render_v4_prompt_overlay
from .openspec_v41_overlay import (
    render_openspec_v41_config_yaml,
    render_openspec_v42_config_yaml,
    render_v41_prompt_overlay,
    render_v42_prompt_overlay,
)
from .openspec_v43_overlay import (
    render_openspec_v43_config_yaml,
    render_openspec_v43_propose_skill_md,
    render_v43_prompt_overlay,
)
from .openspec_v44_overlay import (
    DETECT_DRIVEN_SCHEMA_NAME,
    render_detect_driven_schema_files,
    render_openspec_v44_config_yaml,
    render_openspec_v44_propose_skill_md,
    render_v44_prompt_overlay,
)
from .openspec_v45_overlay import (
    render_openspec_v45_config_yaml,
    render_openspec_v45_propose_skill_md,
    render_v45_detect_driven_schema_files,
    render_v45_prompt_overlay,
)
from .openspec_v46_overlay import (
    render_openspec_v46_config_yaml,
    render_openspec_v46_propose_skill_md,
    render_v46_detect_driven_schema_files,
    render_v46_prompt_overlay,
)

PROJECT = Path(__file__).resolve().parents[2]
BENCH = PROJECT / "sdd-bench/scrapy-sdd"
TI_TOOLKIT_SRC = PROJECT / "ti_toolkit/src"

AGENT_IMAGE = "scrapy-sdd-batch-agent:3857c6906b2da51e12ca6005434512b7704fd659"
PROXY_IMAGE = "haproxy@sha256:6343ce34a132a5dceaa24767d739df2bd519f8f7c1079ae39e4821334e8eb42e"
APPARMOR_PROFILE = "scrapy_sdd_codex_parent_11079cb1c85b"
FV_RUNTIME_DIR = Path("/data2/wangzuohit/NLPU-experiments/fv-phase0-20261130/fv-runtime-py311")
DEEPSEEK_SECRET_FILE = Path("/home/wangzuohit/.config/sdd-bench/deepseek-api-key")
V24_SCRAPY30_ROOT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v2.4-slim-full30-r2-20261201")
REFERENCE_SECURITY_TASK = V24_SCRAPY30_ROOT / "execution-root/sdd-bench/scrapy-sdd/batch/runs/round-9e66c2541a847b8b3e5b4228/tasks/scrapy__scrapy__pr8067"

ROLLOUT_LIMIT_TOKENS = 250_000
REMINDER_TOKENS = [25_000, 10_000]
TIMEOUT_SECONDS = 2700


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(value, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def ti_toolkit_material_prompt() -> str:
    """Exact bounded reader prompt matching `ti_toolkit` `fast10` standalone `read.py`."""
    return (
        " Public base test material is available at /workspace/test-intentions/README.md. "
        "Use `python3 /workspace/test-intentions/read.py search --query <TERM> --bounded` for ranked "
        "field-BM25 search across all existing repository tests (repeat `--query` for OR or add `--mode and`; "
        "continue via `--cursor <NEXT_CURSOR>`). Use `files` to list indexed test files, `menu '<TEST_ID>'` "
        "for field overview, `show '<TEST_ID>' --bounded` (core 10 fields: owner/dependencies/calls/assertions/mock/parameters), "
        "`match '<TEST_ID>' --ref /facts/calls` for targeted JSON-pointer evidence, and "
        "`source '<TEST_ID>' --repository /workspace --bounded` for verified source lines. "
        "Scores indicate lexical relevance only; verify task-to-method evidence in current base source. "
        "Do not dump raw `.ti.sqlite3` or manifests."
    )


def build_effective_prompt(
    *,
    fv_enabled: bool,
    with_ti: bool = True,
    spec_version: str = "v2.4",
    implicit_probe: bool = True,
    v4_spec_compiler: bool = True,
    v4_repo_graph: bool = True,
    v4_short_circuit: bool = True,
) -> str:
    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch import stages

    base = stages.detect_prompt("openspec", "testcase-v1")
    if spec_version in {"v4.6a", "v4.6b"}:
        assert "Use git grep, grep, find or python3 when rg is unavailable." in base
        base = base.replace(
            "Use git grep, grep, find or python3 when rg is unavailable.",
            "The workspace contains a read-only base snapshot with NO usable Git index or repository history: use grep -RInE, find, python3, and /workspace/test-intentions/read.py (do NOT run git grep/log/status/diff or rg).",
        )
        base = base.replace(
            "using python3 /run/sdd-public/decisions.py save --directory /workspace/openspec/changes --repository /workspace with one JSON record on stdin;",
            "using python3 /run/sdd-public/decisions.py save-batch --directory /workspace/openspec/changes --repository /workspace with a JSON array of records on stdin (or decisions.py save for a single update); record all selected methods plus genuinely source-expanded competitive exclusions — never log unexpanded lexical/weak hits;",
        )
    if with_ti:
        base += ti_toolkit_material_prompt()
    if spec_version in {"v4.6a", "v4.6b"}:
        base += render_v46_prompt_overlay(
            ablation=("A" if spec_version == "v4.6a" else "B"),
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4.5":
        base += render_v45_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4.4":
        base += render_v44_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4.3":
        base += render_v43_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4.2":
        base += render_v42_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4.1":
        base += render_v41_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
        )
    elif spec_version == "v4":
        base += render_v4_prompt_overlay(
            fv_tools=fv_enabled,
            spec_compiler=v4_spec_compiler,
            repo_graph_on=v4_repo_graph,
            short_circuit=v4_short_circuit,
        )
    elif spec_version == "v3":
        base += render_v3_prompt_overlay(fv_tools=fv_enabled, implicit_probe=implicit_probe)
    elif spec_version == "v2.4":
        base += render_routed_prompt_overlay(fv_tools=fv_enabled)
    else:
        raise ValueError(f"Unsupported spec_version: {spec_version}")
    return base


def _hardlink_or_copy_tree(src: Path, dst: Path) -> None:
    """Populate `dst` from `src` using fast same-filesystem hardlinks (0 extra bytes) or copy fallback."""
    src = src.resolve()
    for item in src.rglob("*"):
        rel = item.relative_to(src)
        if ".git" in rel.parts or "__pycache__" in rel.parts:
            continue
        target = dst / rel
        if item.is_symlink():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(os.readlink(item))
        elif item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(item, target)
            except OSError:
                shutil.copy2(item, target)


def _make_read_only_files(root: Path) -> None:
    for p in root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            p.chmod(stat.S_IMODE(p.stat().st_mode) & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)


def _copy_openspec_init_template(
    workspace: Path,
    planning_dir: Path,
    config_yaml_text: str,
    *,
    custom_propose_skill_text: str | None = None,
    custom_schema_files: dict[str, str] | None = None,
    custom_schema_name: str = DETECT_DRIVEN_SCHEMA_NAME,
) -> None:
    if custom_propose_skill_text is not None:
        skills_root = workspace / ".agents/skills"
        propose_dir = skills_root / "openspec-propose"
        propose_dir.mkdir(parents=True, exist_ok=True)
        target_marker = skills_root / ".openspec-target"
        target_marker.write_text("codex\n", encoding="utf-8")
        target_marker.chmod(0o644)
        propose_md = propose_dir / "SKILL.md"
        propose_md.write_text(custom_propose_skill_text, encoding="utf-8")
        propose_md.chmod(0o644)
    else:
        ref_root = REFERENCE_SECURITY_TASK / "runs/openspec/detect/workspace"
        src_skills = ref_root / ".agents/skills"
        assert src_skills.is_dir(), f"Missing OpenSpec init template dir: {src_skills}"
        for p in src_skills.rglob("*"):
            rel = p.relative_to(ref_root)
            dst = workspace / rel
            if p.is_dir():
                dst.mkdir(parents=True, exist_ok=True)
            elif p.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(p, dst)
                dst.chmod(0o644)
    if custom_schema_files is not None:
        schema_dir = workspace / "openspec/schemas" / custom_schema_name
        for rel_p, text in sorted(custom_schema_files.items()):
            out_p = schema_dir / rel_p
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_text(text, encoding="utf-8")
            out_p.chmod(0o644)
    (workspace / "openspec/changes/archive").mkdir(parents=True, exist_ok=True)
    (workspace / "openspec/specs").mkdir(parents=True, exist_ok=True)
    (workspace / "openspec/specs/.gitkeep").write_text("", encoding="utf-8")
    (workspace / "openspec/config.yaml").write_text(config_yaml_text, encoding="utf-8")
    (workspace / ".codex").mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (planning_dir / "archive").mkdir(parents=True, exist_ok=True)
    (planning_dir / "archive/.gitkeep").write_text("", encoding="utf-8")
    os.chmod(planning_dir / "archive", 0o777)


def ensure_ti_bundle(
    repo: str,
    base_sha: str,
    base_snapshot_path: Path,
    weights_file: Path,
    ti_bundles_root: Path,
) -> Path:
    repo_key = repo.replace("/", "__")
    bundle_dir = ti_bundles_root / repo_key / base_sha
    if (bundle_dir / "manifest.json").is_file():
        return bundle_dir
    if str(TI_TOOLKIT_SRC) not in sys.path:
        sys.path.insert(0, str(TI_TOOLKIT_SRC))
    from ti_toolkit.bundle import build_bundle, validate_bundle

    weights_doc = read_json(weights_file)
    weights = weights_doc["weights"] if "weights" in weights_doc else weights_doc
    build_bundle(
        base_snapshot_path,
        bundle_dir,
        mode="fast10",
        weights=weights,
        base_sha=base_sha,
        portable_test_discovery=True,
    )
    validate_bundle(bundle_dir)
    _make_read_only_files(bundle_dir)
    return bundle_dir


PORTABLE_STAGE_ENTRYPOINT = """#!/bin/sh
set -eu

case "${SDD_STAGE:-}" in
  detect|update) ;;
  *) echo "SDD_STAGE must be exactly detect or update" >&2; exit 64 ;;
esac

case "${SDD_TOOL:-}" in
  openspec|speckit|cc-sdd) ;;
  *) echo "SDD_TOOL must be exactly openspec, speckit, or cc-sdd" >&2; exit 64 ;;
esac

test "${HOME:-}" = /run/sdd-home || {
  echo "HOME must be a fresh /run/sdd-home tmpfs" >&2
  exit 65
}
test -d /workspace || {
  echo "/workspace mount missing" >&2
  exit 66
}
test -d /output && test -w /output || {
  echo "/output must be an independent writable stage output" >&2
  exit 66
}

python3 - <<'PY'
import os
import pathlib

stage = os.environ["SDD_STAGE"]

def readonly(path: str) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)

if stage == "detect":
    if not readonly("/workspace"):
        raise SystemExit("detect requires read-only mount: /workspace")
    ws = pathlib.Path("/workspace")
    if not any(ws.iterdir()):
        raise SystemExit("/workspace is empty")
    planning = {
        "openspec": "/workspace/openspec/changes",
        "speckit": "/workspace/specs",
        "cc-sdd": "/workspace/.kiro/specs",
    }[os.environ["SDD_TOOL"]]
    if readonly(planning) or not os.access(planning, os.W_OK):
        raise SystemExit(f"detect planning mount must be writable: {planning}")
if readonly("/run/sdd-home"):
    raise SystemExit("HOME must be writable tmpfs")
PY

mkdir -p "$HOME" "$XDG_CACHE_HOME" "$CODEX_HOME"
marker="$HOME/.sdd-stage-started"
( set -C; printf '%s\\n' "$SDD_STAGE:$SDD_TOOL:${SDD_RUN_ID:-unset}" > "$marker" ) 2>/dev/null || {
  echo "HOME is not fresh; refusing stage/session reuse" >&2
  exit 67
}

umask 077
exec "$@"
"""

PORTABLE_SITECUSTOMIZE = """\"\"\"Runtime guard: agent stages may inspect workspace files statically but may not run tests/installers or import pre-installed benchmark copies.\"\"\"

import importlib.abc
import os
import pathlib
import sys


class _ForbiddenAgentModule(importlib.abc.MetaPathFinder):
    blocked = {"pip", "pytest", "tox", "unittest"}
    benchmark_tops = {
        "scrapy", "requests", "requests_file", "pandas", "matplotlib",
        "mpl_toolkits", "pylab", "ansible", "django", "sklearn",
        "click", "fastapi", "networkx",
    }

    @staticmethod
    def _workspace_has_package(top: str) -> bool:
        for base in ("/workspace", "/workspace/src", "/workspace/lib"):
            p = pathlib.Path(base) / top
            if (p / "__init__.py").is_file() or p.with_suffix(".py").is_file():
                return True
        return False

    @staticmethod
    def _workspace_on_sys_path() -> bool:
        ws = pathlib.Path("/workspace")
        for entry in sys.path:
            try:
                resolved = pathlib.Path(entry or ".").resolve()
            except OSError:
                continue
            if resolved == ws or ws in resolved.parents:
                return True
        return False

    def find_spec(self, fullname, path=None, target=None):
        top = fullname.split(".", 1)[0]
        if os.environ.get("SDD_AGENT_NO_TESTS") == "1" and top in self.blocked:
            raise RuntimeError(f"agent-stage import forbidden by policy: {fullname}")
        if top in self.benchmark_tops:
            if not self._workspace_has_package(top) or not self._workspace_on_sys_path():
                raise ModuleNotFoundError(f"No module named '{top}'", name=top)
        return None


sys.meta_path.insert(0, _ForbiddenAgentModule())
"""


def render_task_compose(
    *,
    project_name: str,
    task_id: str,
    workspace_dir: Path,
    planning_dir: Path,
    task_input_dir: Path,
    output_dir: Path,
    runtime_dir: Path,
    public_detect_dir: Path,
    fv_tools_dir: Path | None,
    fv_runtime_dir: Path | None,
    seccomp_path: Path,
    haproxy_cfg_path: Path,
    entrypoint_path: Path,
    sitecustomize_path: Path,
    subnet_octet: int,
    masked_site_packages: list[str],
    include_secret: bool,
    model_profile: str = DEFAULT_MODEL_PROFILE,
    secret_file: Path | None = None,
    spec_version: str | None = None,
) -> dict[str, Any]:
    spec = resolve_model_profile(model_profile)
    subnet_prefix = f"10.244.{subnet_octet}."
    tmpfs_list = [
        "/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=1073741824",
        "/tmp:rw,nosuid,nodev,mode=1777,uid=1007,gid=1007,size=1073741824",
        "/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m",
    ]
    for mask_path in masked_site_packages:
        tmpfs_list.append(f"{mask_path}:ro,nosuid,nodev,noexec,mode=0555,size=1m")

    volumes = [
        {"type": "bind", "source": str(entrypoint_path), "target": "/usr/local/bin/sdd-stage-entrypoint", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(sitecustomize_path), "target": "/opt/sdd-policy/sitecustomize.py", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(workspace_dir), "target": "/workspace", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(output_dir), "target": "/output", "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(task_input_dir), "target": "/task-input", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / "config.toml"), "target": "/run/sdd-home/.codex/config.toml", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.config_filename), "target": f"/run/sdd-home/.codex/{spec.config_filename}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/run/sdd-home/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/home/bench/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(public_detect_dir), "target": "/run/sdd-public", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(planning_dir), "target": "/workspace/openspec/changes", "bind": {"create_host_path": False}},
    ]
    if fv_tools_dir is not None and fv_runtime_dir is not None:
        volumes.extend([
            {"type": "bind", "source": str(fv_tools_dir), "target": "/run/fv-tools", "read_only": True, "bind": {"create_host_path": False}},
            {"type": "bind", "source": str(fv_runtime_dir), "target": "/run/fv-runtime", "read_only": True, "bind": {"create_host_path": False}},
        ])

    agent_service: dict[str, Any] = {
        "profiles": ["openspec-detect"],
        "cap_drop": ["ALL"],
        "cpus": 4,
        "command": ["sleep", "infinity"],
        "environment": {
            "BASH_ENV": "/run/sdd-public/shell-env.sh",
            "CODEX_HOME": "/run/sdd-home/.codex",
            "HOME": "/run/sdd-home",
            "LANG": "C.UTF-8",
            "NPM_CONFIG_CACHE": "/run/sdd-home/.cache/npm",
            "PATH": "/opt/sdd-policy/bin:/opt/sdd-tools/bin:/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
            "PIP_CACHE_DIR": "/run/sdd-home/.cache/pip",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "/opt/sdd-policy",
            "PYTHONPYCACHEPREFIX": "/run/sdd-home/.cache/pycache",
            "PYTHONUNBUFFERED": "1",
            "SDD_AGENT_NO_TESTS": "1",
            "SDD_DETECT_DEADLINE_EPOCH": "${SDD_DETECT_DEADLINE_EPOCH:-0}",
            "SDD_RUN_ID": project_name,
            "SDD_RUNTIME_INSTALLS": "forbidden",
            "SDD_STAGE": "detect",
            "SDD_TOOL": "openspec",
            "TOX_WORK_DIR": "/run/sdd-home/.cache/tox",
            "UV_CACHE_DIR": "/run/sdd-home/.cache/uv",
            "XDG_CACHE_HOME": "/run/sdd-home/.cache",
            **(
                {
                    "SDD_NO_GIT_INDEX": "1",
                    "SDD_FV_CARD_MODE": "v46a" if spec_version == "v4.6a" else "v46b",
                    "SDD_FV_DECISIONS_DIR": "/workspace/openspec/changes",
                }
                if spec_version in {"v4.6a", "v4.6b"}
                else {}
            ),
        },
        "extra_hosts": [f"{spec.provider_host}={subnet_prefix}2"],
        "image": AGENT_IMAGE,
        "init": True,
        "labels": {"sdd.method": "openspec", "sdd.role": "agent", "sdd.stage": "detect", "sdd.task": task_id, "sdd.model_profile": spec.profile_name},
        "mem_limit": "8589934592",
        "memswap_limit": "8589934592",
        "networks": {"openspec-detect-private": {"ipv4_address": f"{subnet_prefix}3"}},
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
        agent_service["depends_on"] = {"openspec-detect-proxy": {"condition": "service_healthy", "required": True}}
        agent_service["secrets"] = [{"source": spec.secret_name, "target": spec.secret_target}]

    doc: dict[str, Any] = {
        "name": project_name,
        "services": {
            "openspec-detect-agent": agent_service,
            "openspec-detect-proxy": {
                "profiles": ["openspec-detect"],
                "cap_drop": ["ALL"],
                "cpus": 0.25,
                "healthcheck": {
                    "test": ["CMD", "haproxy", "-c", "-f", "/usr/local/etc/haproxy/haproxy.cfg"],
                    "timeout": "2s",
                    "interval": "2s",
                    "retries": 15,
                    "start_period": "1s",
                },
                "image": PROXY_IMAGE,
                "labels": {"sdd.method": "openspec", "sdd.role": "dedicated-proxy", "sdd.stage": "detect", "sdd.task": task_id},
                "mem_limit": "134217728",
                "memswap_limit": "134217728",
                "networks": {
                    "openspec-detect-private": {"ipv4_address": f"{subnet_prefix}2"},
                    "openspec-detect-uplink": {"gw_priority": 100},
                },
                "pids_limit": 64,
                "platform": "linux/amd64",
                "pull_policy": "never",
                "read_only": True,
                "restart": "no",
                "security_opt": ["no-new-privileges:true"],
                "tmpfs": [
                    "/run:rw,nosuid,nodev,noexec,mode=0755,size=16777216",
                    "/tmp:rw,nosuid,nodev,noexec,mode=1777,size=16777216",
                ],
                "user": "99:99",
                "volumes": [
                    {"type": "bind", "source": str(haproxy_cfg_path), "target": "/usr/local/etc/haproxy/haproxy.cfg", "read_only": True, "bind": {"create_host_path": False}}
                ],
            },
        },
        "networks": {
            "openspec-detect-private": {
                "name": f"{project_name}_private",
                "driver": "bridge",
                "ipam": {"config": [{"subnet": f"{subnet_prefix}0/24"}]},
                "internal": True,
            },
            "openspec-detect-uplink": {
                "name": f"{project_name}_uplink",
                "driver": "bridge",
                "ipam": {"config": [{"subnet": f"10.246.{subnet_octet}.0/24"}]},
            },
        },
    }
    if include_secret:
        eff_secret = secret_file if secret_file is not None else resolve_secret_file(spec)
        doc["secrets"] = {
            spec.secret_name: {
                "name": f"{project_name}_{spec.secret_name}",
                "file": str(eff_secret),
            }
        }
    return doc


BENCHMARK_MASK_PREFIXES: tuple[str, ...] = (
    "scrapy",
    "requests",
    "requests_file",
    "pandas",
    "matplotlib",
    "mpl_toolkits",
    "pylab",
    "ansible",
    "ansible_test",
    "django",
    "sklearn",
    "scikit_learn",
    "click",
    "fastapi",
    "networkx",
)


@functools.lru_cache(maxsize=4)
def _detect_masked_benchmark_paths_for_image(agent_image: str) -> tuple[str, ...]:
    img_tag_hash = hashlib.sha256(agent_image.encode("utf-8")).hexdigest()[:16]
    cache_file = Path("/tmp") / f"nlpu-masked-bench-paths-{img_tag_hash}.json"
    if cache_file.is_file():
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            if isinstance(cached, list) and all(isinstance(x, str) for x in cached) and cached:
                return tuple(cached)
        except Exception:
            pass

    scan_code = (
        "import glob, json, os\n"
        f"prefixes = {BENCHMARK_MASK_PREFIXES!r}\n"
        "hits = []\n"
        "scan_roots = ['/opt'] + sorted(glob.glob('/usr/local/lib/python*')) + sorted(glob.glob('/usr/lib/python*'))\n"
        "for scan_root in scan_roots:\n"
        "    if not os.path.isdir(scan_root):\n"
        "        continue\n"
        "    for root, dirs, _files in os.walk(scan_root):\n"
        "        if root in ('/opt/sdd-tools', '/opt/agent') or root.startswith(('/opt/sdd-tools/', '/opt/agent/')):\n"
        "            dirs[:] = []\n"
        "            continue\n"
        "        base = os.path.basename(root).lower()\n"
        "        matched = base == 'scrapy-source' or any(\n"
        "            base == p or base.startswith(p + '-') or base.startswith(p + '.')\n"
        "            for p in prefixes\n"
        "        )\n"
        "        if matched:\n"
        "            hits.append(root)\n"
        "            dirs[:] = []\n"
        "hits = sorted(set(hits))\n"
        "collapsed = []\n"
        "for h in hits:\n"
        "    if not any(h.startswith(parent + '/') for parent in collapsed):\n"
        "        collapsed.append(h)\n"
        "print(json.dumps(collapsed))\n"
    )
    cname = f"nlpu-mask-scan-{os.getpid()}-{int(time.time() * 1000) % 100000}"
    try:
        res = subprocess.run(
            [
                "docker", "run", "--name", cname, "--network", "none",
                "--entrypoint", "python3",
                agent_image, "-c", scan_code,
            ],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    finally:
        subprocess.Popen(
            ["docker", "rm", "-f", cname],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    paths = list(json.loads(res.stdout.strip()))
    try:
        cache_file.write_text(json.dumps(paths), encoding="utf-8")
    except OSError:
        pass
    return tuple(paths)


def detect_masked_benchmark_paths() -> list[str]:
    """Recursively discover all pre-installed/vendored directories of the 10 benchmark packages inside AGENT_IMAGE.

    Covers top-level `site-packages`, `/opt/scrapy-source`, and nested vendored copies such as
    `site-packages/pip/_vendor/requests`. Excludes `/opt/sdd-tools` (masked as a root tmpfs in
    Native/v5 runs, while preserved for `vanilla-speckit` CLI dependencies). Collapses child
    directories under already-masked parent directories so Docker tmpfs mounts never overlap.
    """
    return list(_detect_masked_benchmark_paths_for_image(AGENT_IMAGE))


def detect_masked_scrapy_paths() -> list[str]:
    """Backward-compatible entry point returning all 10-repo masked container directories."""
    return detect_masked_benchmark_paths()


def prepare_split_run(
    *,
    data_root: Path,
    split_name: str,
    output_dir: Path,
    with_ti: bool = True,
    fv_gate_policy: str = "stage1-route-gated-v1",
    spec_version: str = "v2.4",
    implicit_probe: bool = True,
    subset_mode: str = "active",
    v4_spec_compiler: bool = True,
    v4_repo_graph: bool = True,
    v4_short_circuit: bool = True,
    skill_mode: str = "auto",
    model_profile: str = DEFAULT_MODEL_PROFILE,
) -> dict[str, Any]:
    spec = resolve_model_profile(model_profile)
    if spec_version not in {"v2.4", "v3", "v4", "v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6a", "v4.6b"}:
        raise ValueError(f"Unsupported spec_version: {spec_version}")
    if skill_mode not in {"auto", "v4.6a-detect", "v4.6b-detect", "v4.5-detect", "v4.4-detect", "v4.3-detect", "vanilla"}:
        raise ValueError(f"Unsupported skill_mode: {skill_mode}")
    if skill_mode == "auto":
        if spec_version == "v4.6a":
            eff_skill_mode = "v4.6a-detect"
        elif spec_version == "v4.6b":
            eff_skill_mode = "v4.6b-detect"
        elif spec_version == "v4.5":
            eff_skill_mode = "v4.5-detect"
        elif spec_version == "v4.4":
            eff_skill_mode = "v4.4-detect"
        elif spec_version == "v4.3":
            eff_skill_mode = "v4.3-detect"
        else:
            eff_skill_mode = "vanilla"
    else:
        eff_skill_mode = skill_mode
    eff_schema_mode = DETECT_DRIVEN_SCHEMA_NAME if spec_version in {"v4.4", "v4.5", "v4.6a", "v4.6b"} else "spec-driven"
    if subset_mode not in {"active", "negative", "full"}:
        raise ValueError(f"Unsupported subset_mode: {subset_mode}")
    if output_dir.exists():
        raise ValueError(f"Output directory already exists: {output_dir}")
    split_manifest = read_json(data_root / "split-manifest.json")
    issue_cache = load_verified_issue_cache(data_root / "ten-repo-enriched-prs.jsonl")
    weights_file = data_root / "train-only-ti-weights.json"
    assert weights_file.is_file(), f"Missing {weights_file}"

    active_rows = [
        r for r in split_manifest["records"]
        if r["split"] == split_name
        and (
            (subset_mode == "active" and r["active"] is True)
            or (subset_mode == "negative" and r["active"] is False)
            or (subset_mode == "full")
        )
    ]
    assert active_rows, f"No rows found for split={split_name}, subset_mode={subset_mode}"

    output_dir.mkdir(parents=True)
    exec_root = output_dir / "execution-root"
    runtime_dst = exec_root / "runtime"
    src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
    shutil.copytree(src_runtime, runtime_dst)

    # Upgrade rollout token safety fuse to 250,000 uniformly across Train/Dev/Test
    cfg_toml_path = runtime_dst / "config.toml"
    cfg_toml_text = cfg_toml_path.read_text(encoding="utf-8")
    assert "limit_tokens = 100000" in cfg_toml_text
    cfg_toml_text = cfg_toml_text.replace("limit_tokens = 100000", f"limit_tokens = {ROLLOUT_LIMIT_TOKENS}")
    cfg_toml_path.write_text(cfg_toml_text, encoding="utf-8")
    parsed_toml = tomllib.loads(cfg_toml_path.read_text(encoding="utf-8"))
    assert parsed_toml["features"]["rollout_budget"]["limit_tokens"] == ROLLOUT_LIMIT_TOKENS
    assert parsed_toml["features"]["rollout_budget"]["reminder_at_remaining_tokens"] == REMINDER_TOKENS
    profile_bundle_audit = verify_profile_bundle(spec, runtime_dst, BENCH)

    public_detect_dst = exec_root / "public_detect"
    shutil.copytree(BENCH / "batch/public_detect", public_detect_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    _make_read_only_files(public_detect_dst)

    fv_tools_dst = exec_root / "public_fv"
    shutil.copytree(BENCH / "batch/public_fv", fv_tools_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    _make_read_only_files(fv_tools_dst)

    sec_dir = exec_root / "security"
    sec_dir.mkdir(parents=True)
    shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
    shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
    ep_file = sec_dir / "sdd-stage-entrypoint"
    ep_file.write_text(PORTABLE_STAGE_ENTRYPOINT, encoding="utf-8")
    ep_file.chmod(0o555)
    sc_file = sec_dir / "sitecustomize.py"
    sc_file.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
    sc_file.chmod(0o444)
    _make_read_only_files(sec_dir)

    masked_paths = detect_masked_scrapy_paths()
    ti_bundles_root = data_root / "ti-bundles-fast10"

    effective_implicit_probe = bool(implicit_probe) if spec_version == "v3" else False
    eff_v4_compiler = bool(v4_spec_compiler) if spec_version in {"v4", "v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6a", "v4.6b"} else False
    eff_v4_graph = bool(v4_repo_graph) if spec_version in {"v4", "v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6a", "v4.6b"} else False
    eff_v4_short = bool(v4_short_circuit) if spec_version == "v4" else False

    skill_v1_text: str | None = None
    skill_fv_text: str | None = None
    custom_schema_files: dict[str, str] | None = None
    if eff_skill_mode in {"v4.6a-detect", "v4.6b-detect"}:
        v46_arm = "A" if eff_skill_mode == "v4.6a-detect" else "B"
        skill_v1_text = render_openspec_v46_propose_skill_md(
            ablation=v46_arm, fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        skill_fv_text = render_openspec_v46_propose_skill_md(
            ablation=v46_arm, fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif eff_skill_mode == "v4.5-detect":
        skill_v1_text = render_openspec_v45_propose_skill_md(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        skill_fv_text = render_openspec_v45_propose_skill_md(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif eff_skill_mode == "v4.4-detect":
        skill_v1_text = render_openspec_v44_propose_skill_md(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        skill_fv_text = render_openspec_v44_propose_skill_md(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif eff_skill_mode == "v4.3-detect":
        skill_v1_text = render_openspec_v43_propose_skill_md(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        skill_fv_text = render_openspec_v43_propose_skill_md(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    if eff_schema_mode == DETECT_DRIVEN_SCHEMA_NAME:
        if spec_version in {"v4.6a", "v4.6b"}:
            custom_schema_files = render_v46_detect_driven_schema_files(
                ablation=("A" if spec_version == "v4.6a" else "B")
            )
        elif spec_version == "v4.5":
            custom_schema_files = render_v45_detect_driven_schema_files()
        else:
            custom_schema_files = render_detect_driven_schema_files()

    if spec_version in {"v4.6a", "v4.6b"}:
        v46_arm_cfg = "A" if spec_version == "v4.6a" else "B"
        cfg_v1_text = render_openspec_v46_config_yaml(
            ablation=v46_arm_cfg, fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v46_config_yaml(
            ablation=v46_arm_cfg, fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4.5":
        cfg_v1_text = render_openspec_v45_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v45_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4.4":
        cfg_v1_text = render_openspec_v44_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v44_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4.3":
        cfg_v1_text = render_openspec_v43_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v43_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4.2":
        cfg_v1_text = render_openspec_v42_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v42_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4.1":
        cfg_v1_text = render_openspec_v41_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
        cfg_fv_text = render_openspec_v41_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph
        )
    elif spec_version == "v4":
        cfg_v1_text = render_openspec_v4_config_yaml(
            fv_tools=False, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph, short_circuit=eff_v4_short
        )
        cfg_fv_text = render_openspec_v4_config_yaml(
            fv_tools=True, spec_compiler=eff_v4_compiler, repo_graph_on=eff_v4_graph, short_circuit=eff_v4_short
        )
    elif spec_version == "v3":
        cfg_v1_text = render_openspec_v3_config_yaml(fv_tools=False, implicit_probe=effective_implicit_probe)
        cfg_fv_text = render_openspec_v3_config_yaml(fv_tools=True, implicit_probe=effective_implicit_probe)
    else:
        cfg_v1_text = render_openspec_config_yaml(fv_tools=False)
        cfg_fv_text = render_openspec_config_yaml(fv_tools=True)
    assert len(cfg_v1_text.encode("utf-8")) <= 9200, "openspec-config-v1.yaml exceeded 9,200 B cap"
    assert len(cfg_fv_text.encode("utf-8")) <= 9200, "openspec-config-fv.yaml exceeded 9,200 B cap"

    prompt_v1_text = build_effective_prompt(
        fv_enabled=False,
        with_ti=with_ti,
        spec_version=spec_version,
        implicit_probe=effective_implicit_probe,
        v4_spec_compiler=eff_v4_compiler,
        v4_repo_graph=eff_v4_graph,
        v4_short_circuit=eff_v4_short,
    )
    prompt_fv_text = build_effective_prompt(
        fv_enabled=True,
        with_ti=with_ti,
        spec_version=spec_version,
        implicit_probe=effective_implicit_probe,
        v4_spec_compiler=eff_v4_compiler,
        v4_repo_graph=eff_v4_graph,
        v4_short_circuit=eff_v4_short,
    )

    (exec_root / "prompts").mkdir(parents=True)
    (exec_root / "prompts/prompt-v1.txt").write_text(prompt_v1_text, encoding="utf-8")
    (exec_root / "prompts/prompt-fv.txt").write_text(prompt_fv_text, encoding="utf-8")
    (exec_root / "prompts/openspec-config-v1.yaml").write_text(cfg_v1_text, encoding="utf-8")
    (exec_root / "prompts/openspec-config-fv.yaml").write_text(cfg_fv_text, encoding="utf-8")
    if skill_v1_text is not None and skill_fv_text is not None:
        (exec_root / "prompts/openspec-propose-SKILL-v1.md").write_text(skill_v1_text, encoding="utf-8")
        (exec_root / "prompts/openspec-propose-SKILL-fv.md").write_text(skill_fv_text, encoding="utf-8")
    if custom_schema_files is not None:
        for rel_p, text in sorted(custom_schema_files.items()):
            sp_out = exec_root / "prompts/schemas" / DETECT_DRIVEN_SCHEMA_NAME / rel_p
            sp_out.parent.mkdir(parents=True, exist_ok=True)
            sp_out.write_text(text, encoding="utf-8")

    targets_to_run = []
    reused_targets = []
    locked_files: dict[str, str] = {}

    for idx, row in enumerate(active_rows, 1):
        tid = row["task_id"]
        repo = row["repo"]
        pr_id = int(row["pr_id"])
        base_sha = row["base_sha"]

        if spec_version == "v2.4" and spec.allow_reuse_sealed_v24 and row.get("v24_status") == "REUSE_SEALED_V24":
            reused_targets.append({
                "task_id": tid,
                "repo": repo,
                "pr_id": pr_id,
                "base_sha": base_sha,
                "source_experiment": str(V24_SCRAPY30_ROOT),
                "stage1_route": row["stage1_route"],
            })
            continue

        cache_rec = issue_cache[(repo, pr_id)]
        rendered = render_task_markdown(
            repository=repo,
            pr_id=pr_id,
            base_sha=base_sha,
            title=cache_rec["title"],
            body=cache_rec["body"],
            inline_issues=True,
            routed_spec=True,
            cache_record=cache_rec,
        )
        route = rendered["readiness_score"]["stage1_route"]
        fv_enabled = (route != "1B_SHORT_ANCHORED") if fv_gate_policy == "stage1-route-gated-v1" else True
        mount_fv_tools = bool(fv_enabled or effective_implicit_probe or eff_v4_compiler or eff_v4_short)

        t_dir = output_dir / "tasks" / tid
        ws_dir = t_dir / "workspace"
        plan_dir = t_dir / "planning-artifacts"
        inp_dir = t_dir / "experiment-inputs"
        out_attempt_dir = t_dir / "output"
        for d in (ws_dir, plan_dir, inp_dir, out_attempt_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(plan_dir, 0o777)
        os.chmod(out_attempt_dir, 0o777)

        base_snap = Path(row["base_snapshot_path"])
        assert base_snap.is_dir(), f"Missing base snapshot {base_snap} for {tid}"
        _hardlink_or_copy_tree(base_snap, ws_dir)
        _copy_openspec_init_template(
            ws_dir,
            plan_dir,
            cfg_fv_text if fv_enabled else cfg_v1_text,
            custom_propose_skill_text=(skill_fv_text if fv_enabled else skill_v1_text),
            custom_schema_files=custom_schema_files,
        )

        if with_ti:
            bundle = ensure_ti_bundle(repo, base_sha, base_snap, weights_file, ti_bundles_root)
            _hardlink_or_copy_tree(bundle, ws_dir / "test-intentions")
        _make_read_only_files(ws_dir)

        task_md_path = inp_dir / "task.md"
        task_md_path.write_text(rendered["task_md"], encoding="utf-8")
        _make_read_only_files(inp_dir)

        prompt_path = t_dir / "prompt.txt"
        prompt_path.write_text(prompt_fv_text if fv_enabled else prompt_v1_text, encoding="utf-8")

        locked_files[str(task_md_path.relative_to(output_dir))] = sha256_file(task_md_path)
        locked_files[str(prompt_path.relative_to(output_dir))] = sha256_file(prompt_path)

        targets_to_run.append({
            "order": len(targets_to_run) + 1,
            "task_id": tid,
            "repo": repo,
            "pr_id": pr_id,
            "base_sha": base_sha,
            "stage1_route": route,
            "fv_enabled": fv_enabled,
            "mount_fv_tools": mount_fv_tools,
            "task_dir": str(t_dir),
            "task_md_sha256": sha256_file(task_md_path),
            "prompt_sha256": sha256_file(prompt_path),
        })

    for p in exec_root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            locked_files[str(p.relative_to(output_dir))] = sha256_file(p)

    if spec_version in {"v4.6a", "v4.6b"}:
        version_tag = (
            f"openspec-routed-{spec_version}-{eff_schema_mode}-skill-{eff_skill_mode}-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-250k"
        )
    elif spec_version == "v4.5":
        version_tag = (
            f"openspec-routed-v4.4-{eff_schema_mode}-skill-{eff_skill_mode}-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-250k"
        )
    elif spec_version == "v4.3":
        version_tag = (
            f"openspec-routed-v4.3-detect-skill-{eff_skill_mode}-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-250k"
        )
    elif spec_version == "v4.2":
        version_tag = (
            f"openspec-routed-v4.2-detect-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-250k"
        )
    elif spec_version == "v4.1":
        version_tag = (
            f"openspec-routed-v4.1-detect-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-250k"
        )
    elif spec_version == "v4":
        version_tag = (
            f"openspec-routed-v4-c{int(eff_v4_compiler)}-g{int(eff_v4_graph)}-s{int(eff_v4_short)}-250k"
        )
    elif spec_version == "v2.4":
        version_tag = "openspec-routed-v2.4-multirepo-250k"
    else:
        version_tag = (
            "openspec-routed-v3-full-multirepo-250k"
            if effective_implicit_probe
            else "openspec-routed-v3-norm-only-multirepo-250k"
        )
    if spec.profile_name != DEFAULT_MODEL_PROFILE:
        version_tag = f"{version_tag}-{spec.profile_name}"
    plan = {
        "version": version_tag,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "model_provider": spec.provider_name,
        "provider_host": spec.provider_host,
        "model_reasoning_effort": spec.reasoning_effort,
        "model_bundle_audit": profile_bundle_audit,
        "spec_version": spec_version,
        "v46_ablation": ("A" if spec_version == "v4.6a" else ("B" if spec_version == "v4.6b" else None)),
        "skill_mode": eff_skill_mode,
        "schema_mode": eff_schema_mode,
        "subset_mode": subset_mode,
        "implicit_probe": effective_implicit_probe,
        "v4_spec_compiler": eff_v4_compiler,
        "v4_repo_graph": eff_v4_graph,
        "v4_short_circuit": eff_v4_short,
        "created_at": now_utc(),
        "split": split_name,
        "with_ti": with_ti,
        "fv_gate_policy": fv_gate_policy,
        "rollout_per_target": ROLLOUT_LIMIT_TOKENS,
        "reminder_remaining": REMINDER_TOKENS,
        "timeout_seconds": TIMEOUT_SECONDS,
        "max_parallel": 3,
        "formal_attempts": 1,
        "masked_site_packages": masked_paths,
        "active_total": len(active_rows),
        "reused_sealed_count": len(reused_targets),
        "pending_run_count": len(targets_to_run),
        "reused_targets": reused_targets,
        "targets": targets_to_run,
        "split_manifest_sha256": sha256_file(data_root / "split-manifest.json"),
        "train_only_weights_sha256": sha256_file(weights_file),
    }
    write_json(output_dir / "plan.json", plan)
    write_json(output_dir / "execution-lock.json", {"plan_sha256": sha256_file(output_dir / "plan.json"), "files": locked_files})
    write_json(output_dir / "authorization.json", {
        "status": "PREPARATION_ONLY",
        "formal_execution_authorized": False,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "split": split_name,
        "target_limit": len(targets_to_run),
        "rollout_per_target": ROLLOUT_LIMIT_TOKENS,
        "plan_sha256": sha256_file(output_dir / "plan.json"),
    })
    return plan


PROBE_SCRIPT_INSIDE = r'''
import json, os, pathlib, subprocess, sys
sys.dont_write_bytecode = True
sys.path.insert(0, "/run/sdd-public")
from probe import probe
import contract

planning = "/workspace/openspec/changes"
res = probe("openspec", planning)
assert res["pass"], f"public_detect probe failed: {res}"
assert not pathlib.Path("/run/secrets/deepseek_api_key").exists()
expected_secret_path = os.environ.get("EXPECTED_SECRET_PATH")
if expected_secret_path:
    assert not pathlib.Path(expected_secret_path).exists(), f"Secret unexpectedly mounted: {expected_secret_path}"
expected_cfg = os.environ.get("EXPECTED_CONFIG_FILENAME", "deepseek-flash.config.toml")
expected_cat = os.environ.get("EXPECTED_CATALOG_RELPATH", "model-catalogs/deepseek-flash/models.json")
assert pathlib.Path("/run/sdd-home/.codex/config.toml").is_file()
assert pathlib.Path(f"/run/sdd-home/.codex/{expected_cfg}").is_file(), f"Missing mounted profile: {expected_cfg}"
assert pathlib.Path(f"/run/sdd-home/.codex/{expected_cat}").is_file(), f"Missing mounted catalog in CODEX_HOME: {expected_cat}"
assert pathlib.Path(f"/home/bench/.codex/{expected_cat}").is_file(), f"Missing mounted catalog in /home/bench: {expected_cat}"
assert not pathlib.Path("/data2/wangzuohit/NLPU-experiments").exists()

# Check site-packages scrapy mask & test-runner block
for p in json.loads(os.environ["EXPECTED_MASKED_PATHS"]):
    mp = pathlib.Path(p)
    assert mp.is_dir() and not list(mp.iterdir()), f"Unmasked site-package: {p}"

if os.environ.get("EXPECTED_REPO") != "scrapy/scrapy":
    imp_sc = subprocess.run(["python3", "-c", "import scrapy"], cwd="/workspace", capture_output=True, text=True)
    assert imp_sc.returncode != 0, "scrapy unexpectedly importable in non-scrapy repo!"

deny_cli = subprocess.run(["/bin/bash", "-lc", "pytest --version"], cwd="/workspace", env=dict(os.environ, BASH_ENV="/run/sdd-public/shell-env.sh"), capture_output=True, text=True)
assert deny_cli.returncode == 126, f"pytest CLI not blocked: {deny_cli.returncode} {deny_cli.stderr}"
deny_imp = subprocess.run(["python3", "-c", "import pytest"], cwd="/workspace", capture_output=True, text=True)
assert deny_imp.returncode != 0 and "forbidden by policy" in deny_imp.stderr, f"import pytest not blocked: {deny_imp.stderr}"
codex_v = subprocess.run(["codex", "--version"], cwd="/workspace", capture_output=True, text=True, check=True)
assert codex_v.stdout.strip(), "codex --version empty"

# Check OpenSpec 1.12.0 instructions & optional v4.3/v4.4/v4.5/v4.6 Detect skill pruning + detect-driven schema
v43_skill_expect = os.environ.get("EXPECT_V43_SKILL") == "1"
v44_schema_expect = os.environ.get("EXPECT_V44_SCHEMA") == "1"
v46_ablation_expect = os.environ.get("EXPECT_V46_ABLATION", "")
if v43_skill_expect:
    propose_md = pathlib.Path("/workspace/.agents/skills/openspec-propose/SKILL.md")
    assert propose_md.is_file(), "Missing custom openspec-propose/SKILL.md"
    sk_txt = propose_md.read_text(encoding="utf-8")
    assert any(
        tag in sk_txt
        for tag in ("1.0-detect-v4.3", "1.0-detect-v4.4", "1.0-detect-v4.5", "1.0-detect-v4.6a", "1.0-detect-v4.6b")
    ), "SKILL.md missing custom detect version tag"
    for pruned in ("openspec-explore", "openspec-apply-change", "openspec-archive-change", "openspec-sync-specs", "openspec-update-change"):
        assert not (pathlib.Path("/workspace/.agents/skills") / pruned).exists(), f"Unpruned distraction skill: {pruned}"

if v46_ablation_expect in ("A", "B"):
    env_git = dict(os.environ, BASH_ENV="/run/sdd-public/shell-env.sh")
    gv = subprocess.run(["/bin/bash", "-lc", "git --version"], cwd="/workspace", env=env_git, capture_output=True, text=True)
    assert gv.returncode == 0 and "git version" in gv.stdout.lower(), f"git --version broke under SDD_NO_GIT_INDEX: {gv}"
    gg = subprocess.run(["/bin/bash", "-lc", "git grep test"], cwd="/workspace", env=env_git, capture_output=True, text=True)
    assert gg.returncode == 2 and "no usable git index" in gg.stderr.lower(), f"git grep not blocked cleanly: {gg}"
    gg_pipe = subprocess.run(["/bin/bash", "-lc", "git grep test | head -5"], cwd="/workspace", env=env_git, capture_output=True, text=True)
    assert "no usable git index" in gg_pipe.stderr.lower() and gg_pipe.stdout == "", f"piped git grep leaked/silenced: {gg_pipe}"

cname = "probe-check"
cdir = pathlib.Path(planning) / cname
env = dict(os.environ, BASH_ENV="/run/sdd-public/shell-env.sh")
try:
    if v44_schema_expect:
        sv = subprocess.run(["/bin/bash", "-lc", "openspec schema validate detect-driven"], cwd="/workspace", env=env, capture_output=True, text=True, check=True)
        assert "is valid" in (sv.stdout + sv.stderr), f"detect-driven schema validate failed: {sv.stdout} {sv.stderr}"
    r1 = subprocess.run(["/bin/bash", "-lc", f"openspec new change {cname}"], cwd="/workspace", env=env, capture_output=True, text=True, check=True)
    r2 = subprocess.run(["/bin/bash", "-lc", f"openspec instructions proposal --change {cname} --json"], cwd="/workspace", env=env, capture_output=True, text=True, check=True)
    inst = json.loads(r2.stdout)
    assert any(
        hdr in inst["context"]
        for hdr in ("Stage 1: Requirement Completeness Route", "Stage-1 Completeness Route", "Two-Stage Routing")
    ), f"Unexpected context header in instructions proposal: {inst['context'][:200]}"
    if v44_schema_expect:
        assert inst["schemaName"] == "detect-driven", f"Expected detect-driven schemaName, got {inst.get('schemaName')}"
        r_st = subprocess.run(["/bin/bash", "-lc", f"openspec status --change {cname} --json"], cwd="/workspace", env=env, capture_output=True, text=True, check=True)
        st_doc = json.loads(r_st.stdout)
        art_ids = [a["id"] for a in st_doc["artifacts"]]
        assert art_ids == ["proposal", "specs", "tasks"], f"Expected design node physically deleted, got {art_ids}"
        r_tk = subprocess.run(["/bin/bash", "-lc", f"openspec instructions tasks --change {cname} --json"], cwd="/workspace", env=env, capture_output=True, text=True, check=True)
        tk_doc = json.loads(r_tk.stdout)
        assert "Mode-A" in tk_doc["instruction"] and "design.md" not in tk_doc["instruction"]
finally:
    if cdir.exists():
        import shutil
        shutil.rmtree(cdir, ignore_errors=True)

# Check ti_toolkit read.py & portable contract.py on nested/top-level tests
ti_files = subprocess.run(["python3", "/workspace/test-intentions/read.py", "files"], cwd="/workspace", capture_output=True, text=True, check=True)
files_doc = json.loads(ti_files.stdout)
assert files_doc["total"] > 0, "Zero indexed test files in TI bundle"
first_file = files_doc["items"][0]["path"]

ti_search = subprocess.run(["python3", "/workspace/test-intentions/read.py", "search", "--query", "test", "--bounded"], cwd="/workspace", capture_output=True, text=True, check=True)
s_doc = json.loads(ti_search.stdout)
assert s_doc["items"], "Empty search items"
first_id = s_doc["items"][0]["identity"]
t_path, t_sym = first_id.split("::", 1)

# Verify contract.validate accepts nested/top-level test identity in this repo!
val = contract.validate({"candidates": [{"path": t_path, "symbols": [t_sym], "reason": "probe check"}]}, "/workspace", "testcase-v1")
assert val["structure_valid"] is True and val["identity_valid"] is True, f"contract.validate failed on {first_id}: {val}"

fv_expect = os.environ.get("EXPECT_FV") == "1"
rc_expect = os.environ.get("EXPECT_REPO_CONSTRAINTS") == "1"
csc_expect = os.environ.get("EXPECT_COMPILE_SPEC_CARD") == "1"
rd_expect = os.environ.get("EXPECT_RESOLVE_DRAFT") == "1"
if fv_expect:
    fv1 = subprocess.run(["python3", "/run/fv-tools/fv.py", "selftest"], cwd="/workspace", capture_output=True, text=True, check=True)
    assert json.loads(fv1.stdout)["ok"] is True
    fv2 = subprocess.run(["python3", "/run/fv-tools/fv.py", "ast-scope", "--repository", "/workspace", "--paths", t_path, "--max-bytes", "4096"], cwd="/workspace", capture_output=True, text=True, check=True)
    assert json.loads(fv2.stdout)["summary"]["scoped_tests"] > 0
    if rc_expect:
        fv3 = subprocess.run(["python3", "/run/fv-tools/fv.py", "repo-constraints", "--repository", "/workspace", "--anchors", "test", "--paths", t_path, "--max-bytes", "4096"], cwd="/workspace", capture_output=True, text=True, check=True)
        assert json.loads(fv3.stdout)["ok"] is True
    if csc_expect:
        fv4 = subprocess.run(["python3", "/run/fv-tools/fv.py", "compile-spec-card", "--repository", "/workspace", "--anchors", "test", "--paths", t_path, "--out-card", "/tmp/probe_card.json", "--max-bytes", "4096"], cwd="/workspace", capture_output=True, text=True, check=True)
        assert json.loads(fv4.stdout)["ok"] is True
        fv5 = subprocess.run(["python3", "/run/fv-tools/fv.py", "verify-assertions", "--repository", "/workspace", "--tests", first_id, "--max-bytes", "4096"], cwd="/workspace", capture_output=True, text=True, check=True)
        assert json.loads(fv5.stdout)["ok"] is True
        pathlib.Path("/tmp/probe_ledger.json").write_text(json.dumps({"stage1_route": "1A_FULL_PROSE", "selected": [{"test_id": first_id, "clause_id": "C1", "mode": "MODE_A", "reason": "probe check"}]}), encoding="utf-8")
        fv6 = subprocess.run(["python3", "/run/fv-tools/fv.py", "audit-draft", "--repository", "/workspace", "--ledger", "/tmp/probe_ledger.json", "--spec-card", "/tmp/probe_card.json", "--out-draft", "/tmp/probe_draft.json"], cwd="/workspace", capture_output=True, text=True, check=True)
        assert json.loads(fv6.stdout)["ok"] is True
    if rd_expect:
        dp_dir = pathlib.Path(planning) / ".detect-progress"
        try:
            if v46_ablation_expect in ("A", "B"):
                batch_payload = json.dumps([{
                    "id": first_id,
                    "task_requirement": "C1 probe verification",
                    "state": "selected",
                    "edit_scope": "method_content",
                    "method_edit_reason": "probe verification of save-batch",
                    "support": ["probe callsite check"],
                    "against": [],
                    "unknowns": [],
                    "exposure": {"stage": "source_expanded", "refs": [f"{t_path}:1"]},
                }])
                sb_res = subprocess.run(
                    ["python3", "/run/sdd-public/decisions.py", "save-batch", "--directory", planning, "--repository", "/workspace"],
                    input=batch_payload, cwd="/workspace", capture_output=True, text=True, check=True,
                )
                sb_doc = json.loads(sb_res.stdout)
                assert sb_doc["status"] == "ok" and sb_doc["saved_count"] == 1, f"save-batch failed: {sb_doc}"
            fv_csc = subprocess.run(["python3", "/run/fv-tools/fv.py", "compile-spec-card", "--repository", "/workspace", "--anchors", "test", "--paths", t_path, "--out-card", "/tmp/probe_v4x_card.json", "--max-bytes", "4096"], cwd="/workspace", capture_output=True, text=True, check=True)
            csc_doc = json.loads(fv_csc.stdout)
            assert csc_doc["ok"] is True
            if v46_ablation_expect == "B":
                assert csc_doc.get("schema") == "spec-card-v4.6-b" and "must_audit_candidates" not in csc_doc, f"v4.6-B card wrong schema: {csc_doc}"
                fv_sc = subprocess.run(["python3", "/run/fv-tools/fv.py", "show-card", "--card", "/tmp/probe_v4x_card.json", "--clause", "C1"], cwd="/workspace", capture_output=True, text=True, check=True)
                assert json.loads(fv_sc.stdout)["ok"] is True
                pathlib.Path("/tmp/probe_in_draft.json").write_text(json.dumps({"candidates": [{"path": t_path, "symbols": [t_sym], "reason": "probe check"}]}), encoding="utf-8")
                fv_rd_block = subprocess.run(["python3", "/run/fv-tools/fv.py", "resolve-draft", "--repository", "/workspace", "--in-draft", "/tmp/probe_in_draft.json", "--spec-card", "/tmp/probe_v4x_card.json", "--out-draft", "/tmp/probe_resolved_draft.json"], cwd="/workspace", capture_output=True, text=True)
                assert fv_rd_block.returncode == 2 and json.loads(fv_rd_block.stdout)["status"] == "UNREVIEWED_REQUIREMENT_CLAUSES", f"Expected UNREVIEWED_REQUIREMENT_CLAUSES: {fv_rd_block.stdout}"
                pathlib.Path("/tmp/probe_in_draft.json").write_text(json.dumps({"candidates": [{"path": t_path, "symbols": [t_sym], "reason": "probe check"}], "clause_reviews": {"C1": "SELECTED"}}), encoding="utf-8")
            else:
                if v46_ablation_expect == "A":
                    assert isinstance(csc_doc.get("must_audit_candidates"), list), "v4.6-A missing must_audit_candidates"
                pathlib.Path("/tmp/probe_in_draft.json").write_text(json.dumps({"candidates": [{"path": t_path, "symbols": [t_sym], "reason": "probe check"}]}), encoding="utf-8")
            fv_rd = subprocess.run(["python3", "/run/fv-tools/fv.py", "resolve-draft", "--repository", "/workspace", "--in-draft", "/tmp/probe_in_draft.json", "--spec-card", "/tmp/probe_v4x_card.json", "--out-draft", "/tmp/probe_resolved_draft.json"], cwd="/workspace", capture_output=True, text=True, check=True)
            assert json.loads(fv_rd.stdout)["ok"] is True
            resolved_written = json.loads(pathlib.Path("/tmp/probe_resolved_draft.json").read_text(encoding="utf-8"))
            assert "clause_reviews" not in resolved_written
        finally:
            if dp_dir.exists():
                import shutil
                shutil.rmtree(dp_dir, ignore_errors=True)
else:
    assert not pathlib.Path("/run/fv-tools").exists()

print(json.dumps({"pass": True, "sample_test_id": first_id, "indexed_test_files": files_doc["total"], "fv_checked": fv_expect, "repo_constraints_checked": rc_expect, "compile_spec_card_checked": csc_expect, "resolve_draft_checked": rd_expect, "v43_skill_checked": v43_skill_expect, "v44_schema_checked": v44_schema_expect, "v46_ablation_checked": v46_ablation_expect or None}))
'''


def run_offline_probes(output_dir: Path) -> dict[str, Any]:
    """Run zero-network, zero-credential container probes on one task per repository in `output_dir`."""
    plan = read_json(output_dir / "plan.json")
    model_profile = plan.get("model_profile", DEFAULT_MODEL_PROFILE)
    spec = resolve_model_profile(model_profile)
    exec_root = output_dir / "execution-root"
    by_repo: dict[str, dict[str, Any]] = {}
    for t in plan["targets"]:
        if t["repo"] not in by_repo:
            by_repo[t["repo"]] = t

    probe_dir = output_dir / "container-probes"
    probe_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for idx, (repo, t) in enumerate(sorted(by_repo.items()), 1):
        t_dir = Path(t["task_dir"])
        proj = f"probe-{t['task_id'].replace('_', '-')[:40]}"
        mount_fv = bool(t.get("mount_fv_tools", t["fv_enabled"]))
        compose_doc = render_task_compose(
            project_name=proj,
            task_id=t["task_id"],
            workspace_dir=t_dir / "workspace",
            planning_dir=t_dir / "planning-artifacts",
            task_input_dir=t_dir / "experiment-inputs",
            output_dir=t_dir / "output",
            runtime_dir=exec_root / "runtime",
            public_detect_dir=exec_root / "public_detect",
            fv_tools_dir=(exec_root / "public_fv") if mount_fv else None,
            fv_runtime_dir=FV_RUNTIME_DIR if mount_fv else None,
            seccomp_path=exec_root / "security/seccomp.json",
            haproxy_cfg_path=exec_root / "security/haproxy.cfg",
            entrypoint_path=exec_root / "security/sdd-stage-entrypoint",
            sitecustomize_path=exec_root / "security/sitecustomize.py",
            subnet_octet=20 + idx,
            masked_site_packages=plan["masked_site_packages"],
            include_secret=False,
            model_profile=spec.profile_name,
            spec_version=plan.get("spec_version"),
        )
        # Force network_mode: none on offline probe
        agent_svc = compose_doc["services"]["openspec-detect-agent"]
        agent_svc.pop("networks", None)
        agent_svc.pop("extra_hosts", None)
        agent_svc["network_mode"] = "none"
        agent_svc["environment"]["EXPECTED_MASKED_PATHS"] = json.dumps(plan["masked_site_packages"])
        agent_svc["environment"]["EXPECTED_REPO"] = repo
        agent_svc["environment"]["EXPECTED_SECRET_PATH"] = spec.secret_target
        agent_svc["environment"]["EXPECTED_CONFIG_FILENAME"] = spec.config_filename
        agent_svc["environment"]["EXPECTED_CATALOG_RELPATH"] = spec.catalog_relpath
        agent_svc["environment"]["EXPECT_FV"] = "1" if mount_fv else "0"
        agent_svc["environment"]["EXPECT_REPO_CONSTRAINTS"] = (
            "1" if (plan.get("spec_version") == "v3" and plan.get("implicit_probe")) else "0"
        )
        agent_svc["environment"]["EXPECT_COMPILE_SPEC_CARD"] = (
            "1" if (plan.get("spec_version") == "v4" and plan.get("v4_spec_compiler")) else "0"
        )
        agent_svc["environment"]["EXPECT_RESOLVE_DRAFT"] = (
            "1" if (plan.get("spec_version") in {"v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6a", "v4.6b"} and plan.get("v4_spec_compiler")) else "0"
        )
        agent_svc["environment"]["EXPECT_V43_SKILL"] = (
            "1" if plan.get("skill_mode") in {"v4.3-detect", "v4.4-detect", "v4.5-detect", "v4.6a-detect", "v4.6b-detect"} else "0"
        )
        agent_svc["environment"]["EXPECT_V44_SCHEMA"] = (
            "1" if plan.get("schema_mode") == DETECT_DRIVEN_SCHEMA_NAME else "0"
        )
        agent_svc["environment"]["EXPECT_V46_ABLATION"] = (
            "A" if plan.get("spec_version") == "v4.6a" else ("B" if plan.get("spec_version") == "v4.6b" else "")
        )
        compose_doc["services"].pop("openspec-detect-proxy", None)
        compose_doc.pop("networks", None)

        cfile = probe_dir / f"{repo.replace('/', '__')}.compose.yaml"
        cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
        try:
            proc = subprocess.run(
                ["docker", "compose", "-f", str(cfile), "--profile", "openspec-detect", "--project-name", proj,
                 "run", "--rm", "--no-deps", "openspec-detect-agent", "python3", "-c", PROBE_SCRIPT_INSIDE],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Probe failed for {repo} ({t['task_id']}): rc={proc.returncode}\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}")
            out_line = [ln for ln in proc.stdout.strip().splitlines() if ln.strip().startswith("{")][-1]
            parsed = json.loads(out_line)
            assert parsed["pass"] is True
            results.append({"repo": repo, "task_id": t["task_id"], **parsed})
            print(f"[probe PASS] {repo} ({t['task_id']}): {parsed}", flush=True)
        finally:
            subprocess.run(["docker", "compose", "-f", str(cfile), "--profile", "openspec-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                           capture_output=True, check=False)

    summary = {
        "status": "PASS",
        "checked_at": now_utc(),
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "probed_repositories": len(results),
        "model_requests": 0,
        "credentials_mounted": False,
        "rollout_per_target": plan["rollout_per_target"],
        "results": results,
    }
    write_json(output_dir / "offline-acceptance.json", summary)
    return summary


def _formal_launch_cmd(model_profile: str = DEFAULT_MODEL_PROFILE, *, spec_version: str | None = None) -> str:
    spec = resolve_model_profile(model_profile)
    catalog_parent = str(Path(spec.catalog_relpath).parent)
    extra_env_flags = ""
    if spec_version in {"v4.6a", "v4.6b"}:
        cm = "v46a" if spec_version == "v4.6a" else "v46b"
        extra_env_flags = (
            "-c 'shell_environment_policy.set.SDD_NO_GIT_INDEX=\"1\"' "
            f"-c 'shell_environment_policy.set.SDD_FV_CARD_MODE=\"{cm}\"' "
            "-c 'shell_environment_policy.set.SDD_FV_DECISIONS_DIR=\"/workspace/openspec/changes\"' "
        )
    return (
        "set -eu; "
        "export CODEX_HOME=/run/sdd-home/.codex-run; "
        f"mkdir -p \"$CODEX_HOME/{catalog_parent}\"; "
        "cp /run/sdd-home/.codex/config.toml \"$CODEX_HOME/config.toml\"; "
        f"cp /run/sdd-home/.codex/{spec.config_filename} \"$CODEX_HOME/{spec.config_filename}\"; "
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} "
        f"\"$CODEX_HOME/{spec.catalog_relpath}\"; "
        f"exec timeout --foreground --signal=TERM --kill-after=30s {TIMEOUT_SECONDS}s "
        f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} --ephemeral --json "
        f"-c 'model_providers.{spec.provider_name}.request_max_retries=25' "
        f"-c 'model_providers.{spec.provider_name}.stream_max_retries=25' "
        "-c 'shell_environment_policy.set.BASH_ENV=\"/run/sdd-public/shell-env.sh\"' "
        "-c \"shell_environment_policy.set.SDD_DETECT_DEADLINE_EPOCH=\\\"$SDD_DETECT_DEADLINE_EPOCH\\\"\" "
        f"{extra_env_flags}"
        "--color never -C /workspace -"
    )


def verify_lock(output_dir: Path) -> dict[str, Any]:
    lock = read_json(output_dir / "execution-lock.json")
    assert sha256_file(output_dir / "plan.json") == lock["plan_sha256"], "plan.json modified after lock"
    for rel, expected in lock["files"].items():
        actual = sha256_file(output_dir / rel)
        assert actual == expected, f"Locked file modified: {rel}"
    return read_json(output_dir / "plan.json")


def _collect_json_strings(obj: Any, out: list[str]) -> None:
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _collect_json_strings(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _collect_json_strings(v, out)


def _extract_api_error_text(stdout: str, stderr: str) -> str:
    """Extract only API/runtime error channels (Codex JSONL `error`/`turn.failed` events,
    non-JSON stdout lines, and stderr), ignoring repo source/paths inside `command_execution`."""
    parts: list[str] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            ev = json.loads(stripped)
        except ValueError:
            parts.append(stripped)
            continue
        if isinstance(ev, dict):
            if ev.get("type") in ("error", "turn.failed"):
                parts.append(json.dumps(ev, ensure_ascii=False))
                _collect_json_strings(ev, parts)
        else:
            parts.append(stripped)
    if stderr:
        parts.append(stderr)
    return "\n".join(parts)


def _api_refusal(text: str, model_profile: str = DEFAULT_MODEL_PROFILE) -> bool:
    spec = resolve_model_profile(model_profile)
    low = text.casefold()
    return any(tok.casefold() in low for tok in spec.api_refusal_tokens)


def _is_http_429_rate_limit(text: str) -> bool:
    low = text.casefold()
    return any(
        tok in low
        for tok in (
            "429 too many requests",
            "status: 429",
            "rate_limit_exceeded",
            "并发数过高",
            '"code":"1302"',
            '"code": "1302"',
        )
    )


def authorize_output(output_dir: Path, *, note: str = "Explicitly authorized by user") -> dict[str, Any]:
    plan = verify_lock(output_dir)
    spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    acceptance = read_json(output_dir / "offline-acceptance.json")
    assert acceptance.get("status") == "PASS", "offline-acceptance.json must PASS before authorization"
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file for {spec.profile_name}: {secret_file}"
    auth = read_json(output_dir / "authorization.json")
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    auth["status"] = "AUTHORIZED"
    auth["formal_execution_authorized"] = True
    auth["model_profile"] = spec.profile_name
    auth["model_slug"] = spec.model_slug
    auth["authorized_at"] = now_utc()
    auth["authorization_note"] = note
    write_json(output_dir / "authorization.json", auth)
    return auth


def run_authorized_targets(output_dir: Path, *, authorize_live: bool = False, max_parallel: int = 3) -> dict[str, Any]:
    if not authorize_live:
        raise RuntimeError("Live model execution refused: pass --authorize-live-models explicitly")
    auth = read_json(output_dir / "authorization.json")
    if auth.get("formal_execution_authorized") is not True:
        raise RuntimeError("authorization.json formal_execution_authorized is False; refusing live model calls")
    plan = verify_lock(output_dir)
    spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file for {spec.profile_name}: {secret_file}"
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    acceptance = read_json(output_dir / "offline-acceptance.json")
    assert acceptance.get("status") == "PASS", "offline-acceptance.json must PASS before live runs"

    exec_root = output_dir / "execution-root"
    db_path = output_dir / "ledger.sqlite3"
    target_by_id = {t["task_id"]: t for t in plan["targets"]}
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
        completed: set[str] = set()
        for tid, st in db.execute("SELECT task_id, state FROM runs"):
            if st == "DETECT_SEALED":
                completed.add(tid)
            elif st == "FAILED":
                t_info = target_by_id.get(tid)
                if t_info is not None:
                    out_d = Path(t_info["task_dir"]) / "output"
                    jl = (out_d / "agent.jsonl").read_text(encoding="utf-8", errors="replace") if (out_d / "agent.jsonl").is_file() else ""
                    se = (out_d / "agent.stderr.log").read_text(encoding="utf-8", errors="replace") if (out_d / "agent.stderr.log").is_file() else ""
                    if _is_http_429_rate_limit(_extract_api_error_text(jl, se)):
                        continue
                completed.add(tid)

    pending = [t for t in plan["targets"] if t["task_id"] not in completed]
    total_targets = len(plan["targets"])
    subnet_base = {
        DEFAULT_MODEL_PROFILE: 50,
        "glm-5-3-flash": 80,
        "glm-5-4": 110,
    }.get(spec.profile_name, 140)
    slots: queue.Queue[int] = queue.Queue()
    for s in range(1, max_parallel + 1):
        slots.put(subnet_base + s)
    db_lock = threading.Lock()
    abort_event = threading.Event()

    write_json(output_dir / "execution-status.json", {
        "stage": "RUNNING",
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "started_at": now_utc(),
        "completed": len(completed),
        "total_targets": total_targets,
        "max_parallel": max_parallel,
    })

    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.public_detect import contract as pub_contract
    from batch.token_usage import record_usage

    def execute_one(t: dict[str, Any]) -> tuple[str, str]:
        if abort_event.is_set():
            return t["task_id"], "ABORTED_API_REFUSAL"
        slot = slots.get()
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        proj = f"run-{tid.replace('_', '-')[:42]}-s{slot}"
        cfile = t_dir / "compose.run.yaml"
        try:
            if abort_event.is_set():
                return tid, "ABORTED_API_REFUSAL"
            # Clean any partial unsealed remnants if resuming after an external host/daemon restart
            for stale_child in (t_dir / "planning-artifacts").iterdir():
                if stale_child.name == "archive" or (t.get("preserve_seeded_planning") and stale_child.name == "s-star-spec"):
                    continue
                if stale_child.is_dir():
                    shutil.rmtree(stale_child, ignore_errors=True)
                else:
                    stale_child.unlink(missing_ok=True)
            for stale_out in (t_dir / "output").iterdir():
                stale_out.unlink(missing_ok=True)
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)",
                           (tid, "RUNNING", json.dumps({"started_at": now_utc()})))
            mount_fv = bool(t.get("mount_fv_tools", t["fv_enabled"]))
            compose_doc = render_task_compose(
                project_name=proj,
                task_id=tid,
                workspace_dir=t_dir / "workspace",
                planning_dir=t_dir / "planning-artifacts",
                task_input_dir=t_dir / "experiment-inputs",
                output_dir=t_dir / "output",
                runtime_dir=exec_root / "runtime",
                public_detect_dir=exec_root / "public_detect",
                fv_tools_dir=(exec_root / "public_fv") if mount_fv else None,
                fv_runtime_dir=FV_RUNTIME_DIR if mount_fv else None,
                seccomp_path=exec_root / "security/seccomp.json",
                haproxy_cfg_path=exec_root / "security/haproxy.cfg",
                entrypoint_path=exec_root / "security/sdd-stage-entrypoint",
                sitecustomize_path=exec_root / "security/sitecustomize.py",
                subnet_octet=slot,
                masked_site_packages=plan["masked_site_packages"],
                include_secret=True,
                model_profile=spec.profile_name,
                secret_file=secret_file,
                spec_version=plan.get("spec_version"),
            )
            cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
            env = dict(os.environ, SDD_DETECT_DEADLINE_EPOCH=str(int(time.time()) + TIMEOUT_SECONDS))
            base_cmd = ["docker", "compose", "-f", str(cfile), "--profile", "openspec-detect", "--project-name", proj]
            subprocess.run(base_cmd + ["up", "-d", "--wait", "--wait-timeout", "120", "openspec-detect-proxy"],
                           env=env, check=True, capture_output=True, text=True)
            prompt_text = (t_dir / "prompt.txt").read_text(encoding="utf-8")
            out_dir = t_dir / "output"
            draft_path = t_dir / "planning-artifacts/detection-draft.json"
            prog_path = t_dir / "planning-artifacts/.detect-progress/progress.json"
            published_ok = False
            res = None
            max_429_container_attempts = 8
            for attempt_idx in range(1, max_429_container_attempts + 1):
                if attempt_idx > 1:
                    time.sleep(20 * (attempt_idx - 1))
                    for stale_child in (t_dir / "planning-artifacts").iterdir():
                        if stale_child.name == "archive" or (t.get("preserve_seeded_planning") and stale_child.name == "s-star-spec"):
                            continue
                        if stale_child.is_dir():
                            shutil.rmtree(stale_child, ignore_errors=True)
                        else:
                            stale_child.unlink(missing_ok=True)
                    for stale_out in out_dir.iterdir():
                        stale_out.unlink(missing_ok=True)
                env = dict(os.environ, SDD_DETECT_DEADLINE_EPOCH=str(int(time.time()) + TIMEOUT_SECONDS))
                res = subprocess.run(
                    base_cmd + [
                        "run", "--rm", "--no-deps", "openspec-detect-agent",
                        "/bin/sh", "-c", _formal_launch_cmd(spec.profile_name, spec_version=plan.get("spec_version")),
                    ],
                    env=env, input=prompt_text, text=True, capture_output=True,
                )
                (out_dir / "agent.jsonl").write_text(res.stdout, encoding="utf-8")
                (out_dir / "agent.stderr.log").write_text(res.stderr, encoding="utf-8")
                record_usage(out_dir / "agent.jsonl", exit_code=res.returncode)

                # Check valid published detection-draft.json (accept valid publish even if post-finalize exit non-zero, per C-0027)
                published_ok = False
                if draft_path.is_file() and prog_path.is_file():
                    prog = read_json(prog_path)
                    if prog.get("phase") == "PUBLISHED":
                        draft_doc = read_json(draft_path)
                        v_chk = pub_contract.validate(draft_doc, t_dir / "workspace", "testcase-v1")
                        if v_chk["structure_valid"] and v_chk["identity_valid"]:
                            published_ok = True
                err_txt = _extract_api_error_text(res.stdout, res.stderr)
                if published_ok or _api_refusal(err_txt, spec.profile_name) or not _is_http_429_rate_limit(err_txt):
                    break
                print(f"[RETRY_429 attempt={attempt_idx}/{max_429_container_attempts}] {tid} hit HTTP 429; backing off ...", flush=True)
            assert res is not None

            if _api_refusal(_extract_api_error_text(res.stdout, res.stderr), spec.profile_name):
                abort_event.set()
                state = "REFUSED_API_BALANCE_OR_KEY"
            else:
                state = "DETECT_SEALED" if published_ok else "FAILED"
            detail = {
                "finished_at": now_utc(),
                "model_profile": spec.profile_name,
                "model_slug": spec.model_slug,
                "returncode": res.returncode,
                "published_ok": published_ok,
                "draft_sha256": sha256_file(draft_path) if draft_path.is_file() else None,
            }
            write_json(t_dir / "seal.json", {"state": state, "task_id": tid, **detail})
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (tid, state, json.dumps(detail)))
                live_counts = Counter(st for (_, st) in db.execute("SELECT task_id, state FROM runs") if st != "RUNNING")
                write_json(output_dir / "execution-status.json", {
                    "stage": "ABORTED_API_REFUSAL" if abort_event.is_set() else "RUNNING",
                    "model_profile": spec.profile_name,
                    "model_slug": spec.model_slug,
                    "updated_at": now_utc(),
                    "completed": sum(live_counts.values()),
                    "total_targets": total_targets,
                    "counts": dict(live_counts),
                    "last_finished_task": tid,
                    "last_state": state,
                })
            print(f"[{state}] {tid} (rc={res.returncode})", flush=True)
            return tid, state
        finally:
            if cfile.is_file():
                subprocess.run(["docker", "compose", "-f", str(cfile), "--profile", "openspec-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                               capture_output=True, check=False)
            slots.put(slot)

    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = [pool.submit(execute_one, t) for t in pending]
        for f in as_completed(futs):
            f.result()

    with sqlite3.connect(db_path) as db:
        counts = Counter(st for (_, st) in db.execute("SELECT task_id, state FROM runs"))
    summary = {
        "status": "COMPLETE",
        "at": now_utc(),
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "counts": dict(counts),
    }
    write_json(output_dir / "completion.json", summary)
    return summary


def evaluate_aggregate(*, data_root: Path, output_dir: Path) -> dict[str, Any]:
    """Gold-blind aggregate evaluation for grey-box Dev validation & blind Test reporting.

    Strictly forbids emitting per-PR Gold test cases, per-PR TP/FP/FN identities, or diffs.
    """
    plan = read_json(output_dir / "plan.json")
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    sealed_count = 0
    failed_count = 0
    positive_tasks = 0
    negative_tasks = 0
    negative_true_empty_count = 0
    new_test_placement_count = 0
    empty_pred_count = 0
    f1_zero_count = 0
    nonempty_all_wrong_count = 0
    macro_p_list: list[float] = []
    macro_r_list: list[float] = []
    macro_f1_list: list[float] = []
    macro_f2_list: list[float] = []
    tp_sum = fp_sum = fn_sum = 0
    by_route: dict[str, dict[str, Any]] = defaultdict(lambda: {"n": 0, "empty": 0, "p": [], "r": [], "f1": [], "f2": []})
    by_repo: dict[str, list[float]] = defaultdict(list)
    by_repo_f2: dict[str, list[float]] = defaultdict(list)

    tok_totals: list[int] = []
    pred_sizes: list[int] = []
    rc_calls = csc_calls = sc_calls = ad_calls = rd_calls = z3_calls = mypy_calls = 0
    total_shell_cmds = openspec_ceremony_cmds = openspec_inst_echo_bytes = 0
    inst_design_tasks = os_validate_tasks = os_validate_fails = os_ctx_list_tasks = os_status_calls = decisions_err_count = 0
    git_cmd_count = git_grep_cmd_count = 0
    decisions_save_single_calls = decisions_save_batch_calls = 0
    selected_decisions_recorded = excluded_decisions_recorded = 0
    total_predicted_methods = out_of_initial_card_preds = 0
    declared_clauses_total = unreviewed_clauses_total = 0
    trigger_aligned_cands_total = trigger_aligned_expanded_total = 0
    followup_search_tasks = followup_search_tp_yield = 0

    for t in plan["targets"]:
        tid = t["task_id"]
        repo = t["repo"]
        route = t["stage1_route"]
        t_dir = Path(t["task_dir"])
        seal_file = t_dir / "seal.json"
        state = read_json(seal_file)["state"] if seal_file.is_file() else "MISSING"
        if state == "DETECT_SEALED":
            sealed_count += 1
        else:
            failed_count += 1

        draft_file = t_dir / "planning-artifacts/detection-draft.json"
        if (t_dir / "planning-artifacts/new-test-placement.json").is_file():
            new_test_placement_count += 1
        pred_set: set[str] = set()
        if state == "DETECT_SEALED" and draft_file.is_file():
            dd = read_json(draft_file)
            for c in dd.get("candidates") or []:
                p_rel = c.get("path", "")
                for sym in c.get("symbols") or []:
                    if p_rel and sym:
                        pred_set.add(f"{p_rel}::{sym}")
        pred_sizes.append(len(pred_set))

        gold_set = set(host_labels[tid]["gold_testcases"])
        tp = len(pred_set & gold_set)
        fp = len(pred_set - gold_set)
        fn = len(gold_set - pred_set)
        tp_sum += tp
        fp_sum += fp
        fn_sum += fn

        if gold_set:
            positive_tasks += 1
            is_empty = len(pred_set) == 0
            if is_empty:
                empty_pred_count += 1
            if tp == 0:
                f1_zero_count += 1
                if not is_empty:
                    nonempty_all_wrong_count += 1
            p_val = tp / len(pred_set) if pred_set else 0.0
            r_val = tp / len(gold_set)
            f1_val = (2 * p_val * r_val / (p_val + r_val)) if (p_val + r_val) > 0 else 0.0
            f2_val = (5 * p_val * r_val / (4 * p_val + r_val)) if (4 * p_val + r_val) > 0 else 0.0
            macro_p_list.append(p_val)
            macro_r_list.append(r_val)
            macro_f1_list.append(f1_val)
            macro_f2_list.append(f2_val)
            by_route[route]["n"] += 1
            by_route[route]["empty"] += int(is_empty)
            by_route[route]["p"].append(p_val)
            by_route[route]["r"].append(r_val)
            by_route[route]["f1"].append(f1_val)
            by_route[route]["f2"].append(f2_val)
            by_repo[repo].append(f1_val)
            by_repo_f2[repo].append(f2_val)
        else:
            negative_tasks += 1
            if not pred_set:
                negative_true_empty_count += 1

        usage_file = t_dir / "output/token-usage.json"
        if usage_file.is_file():
            ud = read_json(usage_file)
            if isinstance(ud.get("total_tokens"), int):
                tok_totals.append(ud["total_tokens"])
        dec_store = t_dir / "planning-artifacts/.detect-progress/candidate-decisions.json"
        if dec_store.is_file():
            try:
                dec_doc = read_json(dec_store)
                for rec_wrap in (dec_doc.get("records") or {}).values():
                    rec_obj = rec_wrap.get("record") if isinstance(rec_wrap, dict) else None
                    if isinstance(rec_obj, dict):
                        if rec_obj.get("state") == "selected":
                            selected_decisions_recorded += 1
                        elif rec_obj.get("state") == "excluded":
                            excluded_decisions_recorded += 1
            except Exception:
                pass

        total_predicted_methods += len(pred_set)
        jsonl_file = t_dir / "output/agent.jsonl"
        if jsonl_file.is_file():
            jtxt = jsonl_file.read_text(encoding="utf-8", errors="ignore")
            cmd_chunks = [
                ln for ln in jtxt.splitlines()
                if '"command_execution"' in ln or '"command":' in ln
            ]
            cmd_blob = "\n".join(cmd_chunks) if cmd_chunks else jtxt
            if "repo-constraints" in cmd_blob:
                rc_calls += 1
            if "compile-spec-card" in cmd_blob:
                csc_calls += 1
            if "show-card" in cmd_blob:
                sc_calls += 1
            if "audit-draft" in cmd_blob:
                ad_calls += 1
            if "resolve-draft" in cmd_blob:
                rd_calls += 1
            if "z3-verify" in cmd_blob:
                z3_calls += 1
            if "mypy-diff" in cmd_blob:
                mypy_calls += 1

            seen_design = seen_val = seen_ctx = False
            first_card_ids: set[str] | None = None
            trigger_aligned_ids: list[str] = []
            seen_card_step = False
            pre_card_output_blob: list[str] = []
            post_card_output_blob: list[str] = []
            has_post_card_search = False
            last_unreviewed_count: int | None = None
            last_declared_clauses = 0

            for ln in jtxt.splitlines():
                if '"item.completed"' not in ln:
                    continue
                try:
                    ev = json.loads(ln)
                except json.JSONDecodeError:
                    continue
                item = ev.get("item") or {}
                cmd = item.get("command") or ""
                if not cmd:
                    continue
                total_shell_cmds += 1
                out_str = item.get("aggregated_output") or ""
                if re.search(r"(?:^|[;&|]\s*)git\s+", cmd):
                    git_cmd_count += 1
                    if "git grep" in cmd:
                        git_grep_cmd_count += 1
                if "decisions.py" in cmd:
                    if "save-batch" in cmd:
                        decisions_save_batch_calls += 1
                    elif " save " in cmd or cmd.rstrip().endswith(" save"):
                        decisions_save_single_calls += 1
                if "compile-spec-card" in cmd and first_card_ids is None:
                    seen_card_step = True
                    first_card_ids = set()
                    try:
                        c_idx = out_str.find("{")
                        c_doc = json.loads(out_str[c_idx:]) if c_idx >= 0 else {}
                        for ma in c_doc.get("must_audit_candidates") or []:
                            if isinstance(ma, dict) and ma.get("test_id"):
                                first_card_ids.add(ma["test_id"])
                        for cl_o in c_doc.get("clauses") or []:
                            last_declared_clauses += 1
                            for sc_i in cl_o.get("strong_candidates") or []:
                                if isinstance(sc_i, dict) and sc_i.get("id"):
                                    first_card_ids.add(sc_i["id"])
                                    if sc_i.get("target_alignment") == "RESOLVED" and sc_i.get("trigger_alignment") in ("FULL", "PARTIAL"):
                                        trigger_aligned_ids.append(sc_i["id"])
                    except Exception:
                        pass
                elif not seen_card_step:
                    pre_card_output_blob.append(out_str)
                else:
                    post_card_output_blob.append(out_str)
                    if any(k in cmd for k in ("grep ", "find ", "read.py search")):
                        has_post_card_search = True
                if "resolve-draft" in cmd:
                    try:
                        r_idx = out_str.find("{")
                        r_doc = json.loads(out_str[r_idx:]) if r_idx >= 0 else {}
                        if "not_reviewed_clauses" in r_doc and isinstance(r_doc["not_reviewed_clauses"], list):
                            last_unreviewed_count = len(r_doc["not_reviewed_clauses"])
                    except Exception:
                        pass
                if "openspec" in cmd and "contract.py" not in cmd and "decisions.py" not in cmd and "fv.py" not in cmd:
                    openspec_ceremony_cmds += 1
                if "openspec instructions " in cmd:
                    openspec_inst_echo_bytes += len(out_str.encode("utf-8"))
                if "openspec instructions design" in cmd:
                    seen_design = True
                if "openspec validate" in cmd:
                    seen_val = True
                    if item.get("exit_code", 0) != 0 or '"valid": false' in out_str.lower() or "error:" in out_str.lower():
                        os_validate_fails += 1
                if "openspec context" in cmd or "openspec list" in cmd or "openspec schemas" in cmd:
                    seen_ctx = True
                if "openspec status" in cmd:
                    os_status_calls += 1
                if "decisions.py" in cmd and ('"saved": false' in out_str.lower() or '"status": "failed"' in out_str.lower()):
                    decisions_err_count += 1
            inst_design_tasks += int(seen_design)
            os_validate_tasks += int(seen_val)
            os_ctx_list_tasks += int(seen_ctx)

            if first_card_ids is not None and pred_set:
                out_of_initial_card_preds += sum(1 for pid in pred_set if pid not in first_card_ids)
            if last_declared_clauses > 0:
                declared_clauses_total += last_declared_clauses
                if last_unreviewed_count is not None:
                    unreviewed_clauses_total += last_unreviewed_count
            if trigger_aligned_ids:
                post_blob_txt = "\n".join(post_card_output_blob)
                pre_blob_txt = "\n".join(pre_card_output_blob)
                full_seen_txt = pre_blob_txt + "\n" + post_blob_txt
                for ta_id in dict.fromkeys(trigger_aligned_ids):
                    trigger_aligned_cands_total += 1
                    ta_sym = ta_id.split("::", 1)[-1].rsplit(".", 1)[-1]
                    if f"def {ta_sym}" in full_seen_txt or f"async def {ta_sym}" in full_seen_txt:
                        trigger_aligned_expanded_total += 1
            if has_post_card_search:
                followup_search_tasks += 1
                pre_txt = "\n".join(pre_card_output_blob)
                card_set = first_card_ids or set()
                for tp_id in (pred_set & gold_set):
                    tp_leaf = tp_id.split("::", 1)[-1].rsplit(".", 1)[-1]
                    if tp_id not in card_set and tp_leaf not in pre_txt:
                        followup_search_tp_yield += 1

    micro_p = tp_sum / (tp_sum + fp_sum) if (tp_sum + fp_sum) > 0 else 0.0
    micro_r = tp_sum / (tp_sum + fn_sum) if (tp_sum + fn_sum) > 0 else 0.0
    micro_f1 = (2 * micro_p * micro_r / (micro_p + micro_r)) if (micro_p + micro_r) > 0 else 0.0
    micro_f2 = (5 * micro_p * micro_r / (4 * micro_p + micro_r)) if (4 * micro_p + micro_r) > 0 else 0.0
    tok_sorted = sorted(tok_totals)
    med_tok = tok_sorted[len(tok_sorted) // 2] if tok_sorted else 0

    # Leave-One-Out (Jackknife) Macro F1 & F2 stability across positive tasks
    loo_f1_summary: dict[str, float] | None = None
    loo_f2_summary: dict[str, float] | None = None
    if len(macro_f1_list) >= 2:
        n_pos = len(macro_f1_list)
        tot_f1 = sum(macro_f1_list)
        tot_f2 = sum(macro_f2_list)
        full_f1 = tot_f1 / n_pos
        loo_f1 = sorted((tot_f1 - x) / (n_pos - 1) for x in macro_f1_list)
        loo_f2 = sorted((tot_f2 - x) / (n_pos - 1) for x in macro_f2_list)
        loo_f1_summary = {
            "min": round(loo_f1[0], 4),
            "median": round(loo_f1[len(loo_f1) // 2], 4),
            "max": round(loo_f1[-1], 4),
            "max_single_task_swing": round(max(abs(loo_f1[0] - full_f1), abs(loo_f1[-1] - full_f1)), 4),
        }
        loo_f2_summary = {
            "min": round(loo_f2[0], 4),
            "median": round(loo_f2[len(loo_f2) // 2], 4),
            "max": round(loo_f2[-1], 4),
        }

    spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    summary = {
        "schema": "gold-blind-aggregate-metrics-v1",
        "evaluated_at": now_utc(),
        "version": plan.get("version"),
        "model_profile": spec.profile_name,
        "model_slug": plan.get("model_slug", spec.model_slug),
        "spec_version": plan.get("spec_version", "v2.4"),
        "v46_ablation": plan.get("v46_ablation"),
        "skill_mode": plan.get("skill_mode", "vanilla"),
        "schema_mode": plan.get("schema_mode", "spec-driven"),
        "subset_mode": plan.get("subset_mode", "active"),
        "implicit_probe": bool(plan.get("implicit_probe", False)),
        "split": plan.get("split"),
        "active_total": len(plan["targets"]),
        "sealed_count": sealed_count,
        "failed_count": failed_count,
        "positive_tasks": positive_tasks,
        "negative_tasks": negative_tasks,
        "negative_true_empty_count": negative_true_empty_count,
        "negative_specificity": round(negative_true_empty_count / negative_tasks, 4) if negative_tasks else None,
        "new_test_placement_count": new_test_placement_count,
        "empty_prediction_count": empty_pred_count,
        "empty_prediction_rate": round(empty_pred_count / positive_tasks, 4) if positive_tasks else 0.0,
        "f1_zero_count": f1_zero_count,
        "f1_zero_rate": round(f1_zero_count / positive_tasks, 4) if positive_tasks else 0.0,
        "nonempty_all_wrong_count": nonempty_all_wrong_count,
        "nonempty_all_wrong_rate": round(nonempty_all_wrong_count / positive_tasks, 4) if positive_tasks else 0.0,
        "leave_one_out_macro_f1": loo_f1_summary,
        "leave_one_out_macro_f2": loo_f2_summary,
        "macro_positive": {
            "precision": round(sum(macro_p_list) / len(macro_p_list), 4) if macro_p_list else 0.0,
            "recall": round(sum(macro_r_list) / len(macro_r_list), 4) if macro_r_list else 0.0,
            "f1": round(sum(macro_f1_list) / len(macro_f1_list), 4) if macro_f1_list else 0.0,
            "f2": round(sum(macro_f2_list) / len(macro_f2_list), 4) if macro_f2_list else 0.0,
        },
        "micro_all": {
            "tp": tp_sum,
            "fp": fp_sum,
            "fn": fn_sum,
            "precision": round(micro_p, 4),
            "recall": round(micro_r, 4),
            "f1": round(micro_f1, 4),
            "f2": round(micro_f2, 4),
        },
        "by_stage1_route": {
            rt: {
                "n": d["n"],
                "empty": d["empty"],
                "macro_precision": round(sum(d["p"]) / len(d["p"]), 4) if d["p"] else 0.0,
                "macro_recall": round(sum(d["r"]) / len(d["r"]), 4) if d["r"] else 0.0,
                "macro_f1": round(sum(d["f1"]) / len(d["f1"]), 4) if d["f1"] else 0.0,
                "macro_f2": round(sum(d["f2"]) / len(d["f2"]), 4) if d["f2"] else 0.0,
            }
            for rt, d in sorted(by_route.items())
        },
        "by_repo_macro_f1": {
            rp: {
                "n": len(vals),
                "macro_f1": round(sum(vals) / len(vals), 4),
                "macro_f2": round(sum(by_repo_f2[rp]) / len(by_repo_f2[rp]), 4),
            }
            for rp, vals in sorted(by_repo.items())
        },
        "telemetry": {
            "median_total_tokens": med_tok,
            "max_total_tokens": max(tok_sorted) if tok_sorted else 0,
            "over_200k_count": sum(1 for x in tok_sorted if x >= 200_000),
            "avg_predicted_tests_per_task": round(sum(pred_sizes) / len(pred_sizes), 2) if pred_sizes else 0.0,
            "repo_constraints_called_tasks": rc_calls,
            "compile_spec_card_called_tasks": csc_calls,
            "show_card_called_tasks": sc_calls,
            "audit_draft_called_tasks": ad_calls,
            "resolve_draft_called_tasks": rd_calls,
            "z3_called_tasks": z3_calls,
            "mypy_called_tasks": mypy_calls,
            "total_shell_commands": total_shell_cmds,
            "git_command_count": git_cmd_count,
            "git_grep_command_count": git_grep_cmd_count,
            "decisions_save_single_calls": decisions_save_single_calls,
            "decisions_save_batch_calls": decisions_save_batch_calls,
            "selected_decisions_recorded": selected_decisions_recorded,
            "excluded_decisions_recorded": excluded_decisions_recorded,
            "out_of_initial_card_prediction_share": (
                round(out_of_initial_card_preds / total_predicted_methods, 4) if total_predicted_methods else 0.0
            ),
            "unreviewed_clause_rate": (
                round(unreviewed_clauses_total / declared_clauses_total, 4) if declared_clauses_total else 0.0
            ),
            "trigger_aligned_source_expanded_rate": (
                round(trigger_aligned_expanded_total / trigger_aligned_cands_total, 4)
                if trigger_aligned_cands_total
                else None
            ),
            "followup_search_after_card_tasks": followup_search_tasks,
            "followup_search_valid_tp_yield": followup_search_tp_yield,
            "openspec_ceremony_commands": openspec_ceremony_cmds,
            "openspec_ceremony_share": round(openspec_ceremony_cmds / total_shell_cmds, 4) if total_shell_cmds else 0.0,
            "openspec_instructions_design_tasks": inst_design_tasks,
            "openspec_validate_tasks": os_validate_tasks,
            "openspec_validate_failures": os_validate_fails,
            "openspec_context_or_list_tasks": os_ctx_list_tasks,
            "openspec_status_total_calls": os_status_calls,
            "decisions_validation_errors": decisions_err_count,
            "avg_openspec_instructions_echo_bytes": round(openspec_inst_echo_bytes / len(plan["targets"]), 1) if plan["targets"] else 0.0,
        },
    }
    write_json(output_dir / "aggregate-metrics.json", summary)
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--data-root", type=Path, required=True)
    p_prep.add_argument("--split", required=True, choices=("train", "dev", "id_test", "ood_test"))
    p_prep.add_argument("--subset-mode", default="active", choices=("active", "negative", "full"))
    p_prep.add_argument("--output", type=Path, required=True)
    p_prep.add_argument("--no-ti", action="store_true")
    p_prep.add_argument("--spec-version", default="v2.4", choices=("v2.4", "v3", "v4", "v4.1", "v4.2", "v4.3", "v4.4", "v4.5", "v4.6a", "v4.6b"))
    p_prep.add_argument("--skill-mode", default="auto", choices=("auto", "v4.6a-detect", "v4.6b-detect", "v4.5-detect", "v4.4-detect", "v4.3-detect", "vanilla"))
    p_prep.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)
    p_prep.add_argument("--implicit-probe", dest="implicit_probe", action="store_true", default=True)
    p_prep.add_argument("--no-implicit-probe", dest="implicit_probe", action="store_false")
    p_prep.add_argument("--v4-spec-compiler", dest="v4_spec_compiler", action="store_true", default=True)
    p_prep.add_argument("--no-v4-spec-compiler", dest="v4_spec_compiler", action="store_false")
    p_prep.add_argument("--v4-repo-graph", dest="v4_repo_graph", action="store_true", default=True)
    p_prep.add_argument("--no-v4-repo-graph", dest="v4_repo_graph", action="store_false")
    p_prep.add_argument("--v4-short-circuit", dest="v4_short_circuit", action="store_true", default=True)
    p_prep.add_argument("--no-v4-short-circuit", dest="v4_short_circuit", action="store_false")

    p_probe = sub.add_parser("probe")
    p_probe.add_argument("--output", type=Path, required=True)

    p_auth = sub.add_parser("authorize")
    p_auth.add_argument("--output", type=Path, required=True)
    p_auth.add_argument("--note", default="Explicitly authorized by user")

    p_run = sub.add_parser("run")
    p_run.add_argument("--output", type=Path, required=True)
    p_run.add_argument("--authorize-live-models", action="store_true")
    p_run.add_argument("--max-parallel", type=int, default=3)

    p_eval = sub.add_parser("evaluate-aggregate")
    p_eval.add_argument("--data-root", type=Path, required=True)
    p_eval.add_argument("--output", type=Path, required=True)

    args = parser.parse_args()
    if args.action == "prepare":
        res = prepare_split_run(
            data_root=args.data_root,
            split_name=args.split,
            output_dir=args.output,
            with_ti=not args.no_ti,
            spec_version=args.spec_version,
            implicit_probe=args.implicit_probe,
            subset_mode=args.subset_mode,
            v4_spec_compiler=args.v4_spec_compiler,
            v4_repo_graph=args.v4_repo_graph,
            v4_short_circuit=args.v4_short_circuit,
            skill_mode=args.skill_mode,
            model_profile=args.model_profile,
        )
        print(json.dumps({
            "status": "PREPARED",
            "version": res["version"],
            "model_profile": res["model_profile"],
            "model_slug": res["model_slug"],
            "pending_runs": res["pending_run_count"],
            "reused": res["reused_sealed_count"],
        }))
        return 0
    if args.action == "probe":
        res = run_offline_probes(args.output)
        print(json.dumps({"status": res["status"], "probed_repositories": res["probed_repositories"]}))
        return 0
    if args.action == "authorize":
        res = authorize_output(args.output, note=args.note)
        print(json.dumps({"status": res["status"], "target_limit": res["target_limit"], "plan_sha256": res["plan_sha256"]}))
        return 0
    if args.action == "run":
        res = run_authorized_targets(args.output, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(res))
        return 0
    if args.action == "evaluate-aggregate":
        res = evaluate_aggregate(data_root=args.data_root, output_dir=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
