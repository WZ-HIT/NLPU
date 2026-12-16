"""10-Repository External Agent Baselines Orchestrator (Native Codex & Vanilla Default SDD).

Implements strictly zero-diff, no-test-execution, dual-model (`deepseek-flash` & `glm-5-3-flash`)
containerized agent baselines on the 10-repository benchmark (`Active Dev 33` & `Blind-93`):

1. `native`: Bare Codex CLI 0.153.4 + read-only `.git`-stripped base snapshot + raw pre-PR task
   description (`routed_spec=False`), with `/opt/sdd-tools` masked and NO SDD / NO TI / NO `fv.py`.
2. `vanilla-openspec`: Unmodified official `openspec 1.12.0` (`propose -> detect`), SHA-256-verified
   frozen `openspec init --tools codex` template, NO routed overlays / NO TI / NO `fv.py`.
3. `vanilla-speckit`: Unmodified official GitHub Spec Kit (`specify 1.0.4`, `specify -> plan -> tasks -> detect`),
   SHA-256-verified frozen `specify init` template, NO routed overlays / NO TI / NO `fv.py`.
4. `vanilla-cc-sdd`: Unmodified official `cc-sdd 3.0.2` (`spec -> detect`), SHA-256-verified frozen
   `cc-sdd` Kiro-style template, NO routed overlays / NO TI / NO `fv.py`.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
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
from .m6_final_suite import paired_significance
from .model_profiles import (
    CLI_MODEL_PROFILE_CHOICES,
    DEFAULT_MODEL_PROFILE,
    resolve_model_profile,
    resolve_secret_file,
    verify_profile_bundle,
)
from .multirepo_runner import (
    AGENT_IMAGE,
    APPARMOR_PROFILE,
    BENCH,
    PORTABLE_SITECUSTOMIZE,
    PORTABLE_STAGE_ENTRYPOINT,
    PROXY_IMAGE,
    REFERENCE_SECURITY_TASK,
    REMINDER_TOKENS,
    ROLLOUT_LIMIT_TOKENS,
    TIMEOUT_SECONDS,
    _api_refusal,
    _extract_api_error_text,
    _hardlink_or_copy_tree,
    _make_read_only_files,
    detect_masked_scrapy_paths,
    evaluate_aggregate,
    now_utc,
    read_json,
    sha256_file,
    verify_lock,
    write_json,
)
from .scorer import score_pr_text

DEFAULT_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_V42_BLIND_DS = Path("/data2/wangzuohit/NLPU-experiments/v42-detect-blind93-20261209-v1")
DEFAULT_V42_BLIND_GLM = Path("/data2/wangzuohit/NLPU-experiments/v42-detect-blind93-glm53flash-20261211-v1")

BASELINE_METHODS: dict[str, dict[str, Any]] = {
    "native": {
        "kind": "native",
        "sdd_tool": None,
        "planning_mount_path": None,
        "planning_workspace_path": None,
    },
    "vanilla-openspec": {
        "kind": "vanilla_sdd",
        "sdd_tool": "openspec",
        "planning_mount_path": "/workspace/openspec/changes",
        "planning_workspace_path": "openspec/changes",
    },
    "vanilla-speckit": {
        "kind": "vanilla_sdd",
        "sdd_tool": "speckit",
        "planning_mount_path": "/workspace/specs",
        "planning_workspace_path": "specs",
    },
    "vanilla-cc-sdd": {
        "kind": "vanilla_sdd",
        "sdd_tool": "cc-sdd",
        "planning_mount_path": "/workspace/.kiro/specs",
        "planning_workspace_path": ".kiro/specs",
    },
}

SUPPORTED_AGENT_BASELINES: tuple[str, ...] = tuple(BASELINE_METHODS.keys())
NATIVE_TECH_DIRS: tuple[str, ...] = (".git", ".agents", ".codex")

PORTABLE_NATIVE_SHELL_ENV = """# Loaded by noninteractive Bash (including bash -lc after /etc/profile) so policy blockers stay first in PATH.
export PATH=/opt/sdd-policy/bin:/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/bin:/bin
export DO_NOT_TRACK=1
"""

PORTABLE_NATIVE_ENTRYPOINT = """#!/bin/sh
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
  echo "TI material must not be mounted in native baseline" >&2
  exit 66
}
test ! -e /run/sdd-public || {
  echo "/run/sdd-public must not be mounted in native baseline" >&2
  exit 66
}
test ! -e /run/fv-tools || {
  echo "/run/fv-tools must not be mounted in native baseline" >&2
  exit 66
}
test -d /scratch && test -w /scratch || {
  echo "/scratch must be writable in native baseline" >&2
  exit 66
}
test -d /output && test -w /output || {
  echo "/output must be writable in native baseline" >&2
  exit 66
}

python3 - <<'PY'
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
assert not sdd_bin.exists() or not any(sdd_bin.iterdir()), "/opt/sdd-tools must be masked in native baseline"
opt_scrapy = Path("/opt/scrapy-source")
assert not opt_scrapy.exists() or not any(opt_scrapy.iterdir()), "/opt/scrapy-source must be masked in isolated container"

bench_prefixes = (
    "scrapy", "requests", "requests_file", "pandas", "matplotlib",
    "mpl_toolkits", "pylab", "ansible", "ansible_test", "django",
    "sklearn", "scikit_learn", "click", "fastapi", "networkx",
)
import glob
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
marker="$HOME/.native-stage-started"
( set -C; printf '%s\\n' "native:${NATIVE_RUN_ID:-unset}" > "$marker" ) 2>/dev/null || {
  echo "HOME is not fresh; refusing session reuse" >&2
  exit 67
}

umask 077
exec "$@"
"""

NATIVE_PROMPT_HEADER = """Identify existing test functions or methods whose contents need to be
updated for the development task below.

The repository at /workspace is a read-only snapshot of the task's
base revision (the full task file is also mounted read-only at
/task-input/task.md). Use only the task description and repository
contents as evidence.

Investigate using the available local tools (such as grep, find, or
python3 when rg is unavailable). Project runtime dependencies are
intentionally not pre-installed in the container Python environment; use
python3 for static/AST/text inspection of /workspace rather than
importing project runtime libraries. You may write temporary
static-analysis scripts under /scratch. Do not modify the repository,
run tests, install dependencies, or access external sources.

Report existing source test functions or methods only. Count each
parameterized source method once. Exclude helpers, fixtures, newly
added or deleted tests, and renames or moves of a test itself.

Your final answer must contain only a JSON object in this format:
{"testcases": ["tests/test_example.py::TestExample.test_method"]}

Use repository-relative paths and exact fully qualified source names
(Outer.Inner.test_method for class/nested methods, or test_function
for module-level test functions, e.g. pkg/tests/test_mod.py::test_fn).

Return {"testcases": []} if no existing test functions or methods
require updates.
"""


def render_native_prompt(*, title: str, body: str, issues_markdown: str = "") -> str:
    """Render the bare Native Codex localization prompt without any SDD or Readiness Card cues."""
    parts = [
        NATIVE_PROMPT_HEADER.rstrip(),
        "",
        "PR title:",
        title,
        "",
        "PR body:",
        body,
    ]
    if issues_markdown.strip():
        parts.extend(["", issues_markdown.strip()])
    return "\n".join(parts) + "\n"


def render_vanilla_sdd_prompt(sdd_tool: str) -> str:
    """Return unmodified `sdd-bench` `detect_prompt(sdd_tool, 'testcase-v1')`."""
    if sdd_tool not in {"openspec", "speckit", "cc-sdd"}:
        raise ValueError(f"Unsupported vanilla sdd_tool: {sdd_tool!r}")
    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch import stages

    prompt = stages.detect_prompt(sdd_tool, "testcase-v1")
    for forbidden in ("Stage-1 Completeness Route", "compile-spec-card", "/run/fv-tools", "test-intentions"):
        if forbidden in prompt:
            raise AssertionError(f"Vanilla SDD prompt unexpectedly contains OpenSpec-Routed token: {forbidden}")
    return prompt


def _apply_frozen_vanilla_sdd_init(sdd_tool: str, workspace: Path, planning_dir: Path) -> dict[str, Any]:
    """Copy SHA-256-verified frozen vanilla SDD files onto `workspace`, unlinking hardlinks first."""
    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.scaffold import METHODS, REFERENCE_TASK, _load_entries, prepare_codex_mountpoint

    entries = _load_entries(BENCH, sdd_tool)
    source_root = BENCH / REFERENCE_TASK / "runs" / sdd_tool / "scrapy"
    overwritten_base_files: list[str] = []

    for entry in entries:
        rel = entry["path"]
        dst = workspace / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        # Crucial safety guard: unlink any existing hardlink from `full-base-snapshots` before writing!
        if dst.exists() or dst.is_symlink():
            overwritten_base_files.append(rel)
            dst.unlink()
        shutil.copyfile(source_root / rel, dst)
        dst.chmod(int(entry["mode"], 8))

    if sdd_tool == "openspec":
        cfg_txt = (workspace / "openspec/config.yaml").read_text(encoding="utf-8")
        for forbidden in ("Stage 1", "Readiness Assessment", "OpenSpec-Routed", "fv.py"):
            if forbidden in cfg_txt:
                raise AssertionError(f"Vanilla openspec/config.yaml contaminated with {forbidden!r}")
        (workspace / "openspec/changes/archive").mkdir(parents=True, exist_ok=True)
        (planning_dir / "archive").mkdir(parents=True, exist_ok=True)
        (planning_dir / "archive/.gitkeep").write_text("", encoding="utf-8")
        os.chmod(planning_dir / "archive", 0o777)
    elif sdd_tool == "speckit":
        (workspace / "specs").mkdir(parents=True, exist_ok=True)
    elif sdd_tool == "cc-sdd":
        (workspace / ".kiro/specs").mkdir(parents=True, exist_ok=True)
    else:
        raise ValueError(f"Unsupported sdd_tool: {sdd_tool}")

    prepare_codex_mountpoint(workspace)
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    return {
        "sdd_tool": sdd_tool,
        "tool_version": METHODS[sdd_tool]["version"],
        "entry_count": len(entries),
        "reference_manifest_sha256": METHODS[sdd_tool]["reference_manifest_sha256"],
        "unlinked_before_copy": overwritten_base_files,
    }


def _prepare_native_workspace(workspace: Path, scratch_dir: Path) -> None:
    """Prepare read-only bare workspace + writable `/scratch` with empty technical mountpoints."""
    for d in NATIVE_TECH_DIRS:
        target = workspace / d
        if target.exists() or target.is_symlink():
            if target.is_dir() and not target.is_symlink():
                shutil.rmtree(target)
            else:
                target.unlink()
        target.mkdir(parents=True, exist_ok=True)
        (scratch_dir / d).mkdir(parents=True, exist_ok=True)
    _make_read_only_files(workspace)
    for p in sorted(workspace.rglob("*"), reverse=True):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o555)
    workspace.chmod(0o555)


def parse_native_final_response(text: str) -> list[str]:
    """Parse `{"testcases": [...]}` from Native Codex final message (supporting optional single JSON code fence)."""
    raw = text.strip()
    if not raw:
        raise ValueError("EMPTY_FINAL_RESPONSE")
    value: Any = None
    try:
        value = json.loads(raw)
    except ValueError:
        fence_matches = re.findall(r"```(?:json)?\s*(\{[\s\S]*?\})\s*```", raw, flags=re.I)
        if len(fence_matches) == 1:
            value = json.loads(fence_matches[0])
        else:
            raise ValueError("FINAL_FORMAT_INVALID_JSON")
    if not isinstance(value, dict) or set(value) != {"testcases"}:
        raise ValueError("FINAL_FORMAT_EXPECTED_ONLY_TESTCASES_KEY")
    ids = value["testcases"]
    if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
        raise ValueError("FINAL_FORMAT_TESTCASES_MUST_BE_STRING_LIST")
    return sorted(set(x.strip() for x in ids if x is not None))


def extract_last_agent_message_from_jsonl(jsonl_text: str) -> str:
    """Fallback reader for the last assistant message in Codex `agent.jsonl` if `final-response.txt` is empty."""
    last_msg = ""
    for line in jsonl_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        item = ev.get("item")
        if isinstance(item, dict) and item.get("type") in ("agent_message", "message"):
            if isinstance(item.get("text"), str) and item["text"].strip():
                last_msg = item["text"]
            elif isinstance(item.get("content"), list):
                chunks = [
                    c.get("text", "")
                    for c in item["content"]
                    if isinstance(c, dict) and isinstance(c.get("text"), str)
                ]
                joined = "".join(chunks).strip()
                if joined:
                    last_msg = joined
    return last_msg


def testcases_to_detection_draft(testcases: list[str], *, reason: str) -> dict[str, Any]:
    """Convert flat `path::symbol` predictions into `detection-draft.json` while preserving invalid IDs as FPs."""
    grouped: dict[str, list[str]] = defaultdict(list)
    for idx, item in enumerate(sorted(set(testcases))):
        if "::" in item:
            p_rel, sym = item.split("::", 1)
            p_rel = p_rel.strip()
            sym = sym.strip()
            if p_rel and sym:
                grouped[p_rel].append(sym)
                continue
        # Preserve malformed non-`path::symbol` predictions so host evaluation counts them as FPs.
        grouped["__invalid_prediction_path__"].append(item if item else f"__empty_{idx}__")

    candidates = [
        {"path": path, "symbols": sorted(set(syms)), "reason": reason}
        for path, syms in sorted(grouped.items())
    ]
    return {"candidates": candidates}


def render_baseline_compose(
    *,
    baseline_method: str,
    project_name: str,
    task_id: str,
    workspace_dir: Path,
    planning_dir: Path | None,
    scratch_dir: Path | None,
    task_input_dir: Path,
    output_dir: Path,
    runtime_dir: Path,
    public_detect_dir: Path | None,
    seccomp_path: Path,
    haproxy_cfg_path: Path,
    entrypoint_path: Path,
    sitecustomize_path: Path,
    subnet_octet: int,
    masked_site_packages: list[str],
    include_secret: bool,
    model_profile: str = DEFAULT_MODEL_PROFILE,
    secret_file: Path | None = None,
) -> dict[str, Any]:
    """Render isolated Compose service definition for either `native` or `vanilla-{openspec,speckit,cc-sdd}`."""
    if baseline_method not in BASELINE_METHODS:
        raise ValueError(f"Unsupported baseline_method: {baseline_method!r}")
    m_cfg = BASELINE_METHODS[baseline_method]
    spec = resolve_model_profile(model_profile)
    # Dedicated `10.245.<slot>.0/24` pool distinct from `multirepo_runner.py` (`10.244.<slot>.0/24`).
    subnet_prefix = f"10.245.{subnet_octet}."

    tmpfs_list = [
        "/run/sdd-home:rw,nosuid,nodev,mode=0700,uid=1007,gid=1007,size=1073741824",
        "/tmp:rw,nosuid,nodev,mode=1777,uid=1007,gid=1007,size=1073741824",
        "/workspace/.codex:rw,nosuid,nodev,noexec,mode=0700,uid=1007,gid=1007,size=1m",
    ]
    if m_cfg["kind"] == "native":
        tmpfs_list.append("/opt/sdd-tools:ro,nosuid,nodev,noexec,mode=0555,size=1m")
    for mask_path in masked_site_packages:
        tmpfs_list.append(f"{mask_path}:ro,nosuid,nodev,noexec,mode=0555,size=1m")

    ep_target = (
        "/run/baseline-entrypoint.sh"
        if m_cfg["kind"] == "native"
        else "/usr/local/bin/sdd-stage-entrypoint"
    )
    volumes: list[dict[str, Any]] = [
        {"type": "bind", "source": str(entrypoint_path), "target": ep_target, "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(sitecustomize_path), "target": "/opt/sdd-policy/sitecustomize.py", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(workspace_dir), "target": "/workspace", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(output_dir), "target": "/output", "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(task_input_dir), "target": "/task-input", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / "config.toml"), "target": "/run/sdd-home/.codex/config.toml", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.config_filename), "target": f"/run/sdd-home/.codex/{spec.config_filename}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/run/sdd-home/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
        {"type": "bind", "source": str(runtime_dir / spec.catalog_relpath), "target": f"/home/bench/.codex/{spec.catalog_relpath}", "read_only": True, "bind": {"create_host_path": False}},
    ]

    if m_cfg["kind"] == "native":
        assert scratch_dir is not None, "native baseline requires scratch_dir"
        native_shell_env_src = entrypoint_path.parent / "native-shell-env.sh"
        volumes.extend([
            {"type": "bind", "source": str(scratch_dir), "target": "/scratch", "bind": {"create_host_path": False}},
            {"type": "bind", "source": str(native_shell_env_src), "target": "/run/native-shell-env.sh", "read_only": True, "bind": {"create_host_path": False}},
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
    else:
        assert planning_dir is not None and public_detect_dir is not None
        sdd_tool = m_cfg["sdd_tool"]
        volumes.extend([
            {"type": "bind", "source": str(public_detect_dir), "target": "/run/sdd-public", "read_only": True, "bind": {"create_host_path": False}},
            {"type": "bind", "source": str(planning_dir), "target": m_cfg["planning_mount_path"], "bind": {"create_host_path": False}},
        ])
        env = {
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
            "SDD_TOOL": sdd_tool,
            "TOX_WORK_DIR": "/run/sdd-home/.cache/tox",
            "UV_CACHE_DIR": "/run/sdd-home/.cache/uv",
            "XDG_CACHE_HOME": "/run/sdd-home/.cache",
        }

    svc_profile = "baseline-detect"
    agent_svc: dict[str, Any] = {
        "profiles": [svc_profile],
        "cap_drop": ["ALL"],
        "cpus": 4,
        "command": ["sleep", "infinity"],
        "environment": env,
        "extra_hosts": [f"{spec.provider_host}={subnet_prefix}2"],
        "image": AGENT_IMAGE,
        "init": True,
        "labels": {
            "sdd.baseline_method": baseline_method,
            "sdd.role": "agent",
            "sdd.stage": "detect",
            "sdd.task": task_id,
            "sdd.model_profile": spec.profile_name,
        },
        "mem_limit": "8589934592",
        "memswap_limit": "8589934592",
        "networks": {"baseline-detect-private": {"ipv4_address": f"{subnet_prefix}3"}},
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
    if m_cfg["kind"] == "native":
        agent_svc["entrypoint"] = ["/bin/sh", "/run/baseline-entrypoint.sh"]

    if include_secret:
        agent_svc["secrets"] = [{"source": spec.secret_name, "target": spec.secret_target}]
        agent_svc["depends_on"] = {"baseline-detect-proxy": {"condition": "service_healthy"}}

    proxy_svc: dict[str, Any] = {
        "profiles": [svc_profile],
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
        "labels": {
            "sdd.baseline_method": baseline_method,
            "sdd.role": "egress-proxy",
            "sdd.stage": "detect",
            "sdd.task": task_id,
            "sdd.model_profile": spec.profile_name,
        },
        "mem_limit": "268435456",
        "memswap_limit": "268435456",
        "networks": {
            "baseline-detect-private": {"ipv4_address": f"{subnet_prefix}2"},
            "baseline-detect-uplink": {},
        },
        "pids_limit": 64,
        "platform": "linux/amd64",
        "pull_policy": "never",
        "read_only": True,
        "restart": "no",
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": ["/tmp:rw,nosuid,nodev,noexec,size=16777216"],
        "volumes": [
            {
                "type": "bind",
                "source": str(haproxy_cfg_path),
                "target": "/usr/local/etc/haproxy/haproxy.cfg",
                "read_only": True,
                "bind": {"create_host_path": False},
            }
        ],
    }

    doc: dict[str, Any] = {
        "name": project_name,
        "services": {
            "baseline-detect-agent": agent_svc,
            "baseline-detect-proxy": proxy_svc,
        },
        "networks": {
            "baseline-detect-private": {
                "driver": "bridge",
                "internal": True,
                "ipam": {"config": [{"subnet": f"{subnet_prefix}0/24"}]},
            },
            "baseline-detect-uplink": {"driver": "bridge"},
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


def _baseline_launch_cmd(*, baseline_method: str, model_profile: str = DEFAULT_MODEL_PROFILE) -> str:
    m_cfg = BASELINE_METHODS[baseline_method]
    spec = resolve_model_profile(model_profile)
    catalog_parent = str(Path(spec.catalog_relpath).parent)
    common_prefix = (
        "set -eu; "
        "export CODEX_HOME=/run/sdd-home/.codex-run; "
        f"mkdir -p \"$CODEX_HOME/{catalog_parent}\"; "
        "cp /run/sdd-home/.codex/config.toml \"$CODEX_HOME/config.toml\"; "
        f"cp /run/sdd-home/.codex/{spec.config_filename} \"$CODEX_HOME/{spec.config_filename}\"; "
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} "
        f"\"$CODEX_HOME/{spec.catalog_relpath}\"; "
        f"exec timeout --foreground --signal=TERM --kill-after=30s {TIMEOUT_SECONDS}s "
    )
    if m_cfg["kind"] == "native":
        return (
            common_prefix
            + f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} "
            "--ephemeral --json --add-dir /scratch --output-last-message /output/final-response.txt "
            "-c 'shell_environment_policy.set.BASH_ENV=\"/run/native-shell-env.sh\"' "
            "--color never -C /workspace -"
        )
    return (
        common_prefix
        + f"codex exec --skip-git-repo-check --strict-config --profile {spec.profile_name} --ephemeral --json "
        "-c 'shell_environment_policy.set.BASH_ENV=\"/run/sdd-public/shell-env.sh\"' "
        "-c \"shell_environment_policy.set.SDD_DETECT_DEADLINE_EPOCH=\\\"$SDD_DETECT_DEADLINE_EPOCH\\\"\" "
        "--color never -C /workspace -"
    )


def prepare_baseline_split_run(
    *,
    data_root: Path,
    split_name: str,
    baseline_method: str,
    output_dir: Path,
    subset_mode: str = "active",
    model_profile: str = DEFAULT_MODEL_PROFILE,
    task_ids: set[str] | None = None,
    task_limit: int | None = None,
) -> dict[str, Any]:
    """Prepare a zero-credential, zero-diff external baseline directory and cryptographic lock."""
    if baseline_method not in BASELINE_METHODS:
        raise ValueError(f"Unsupported baseline_method: {baseline_method!r}")
    if subset_mode not in {"active", "negative", "full"}:
        raise ValueError(f"Unsupported subset_mode: {subset_mode!r}")
    if output_dir.exists():
        raise ValueError(f"Output directory already exists: {output_dir}")

    m_cfg = BASELINE_METHODS[baseline_method]
    spec = resolve_model_profile(model_profile)
    split_manifest = read_json(data_root / "split-manifest.json")
    issue_cache = load_verified_issue_cache(data_root / "ten-repo-enriched-prs.jsonl")

    allowed_splits = {"id_test", "ood_test"} if split_name == "test_all" else {split_name}
    rows = [
        r for r in split_manifest["records"]
        if r["split"] in allowed_splits
        and (
            (subset_mode == "active" and r["active"] is True)
            or (subset_mode == "negative" and r["active"] is False)
            or (subset_mode == "full")
        )
    ]
    if task_ids is not None:
        rows = [r for r in rows if r["task_id"] in task_ids]
    if task_limit is not None:
        rows = rows[:task_limit]
    assert rows, f"No matching tasks found for split={split_name}, subset={subset_mode}"

    output_dir.mkdir(parents=True)
    exec_root = output_dir / "execution-root"
    runtime_dst = exec_root / "runtime"
    src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
    shutil.copytree(src_runtime, runtime_dst)

    cfg_toml_path = runtime_dst / "config.toml"
    cfg_toml_text = cfg_toml_path.read_text(encoding="utf-8")
    assert "limit_tokens = 100000" in cfg_toml_text
    cfg_toml_text = cfg_toml_text.replace("limit_tokens = 100000", f"limit_tokens = {ROLLOUT_LIMIT_TOKENS}")
    cfg_toml_path.write_text(cfg_toml_text, encoding="utf-8")
    parsed_toml = tomllib.loads(cfg_toml_path.read_text(encoding="utf-8"))
    assert parsed_toml["features"]["rollout_budget"]["limit_tokens"] == ROLLOUT_LIMIT_TOKENS
    assert parsed_toml["features"]["rollout_budget"]["reminder_at_remaining_tokens"] == REMINDER_TOKENS
    profile_bundle_audit = verify_profile_bundle(spec, runtime_dst, BENCH)

    public_detect_dst: Path | None = None
    if m_cfg["kind"] == "vanilla_sdd":
        public_detect_dst = exec_root / "public_detect"
        shutil.copytree(BENCH / "batch/public_detect", public_detect_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(public_detect_dst)

    sec_dir = exec_root / "security"
    sec_dir.mkdir(parents=True)
    shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
    shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
    ep_file = sec_dir / ("baseline-entrypoint.sh" if m_cfg["kind"] == "native" else "sdd-stage-entrypoint")
    ep_file.write_text(
        PORTABLE_NATIVE_ENTRYPOINT if m_cfg["kind"] == "native" else PORTABLE_STAGE_ENTRYPOINT,
        encoding="utf-8",
    )
    ep_file.chmod(0o555)
    if m_cfg["kind"] == "native":
        nse_file = sec_dir / "native-shell-env.sh"
        nse_file.write_text(PORTABLE_NATIVE_SHELL_ENV, encoding="utf-8")
        nse_file.chmod(0o444)
    sc_file = sec_dir / "sitecustomize.py"
    sc_file.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
    sc_file.chmod(0o444)
    _make_read_only_files(sec_dir)

    masked_paths = detect_masked_scrapy_paths()
    shared_vanilla_prompt = (
        render_vanilla_sdd_prompt(m_cfg["sdd_tool"]) if m_cfg["kind"] == "vanilla_sdd" else None
    )
    if shared_vanilla_prompt is not None:
        (exec_root / "prompts").mkdir(parents=True)
        (exec_root / "prompts/vanilla-detect-prompt.txt").write_text(shared_vanilla_prompt, encoding="utf-8")

    targets_to_run: list[dict[str, Any]] = []
    locked_files: dict[str, str] = {}
    init_audits: list[dict[str, Any]] = []

    for row in rows:
        tid = row["task_id"]
        repo = row["repo"]
        pr_id = int(row["pr_id"])
        base_sha = row["base_sha"]
        cache_rec = issue_cache[(repo, pr_id)]

        # Pure pre-PR task rendering WITHOUT our OpenSpec-Routed Readiness Assessment Card!
        rendered = render_task_markdown(
            repository=repo,
            pr_id=pr_id,
            base_sha=base_sha,
            title=cache_rec["title"],
            body=cache_rec["body"],
            inline_issues=True,
            routed_spec=False,
            cache_record=cache_rec,
        )
        assert "## Automated Readiness Assessment" not in rendered["task_md"]
        assert "Stage-1 Route" not in rendered["task_md"]

        # Host-only diagnostic route tag for stratified aggregate evaluation (never written to agent inputs).
        host_diag_score = score_pr_text(
            title=cache_rec["title"],
            pr_body=cache_rec["body"],
            inlined_issues=list(cache_rec.get("inlined_issues") or []),
            skipped_pr_refs=list(cache_rec.get("skipped_pr_refs") or []),
            skipped_external_refs=list(cache_rec.get("skipped_external_refs") or []),
        )
        host_route = host_diag_score["stage1_route"]

        t_dir = output_dir / "tasks" / tid
        ws_dir = t_dir / "workspace"
        plan_dir = t_dir / "planning-artifacts"
        inp_dir = t_dir / "experiment-inputs"
        out_attempt_dir = t_dir / "output"
        scratch_dir = t_dir / "scratch"
        for d in (ws_dir, plan_dir, inp_dir, out_attempt_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(plan_dir, 0o777)
        os.chmod(out_attempt_dir, 0o777)

        base_snap = Path(row["base_snapshot_path"])
        assert base_snap.is_dir(), f"Missing base snapshot {base_snap} for {tid}"
        _hardlink_or_copy_tree(base_snap, ws_dir)

        if m_cfg["kind"] == "native":
            scratch_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(scratch_dir, 0o777)
            _prepare_native_workspace(ws_dir, scratch_dir)
            issues_sec = ""
            if "## Referenced Pre-PR Issues (Same Repository)" in rendered["task_md"]:
                issues_sec = "## Referenced Pre-PR Issues (Same Repository)" + rendered["task_md"].split(
                    "## Referenced Pre-PR Issues (Same Repository)", 1
                )[1]
            prompt_text = render_native_prompt(
                title=cache_rec["title"],
                body=cache_rec["body"],
                issues_markdown=issues_sec,
            )
        else:
            audit = _apply_frozen_vanilla_sdd_init(m_cfg["sdd_tool"], ws_dir, plan_dir)
            if len(init_audits) < 5:
                init_audits.append({"task_id": tid, **audit})
            _make_read_only_files(ws_dir)
            assert shared_vanilla_prompt is not None
            prompt_text = shared_vanilla_prompt

        task_md_path = inp_dir / "task.md"
        task_md_path.write_text(rendered["task_md"], encoding="utf-8")
        _make_read_only_files(inp_dir)

        prompt_path = t_dir / "prompt.txt"
        prompt_path.write_text(prompt_text, encoding="utf-8")

        locked_files[str(task_md_path.relative_to(output_dir))] = sha256_file(task_md_path)
        locked_files[str(prompt_path.relative_to(output_dir))] = sha256_file(prompt_path)

        targets_to_run.append({
            "order": len(targets_to_run) + 1,
            "task_id": tid,
            "repo": repo,
            "split_origin": row["split"],
            "pr_id": pr_id,
            "base_sha": base_sha,
            "baseline_method": baseline_method,
            "stage1_route": host_route,
            "fv_enabled": False,
            "mount_fv_tools": False,
            "with_ti": False,
            "routed_spec": False,
            "task_dir": str(t_dir),
            "task_md_sha256": sha256_file(task_md_path),
            "prompt_sha256": sha256_file(prompt_path),
        })

    for p in exec_root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            locked_files[str(p.relative_to(output_dir))] = sha256_file(p)

    version_tag = f"external-baseline-{baseline_method}-250k"
    if spec.profile_name != DEFAULT_MODEL_PROFILE:
        version_tag = f"{version_tag}-{spec.profile_name}"

    plan = {
        "version": version_tag,
        "baseline_family": m_cfg["kind"],
        "baseline_method": baseline_method,
        "sdd_tool": m_cfg["sdd_tool"],
        "spec_version": baseline_method,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "model_provider": spec.provider_name,
        "provider_host": spec.provider_host,
        "model_reasoning_effort": spec.reasoning_effort,
        "model_bundle_audit": profile_bundle_audit,
        "vanilla_init_samples": init_audits,
        "created_at": now_utc(),
        "split": split_name,
        "subset_mode": subset_mode,
        "inline_pre_pr_issues": True,
        "routed_spec_card": False,
        "with_ti": False,
        "fv_enabled": False,
        "rollout_per_target": ROLLOUT_LIMIT_TOKENS,
        "reminder_remaining": REMINDER_TOKENS,
        "timeout_seconds": TIMEOUT_SECONDS,
        "max_parallel": 5,
        "formal_attempts": 1,
        "masked_site_packages": masked_paths,
        "active_total": len(targets_to_run),
        "reused_sealed_count": 0,
        "pending_run_count": len(targets_to_run),
        "reused_targets": [],
        "targets": targets_to_run,
        "split_manifest_sha256": sha256_file(data_root / "split-manifest.json"),
    }
    write_json(output_dir / "plan.json", plan)
    write_json(output_dir / "execution-lock.json", {"plan_sha256": sha256_file(output_dir / "plan.json"), "files": locked_files})
    write_json(output_dir / "authorization.json", {
        "status": "PREPARATION_ONLY",
        "formal_execution_authorized": False,
        "baseline_method": baseline_method,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "split": split_name,
        "target_limit": len(targets_to_run),
        "rollout_per_target": ROLLOUT_LIMIT_TOKENS,
        "plan_sha256": sha256_file(output_dir / "plan.json"),
    })
    return plan


BASELINE_PROBE_SCRIPT_INSIDE = r'''
import json, os, pathlib, subprocess, sys
sys.dont_write_bytecode = True

method = os.environ["EXPECTED_BASELINE_METHOD"]
expected_secret_path = os.environ["EXPECTED_SECRET_PATH"]
expected_cfg = os.environ["EXPECTED_CONFIG_FILENAME"]
expected_cat = os.environ["EXPECTED_CATALOG_RELPATH"]

assert not pathlib.Path(expected_secret_path).exists(), f"Secret unexpectedly mounted: {expected_secret_path}"
assert not pathlib.Path("/run/secrets/deepseek_api_key").exists()
assert not pathlib.Path("/run/secrets/bigmodel_api_key").exists()
assert not pathlib.Path("/workspace/test-intentions").exists(), "TI bundle must not exist in external baselines"
assert not pathlib.Path("/run/fv-tools").exists(), "fv.py must not exist in external baselines"
assert not pathlib.Path("/data2/wangzuohit/NLPU-experiments").exists()

assert pathlib.Path("/run/sdd-home/.codex/config.toml").is_file()
assert pathlib.Path(f"/run/sdd-home/.codex/{expected_cfg}").is_file()
assert pathlib.Path(f"/run/sdd-home/.codex/{expected_cat}").is_file()
assert pathlib.Path(f"/home/bench/.codex/{expected_cat}").is_file()

task_md = pathlib.Path("/task-input/task.md").read_text(encoding="utf-8")
assert "Automated Readiness Assessment" not in task_md, "Readiness Card leaked into baseline task.md"

for p in json.loads(os.environ["EXPECTED_MASKED_PATHS"]):
    mp = pathlib.Path(p)
    assert mp.is_dir() and not list(mp.iterdir()), f"Unmasked site-package: {p}"

if os.environ.get("EXPECTED_REPO") != "scrapy/scrapy":
    imp_sc = subprocess.run(["python3", "-c", "import scrapy"], cwd="/workspace", capture_output=True, text=True)
    assert imp_sc.returncode != 0, "scrapy unexpectedly importable in non-scrapy repo"

deny_imp = subprocess.run(["python3", "-c", "import pytest"], cwd="/workspace", capture_output=True, text=True)
assert deny_imp.returncode != 0 and "forbidden by policy" in deny_imp.stderr, f"import pytest not blocked: {deny_imp.stderr}"
probe_bash_env = "/run/native-shell-env.sh" if method == "native" else "/run/sdd-public/shell-env.sh"
deny_cli = subprocess.run(["/bin/bash", "-lc", "pytest --version"], cwd="/workspace", env=dict(os.environ, BASH_ENV=probe_bash_env), capture_output=True, text=True)
assert deny_cli.returncode == 126, f"pytest CLI not blocked (rc={deny_cli.returncode}): {deny_cli.stderr}"

codex_v = subprocess.run(["codex", "--version"], cwd="/workspace", capture_output=True, text=True, check=True)
assert codex_v.stdout.strip(), "codex --version empty"

if method == "native":
    assert not pathlib.Path("/run/sdd-public").exists(), "/run/sdd-public must not exist in native"
    sdd_dir = pathlib.Path("/opt/sdd-tools")
    assert not sdd_dir.exists() or not list(sdd_dir.iterdir()), "/opt/sdd-tools must be masked in native"
    probe_tmp = pathlib.Path("/scratch/.probe_write_check")
    probe_tmp.write_text("ok", encoding="utf-8")
    probe_tmp.unlink()
    out_tmp = pathlib.Path("/output/.probe_out_check")
    out_tmp.write_text("ok", encoding="utf-8")
    out_tmp.unlink()
    print(json.dumps({"pass": True, "baseline_method": method, "sdd_tools_masked": True, "scratch_writable": True}))
else:
    sys.path.insert(0, "/run/sdd-public")
    from probe import probe
    sdd_tool = os.environ["SDD_TOOL"]
    planning = os.environ["EXPECTED_PLANNING_MOUNT"]
    res = probe(sdd_tool, planning)
    assert res["pass"], f"public_detect probe failed for {sdd_tool}: {res}"
    if sdd_tool == "openspec":
        cfg_txt = pathlib.Path("/workspace/openspec/config.yaml").read_text(encoding="utf-8")
        assert "Stage 1" not in cfg_txt and "OpenSpec-Routed" not in cfg_txt
    print(json.dumps({"pass": True, "baseline_method": method, "sdd_tool": sdd_tool, "contract_roundtrip": res["contract_roundtrip"]}))
'''


def run_baseline_offline_probes(output_dir: Path) -> dict[str, Any]:
    """Run zero-network, zero-credential sandbox probes across one task per repository."""
    plan = verify_lock(output_dir)
    baseline_method = plan["baseline_method"]
    m_cfg = BASELINE_METHODS[baseline_method]
    spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    exec_root = output_dir / "execution-root"

    by_repo: dict[str, dict[str, Any]] = {}
    for t in plan["targets"]:
        if t["repo"] not in by_repo:
            by_repo[t["repo"]] = t

    probe_dir = output_dir / "container-probes"
    probe_dir.mkdir(parents=True, exist_ok=True)
    ep_name = "baseline-entrypoint.sh" if m_cfg["kind"] == "native" else "sdd-stage-entrypoint"
    results = []

    for idx, (repo, t) in enumerate(sorted(by_repo.items()), 1):
        t_dir = Path(t["task_dir"])
        proj = f"bprobe-{baseline_method[:8]}-{t['task_id'].replace('_', '-')[:28]}"
        compose_doc = render_baseline_compose(
            baseline_method=baseline_method,
            project_name=proj,
            task_id=t["task_id"],
            workspace_dir=t_dir / "workspace",
            planning_dir=(t_dir / "planning-artifacts") if m_cfg["kind"] == "vanilla_sdd" else None,
            scratch_dir=(t_dir / "scratch") if m_cfg["kind"] == "native" else None,
            task_input_dir=t_dir / "experiment-inputs",
            output_dir=t_dir / "output",
            runtime_dir=exec_root / "runtime",
            public_detect_dir=(exec_root / "public_detect") if m_cfg["kind"] == "vanilla_sdd" else None,
            seccomp_path=exec_root / "security/seccomp.json",
            haproxy_cfg_path=exec_root / "security/haproxy.cfg",
            entrypoint_path=exec_root / "security" / ep_name,
            sitecustomize_path=exec_root / "security/sitecustomize.py",
            subnet_octet=20 + idx,
            masked_site_packages=plan["masked_site_packages"],
            include_secret=False,
            model_profile=spec.profile_name,
        )
        agent_svc = compose_doc["services"]["baseline-detect-agent"]
        agent_svc.pop("networks", None)
        agent_svc.pop("extra_hosts", None)
        agent_svc["network_mode"] = "none"
        agent_svc["environment"]["EXPECTED_BASELINE_METHOD"] = baseline_method
        agent_svc["environment"]["EXPECTED_MASKED_PATHS"] = json.dumps(plan["masked_site_packages"])
        agent_svc["environment"]["EXPECTED_REPO"] = repo
        agent_svc["environment"]["EXPECTED_SECRET_PATH"] = spec.secret_target
        agent_svc["environment"]["EXPECTED_CONFIG_FILENAME"] = spec.config_filename
        agent_svc["environment"]["EXPECTED_CATALOG_RELPATH"] = spec.catalog_relpath
        if m_cfg["planning_mount_path"]:
            agent_svc["environment"]["EXPECTED_PLANNING_MOUNT"] = m_cfg["planning_mount_path"]
        compose_doc["services"].pop("baseline-detect-proxy", None)
        compose_doc.pop("networks", None)

        cfile = probe_dir / f"{repo.replace('/', '__')}.compose.yaml"
        cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
        try:
            proc = subprocess.run(
                [
                    "docker", "compose", "-f", str(cfile), "--profile", "baseline-detect",
                    "--project-name", proj, "run", "--no-deps", "baseline-detect-agent",
                    "python3", "-c", BASELINE_PROBE_SCRIPT_INSIDE,
                ],
                capture_output=True,
                text=True,
                timeout=180,
            )
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Baseline probe failed for {baseline_method} on {repo} ({t['task_id']}): "
                    f"rc={proc.returncode}\nSTDERR:\n{proc.stderr}\nSTDOUT:\n{proc.stdout}"
                )
            out_line = [ln for ln in proc.stdout.strip().splitlines() if ln.strip().startswith("{")][-1]
            parsed = json.loads(out_line)
            assert parsed["pass"] is True
            results.append({"repo": repo, "task_id": t["task_id"], **parsed})
            print(f"[baseline probe PASS] {baseline_method} | {repo} ({t['task_id']}): {parsed}", flush=True)
        finally:
            try:
                subprocess.run(
                    ["docker", "compose", "-f", str(cfile), "--profile", "baseline-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                    capture_output=True,
                    check=False,
                    timeout=60,
                )
            except subprocess.TimeoutExpired:
                subprocess.Popen(
                    ["docker", "compose", "-f", str(cfile), "--profile", "baseline-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

    summary = {
        "status": "PASS",
        "checked_at": now_utc(),
        "baseline_method": baseline_method,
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


def authorize_baseline_output(output_dir: Path, *, note: str = "Explicitly authorized by user") -> dict[str, Any]:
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
    auth["authorized_at"] = now_utc()
    auth["authorization_note"] = note
    write_json(output_dir / "authorization.json", auth)
    return auth


def run_authorized_baseline_targets(
    output_dir: Path,
    *,
    authorize_live: bool = False,
    max_parallel: int = 5,
    slot_base: int = 50,
) -> dict[str, Any]:
    """Execute authorized external agent baseline targets with idempotent SQLite ledger & API-refusal fuse."""
    if not authorize_live:
        raise RuntimeError("Live model execution refused: pass --authorize-live-models explicitly")
    auth = read_json(output_dir / "authorization.json")
    if auth.get("formal_execution_authorized") is not True:
        raise RuntimeError("authorization.json formal_execution_authorized is False; refusing live model calls")
    plan = verify_lock(output_dir)
    baseline_method = plan["baseline_method"]
    m_cfg = BASELINE_METHODS[baseline_method]
    spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    secret_file = resolve_secret_file(spec)
    assert secret_file.is_file(), f"Missing secret file for {spec.profile_name}: {secret_file}"
    assert auth["plan_sha256"] == sha256_file(output_dir / "plan.json")
    acceptance = read_json(output_dir / "offline-acceptance.json")
    assert acceptance.get("status") == "PASS", "offline-acceptance.json must PASS before live runs"

    exec_root = output_dir / "execution-root"
    ep_name = "baseline-entrypoint.sh" if m_cfg["kind"] == "native" else "sdd-stage-entrypoint"
    db_path = output_dir / "ledger.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs (task_id TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
        completed: set[str] = set()
        t_dir_by_id = {t["task_id"]: Path(t["task_dir"]) for t in plan["targets"]}
        for tid, st, det_raw in db.execute("SELECT task_id, state, detail FROM runs"):
            if st == "DETECT_SEALED":
                completed.add(tid)
            elif st == "FAILED":
                # Keep genuine agent failures (e.g. rc=75 rollout fuse exhaustion), but allow retrying transient HTTP 429 victims
                aj = t_dir_by_id.get(tid, Path("/nonexistent")) / "output/agent.jsonl"
                err_txt = _extract_api_error_text(aj.read_text(encoding="utf-8", errors="replace"), "") if aj.is_file() else ""
                det_obj = json.loads(det_raw) if det_raw else {}
                is_transient_429 = (
                    det_obj.get("returncode") != 75
                    and ("429 Too Many Requests" in err_txt or "rate_limit_exceeded" in err_txt)
                )
                if not is_transient_429:
                    completed.add(tid)

    pending = [t for t in plan["targets"] if t["task_id"] not in completed]
    total_targets = len(plan["targets"])
    slots: queue.Queue[int] = queue.Queue()
    for s in range(1, max_parallel + 1):
        slots.put(slot_base + s)
    db_lock = threading.Lock()
    abort_event = threading.Event()

    write_json(output_dir / "execution-status.json", {
        "stage": "RUNNING",
        "baseline_method": baseline_method,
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
        proj = f"bl-{baseline_method[:8]}-{tid.replace('_', '-')[:32]}-s{slot}"
        cfile = t_dir / "compose.run.yaml"
        try:
            if abort_event.is_set():
                return tid, "ABORTED_API_REFUSAL"
            for stale_child in (t_dir / "planning-artifacts").iterdir():
                if stale_child.name == "archive":
                    continue
                if stale_child.is_dir():
                    shutil.rmtree(stale_child, ignore_errors=True)
                else:
                    stale_child.unlink(missing_ok=True)
            for stale_out in (t_dir / "output").iterdir():
                stale_out.unlink(missing_ok=True)
            if m_cfg["kind"] == "native" and (t_dir / "scratch").is_dir():
                for stale_sc in (t_dir / "scratch").iterdir():
                    if stale_sc.name in NATIVE_TECH_DIRS:
                        continue
                    if stale_sc.is_dir():
                        shutil.rmtree(stale_sc, ignore_errors=True)
                    else:
                        stale_sc.unlink(missing_ok=True)

            with db_lock, sqlite3.connect(db_path) as db:
                db.execute(
                    "INSERT OR REPLACE INTO runs VALUES (?, ?, ?)",
                    (tid, "RUNNING", json.dumps({"started_at": now_utc()})),
                )

            compose_doc = render_baseline_compose(
                baseline_method=baseline_method,
                project_name=proj,
                task_id=tid,
                workspace_dir=t_dir / "workspace",
                planning_dir=(t_dir / "planning-artifacts") if m_cfg["kind"] == "vanilla_sdd" else None,
                scratch_dir=(t_dir / "scratch") if m_cfg["kind"] == "native" else None,
                task_input_dir=t_dir / "experiment-inputs",
                output_dir=t_dir / "output",
                runtime_dir=exec_root / "runtime",
                public_detect_dir=(exec_root / "public_detect") if m_cfg["kind"] == "vanilla_sdd" else None,
                seccomp_path=exec_root / "security/seccomp.json",
                haproxy_cfg_path=exec_root / "security/haproxy.cfg",
                entrypoint_path=exec_root / "security" / ep_name,
                sitecustomize_path=exec_root / "security/sitecustomize.py",
                subnet_octet=slot,
                masked_site_packages=plan["masked_site_packages"],
                include_secret=True,
                model_profile=spec.profile_name,
                secret_file=secret_file,
            )
            cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
            env = dict(os.environ, SDD_DETECT_DEADLINE_EPOCH=str(int(time.time()) + TIMEOUT_SECONDS))
            base_cmd = ["docker", "compose", "-f", str(cfile), "--profile", "baseline-detect", "--project-name", proj]
            subprocess.run(
                base_cmd + ["up", "-d", "--wait", "--wait-timeout", "120", "baseline-detect-proxy"],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            )
            prompt_text = (t_dir / "prompt.txt").read_text(encoding="utf-8")
            res = None
            for attempt_429 in range(1, 4):
                if attempt_429 > 1:
                    for stale_child in (t_dir / "planning-artifacts").iterdir():
                        if stale_child.name == "archive":
                            continue
                        if stale_child.is_dir():
                            shutil.rmtree(stale_child, ignore_errors=True)
                        else:
                            stale_child.unlink(missing_ok=True)
                    for stale_out in (t_dir / "output").iterdir():
                        stale_out.unlink(missing_ok=True)
                res = subprocess.run(
                    base_cmd + [
                        "run", "--no-deps", "baseline-detect-agent",
                        "/bin/sh", "-c", _baseline_launch_cmd(baseline_method=baseline_method, model_profile=spec.profile_name),
                    ],
                    env=env,
                    input=prompt_text,
                    text=True,
                    capture_output=True,
                )
                api_err_chk = _extract_api_error_text(res.stdout, res.stderr)
                if res.returncode != 0 and res.returncode != 75 and ("429 Too Many Requests" in api_err_chk or "rate_limit_exceeded" in api_err_chk):
                    if attempt_429 < 3:
                        time.sleep(25 * attempt_429)
                        continue
                break
            assert res is not None
            out_dir = t_dir / "output"
            (out_dir / "agent.jsonl").write_text(res.stdout, encoding="utf-8")
            (out_dir / "agent.stderr.log").write_text(res.stderr, encoding="utf-8")
            record_usage(out_dir / "agent.jsonl", exit_code=res.returncode)

            draft_path = t_dir / "planning-artifacts/detection-draft.json"
            published_ok = False
            parse_error: str | None = None

            if m_cfg["kind"] == "native":
                final_txt_path = out_dir / "final-response.txt"
                final_txt = final_txt_path.read_text(encoding="utf-8") if final_txt_path.is_file() else ""
                if not final_txt.strip():
                    fallback_txt = extract_last_agent_message_from_jsonl(res.stdout)
                    if fallback_txt.strip():
                        final_txt = fallback_txt
                        final_txt_path.write_text(final_txt, encoding="utf-8")
                try:
                    predicted_ids = parse_native_final_response(final_txt)
                    draft_doc = testcases_to_detection_draft(predicted_ids, reason="native codex prediction")
                    write_json(draft_path, draft_doc)
                    write_json(
                        out_dir / "native-parsed.json",
                        {"testcases": predicted_ids, "count": len(predicted_ids)},
                    )
                    published_ok = True
                except ValueError as exc:
                    parse_error = str(exc)
            else:
                prog_path = t_dir / "planning-artifacts/.detect-progress/progress.json"
                if draft_path.is_file() and prog_path.is_file():
                    prog = read_json(prog_path)
                    if prog.get("phase") == "PUBLISHED":
                        draft_doc = read_json(draft_path)
                        v_chk = pub_contract.validate(draft_doc, t_dir / "workspace", "testcase-v1")
                        if v_chk["structure_valid"] and v_chk["identity_valid"]:
                            published_ok = True

            if _api_refusal(_extract_api_error_text(res.stdout, res.stderr), spec.profile_name):
                abort_event.set()
                state = "REFUSED_API_BALANCE_OR_KEY"
            else:
                state = "DETECT_SEALED" if published_ok else "FAILED"

            detail = {
                "finished_at": now_utc(),
                "baseline_method": baseline_method,
                "model_profile": spec.profile_name,
                "model_slug": spec.model_slug,
                "returncode": res.returncode,
                "published_ok": published_ok,
                "parse_error": parse_error,
                "draft_sha256": sha256_file(draft_path) if draft_path.is_file() else None,
            }
            write_json(t_dir / "seal.json", {"state": state, "task_id": tid, **detail})
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO runs VALUES (?, ?, ?)", (tid, state, json.dumps(detail)))
                live_counts = Counter(st for (_, st) in db.execute("SELECT task_id, state FROM runs") if st != "RUNNING")
                write_json(output_dir / "execution-status.json", {
                    "stage": "ABORTED_API_REFUSAL" if abort_event.is_set() else "RUNNING",
                    "baseline_method": baseline_method,
                    "model_profile": spec.profile_name,
                    "model_slug": spec.model_slug,
                    "updated_at": now_utc(),
                    "completed": sum(live_counts.values()),
                    "total_targets": total_targets,
                    "counts": dict(live_counts),
                    "last_finished_task": tid,
                    "last_state": state,
                })
            print(f"[{state}] {baseline_method} | {tid} (rc={res.returncode})", flush=True)
            return tid, state
        finally:
            if cfile.is_file():
                try:
                    subprocess.run(
                        ["docker", "compose", "-f", str(cfile), "--profile", "baseline-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                        capture_output=True,
                        check=False,
                        timeout=60,
                    )
                except subprocess.TimeoutExpired:
                    subprocess.Popen(
                        ["docker", "compose", "-f", str(cfile), "--profile", "baseline-detect", "--project-name", proj, "down", "-v", "--remove-orphans"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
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
        "baseline_method": baseline_method,
        "model_profile": spec.profile_name,
        "model_slug": spec.model_slug,
        "counts": dict(counts),
    }
    write_json(output_dir / "completion.json", summary)
    return summary


def evaluate_blind93_pair(
    *,
    data_root: Path,
    id_output_dir: Path,
    ood_output_dir: Path,
    report_out: Path,
    v42_blind_root: Path | None = None,
) -> dict[str, Any]:
    """Evaluate `ID-Test (48) + OOD-Test (45) = Combined-93` and run paired permutation tests vs `v4.2`."""
    from .v41_detect_suite import _f2, _load_per_task_rows_f1_f2

    def _summarize_f1_f2(rows: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(rows)
        if n == 0:
            return {"total_tasks": 0}
        tp = sum(r["tp"] for r in rows)
        fp = sum(r["fp"] for r in rows)
        fn = sum(r["fn"] for r in rows)
        mp = tp / (tp + fp) if (tp + fp) else 0.0
        mr = tp / (tp + fn) if (tp + fn) else 0.0
        mf1 = (2 * mp * mr / (mp + mr)) if (mp + mr) else 0.0
        mf2 = _f2(mp, mr)
        emp = sum(1 for r in rows if r["empty_prediction"])
        perf = sum(1 for r in rows if abs(r["f1"] - 1.0) < 1e-9)
        return {
            "total_tasks": n,
            "macro_precision": round(sum(r["precision"] for r in rows) / n, 4),
            "macro_recall": round(sum(r["recall"] for r in rows) / n, 4),
            "macro_f1": round(sum(r["f1"] for r in rows) / n, 4),
            "macro_f2": round(sum(r["f2"] for r in rows) / n, 4),
            "micro_precision": round(mp, 4),
            "micro_recall": round(mr, 4),
            "micro_f1": round(mf1, 4),
            "micro_f2": round(mf2, 4),
            "empty_prediction_count": emp,
            "empty_prediction_rate": round(emp / n, 4),
            "perfect_f1_count": perf,
            "tp": tp,
            "fp": fp,
            "fn": fn,
        }

    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    id_agg = evaluate_aggregate(data_root=data_root, output_dir=id_output_dir)
    ood_agg = evaluate_aggregate(data_root=data_root, output_dir=ood_output_dir)
    id_rows = _load_per_task_rows_f1_f2(id_output_dir, host_labels)
    ood_rows = _load_per_task_rows_f1_f2(ood_output_dir, host_labels)
    comb_rows = id_rows + ood_rows

    id_plan = read_json(id_output_dir / "plan.json")
    model_profile = id_plan.get("model_profile", DEFAULT_MODEL_PROFILE)
    baseline_method = id_plan.get("baseline_method", id_plan.get("spec_version", "unknown"))

    eff_v42_root = v42_blind_root
    if eff_v42_root is None:
        cand = DEFAULT_V42_BLIND_GLM if model_profile == "glm-5-3-flash" else DEFAULT_V42_BLIND_DS
        if cand.is_dir():
            eff_v42_root = cand

    vs_v42: dict[str, Any] | None = None
    if eff_v42_root is not None and eff_v42_root.is_dir():
        v42_id_dir = eff_v42_root / "id_test__v42_detect"
        if not v42_id_dir.is_dir():
            v42_id_dir = eff_v42_root / "subruns/id_test__v42_detect"
        v42_ood_dir = eff_v42_root / "ood_test__v42_detect"
        if not v42_ood_dir.is_dir():
            v42_ood_dir = eff_v42_root / "subruns/ood_test__v42_detect"
        if v42_id_dir.is_dir() and v42_ood_dir.is_dir():
            v42_id_rows = _load_per_task_rows_f1_f2(v42_id_dir, host_labels)
            v42_ood_rows = _load_per_task_rows_f1_f2(v42_ood_dir, host_labels)
            v42_comb_rows = v42_id_rows + v42_ood_rows
            id_map = {r["task_id"]: r for r in id_rows}
            ood_map = {r["task_id"]: r for r in ood_rows}
            comb_map = {r["task_id"]: r for r in comb_rows}
            v42_id_map = {r["task_id"]: r for r in v42_id_rows}
            v42_ood_map = {r["task_id"]: r for r in v42_ood_rows}
            v42_comb_map = {r["task_id"]: r for r in v42_comb_rows}

            vs_v42 = {
                "v42_root": str(eff_v42_root),
                "v42_minus_baseline_combined_93_f1": paired_significance(
                    [v42_comb_map[k]["f1"] for k in sorted(comb_map)],
                    [comb_map[k]["f1"] for k in sorted(comb_map)],
                ),
                "v42_minus_baseline_combined_93_f2": paired_significance(
                    [v42_comb_map[k]["f2"] for k in sorted(comb_map)],
                    [comb_map[k]["f2"] for k in sorted(comb_map)],
                ),
                "v42_minus_baseline_id_test_48_f1": paired_significance(
                    [v42_id_map[k]["f1"] for k in sorted(id_map)],
                    [id_map[k]["f1"] for k in sorted(id_map)],
                ),
                "v42_minus_baseline_ood_test_45_f1": paired_significance(
                    [v42_ood_map[k]["f1"] for k in sorted(ood_map)],
                    [ood_map[k]["f1"] for k in sorted(ood_map)],
                ),
                "combined_93_f1_vs_v42": paired_significance(
                    [comb_map[k]["f1"] for k in sorted(comb_map)],
                    [v42_comb_map[k]["f1"] for k in sorted(comb_map)],
                ),
                "combined_93_f2_vs_v42": paired_significance(
                    [comb_map[k]["f2"] for k in sorted(comb_map)],
                    [v42_comb_map[k]["f2"] for k in sorted(comb_map)],
                ),
                "id_test_48_f1_vs_v42": paired_significance(
                    [id_map[k]["f1"] for k in sorted(id_map)],
                    [v42_id_map[k]["f1"] for k in sorted(id_map)],
                ),
                "ood_test_45_f1_vs_v42": paired_significance(
                    [ood_map[k]["f1"] for k in sorted(ood_map)],
                    [v42_ood_map[k]["f1"] for k in sorted(ood_map)],
                ),
            }

    report = {
        "schema": "external-baseline-blind93-report-v1",
        "evaluated_at": now_utc(),
        "baseline_method": baseline_method,
        "model_profile": model_profile,
        "model_slug": id_plan.get("model_slug"),
        "id_test_48": _summarize_f1_f2(id_rows),
        "ood_test_45": _summarize_f1_f2(ood_rows),
        "combined_93": _summarize_f1_f2(comb_rows),
        "id_aggregate_telemetry": id_agg.get("telemetry"),
        "ood_aggregate_telemetry": ood_agg.get("telemetry"),
        "paired_vs_v42": vs_v42,
    }
    write_json(report_out, report)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_prep.add_argument("--split", required=True, choices=("dev", "id_test", "ood_test", "test_all"))
    p_prep.add_argument("--method", required=True, choices=SUPPORTED_AGENT_BASELINES)
    p_prep.add_argument("--subset-mode", default="active", choices=("active", "negative", "full"))
    p_prep.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)
    p_prep.add_argument("--task-ids", default="", help="Optional comma-separated task_ids (e.g. for 1-task smoke)")
    p_prep.add_argument("--task-limit", type=int, default=None, help="Optional max tasks to prepare")
    p_prep.add_argument("--output", type=Path, required=True)

    p_probe = sub.add_parser("probe")
    p_probe.add_argument("--output", type=Path, required=True)

    p_auth = sub.add_parser("authorize")
    p_auth.add_argument("--output", type=Path, required=True)
    p_auth.add_argument("--note", default="Explicitly authorized by user")

    p_run = sub.add_parser("run")
    p_run.add_argument("--output", type=Path, required=True)
    p_run.add_argument("--authorize-live-models", action="store_true")
    p_run.add_argument("--max-parallel", type=int, default=5)
    p_run.add_argument("--slot-base", type=int, default=50)

    p_eval = sub.add_parser("evaluate-aggregate")
    p_eval.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_eval.add_argument("--output", type=Path, required=True)

    p_b93 = sub.add_parser("eval-blind93")
    p_b93.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_b93.add_argument("--id-output", type=Path, required=True)
    p_b93.add_argument("--ood-output", type=Path, required=True)
    p_b93.add_argument("--report-out", type=Path, required=True)
    p_b93.add_argument("--v42-blind-root", type=Path, default=None)

    args = parser.parse_args()
    if args.action == "prepare":
        t_ids = {x.strip() for x in args.task_ids.split(",") if x.strip()} if args.task_ids.strip() else None
        plan = prepare_baseline_split_run(
            data_root=args.data_root,
            split_name=args.split,
            baseline_method=args.method,
            output_dir=args.output,
            subset_mode=args.subset_mode,
            model_profile=args.model_profile,
            task_ids=t_ids,
            task_limit=args.task_limit,
        )
        print(json.dumps({
            "status": "PREPARED",
            "version": plan["version"],
            "baseline_method": plan["baseline_method"],
            "model_profile": plan["model_profile"],
            "pending_runs": plan["pending_run_count"],
        }))
        return 0
    if args.action == "probe":
        res = run_baseline_offline_probes(args.output)
        print(json.dumps({"status": res["status"], "probed_repositories": res["probed_repositories"]}))
        return 0
    if args.action == "authorize":
        res = authorize_baseline_output(args.output, note=args.note)
        print(json.dumps({"status": res["status"], "target_limit": res["target_limit"], "plan_sha256": res["plan_sha256"]}))
        return 0
    if args.action == "run":
        res = run_authorized_baseline_targets(
            args.output,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
        )
        print(json.dumps(res))
        return 0
    if args.action == "evaluate-aggregate":
        res = evaluate_aggregate(data_root=args.data_root, output_dir=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "eval-blind93":
        res = evaluate_blind93_pair(
            data_root=args.data_root,
            id_output_dir=args.id_output,
            ood_output_dir=args.ood_output,
            report_out=args.report_out,
            v42_blind_root=args.v42_blind_root,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
