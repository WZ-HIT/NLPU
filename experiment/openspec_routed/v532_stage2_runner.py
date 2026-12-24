"""v5.3.2 Phase 3.5: Isolated Stage-2 2x2 Factorial Runner (`{A, B, C, D}` + Optional `F1_plus_v21_ctrl`).

Guarantees:
1. Physical mount & parser-profile isolation (`PORTABLE_V532_ENTRYPOINT`):
   - `A` (`v2.1`, `spec_only`) & `C` (`v2.2`, `spec_only`): mount `/run/v53-spec:ro` (configured with
     generated `_profile_config.py`) + `/run/v53-spec-v21:ro` (frozen `public_v53`). Assert `! -e /run/v53-verify`,
     `! -e /run/v53-verify-v21`, `! -e /run/fv-runtime` (exit 68 on violation).
   - `B` (`v2.1`, `spec_and_verify`) & `D` (`v2.2`, `spec_and_verify`): additionally mount
     `/run/v53-verify:ro`, `/run/v53-verify-v21:ro`, and optional `/run/fv-runtime:ro` (Z3).
   - Optional `F1_plus_v21_ctrl`: mounts original frozen `public_v53` + `public_v53_verify` directly
     for contemporaneous comparison against `B` (`RQ4_rules`).
2. Strictly separated per-arm physical ledgers (`physical-ledger/arm_<X>/`):
   - Every ledger entry checks full provenance fingerprint (`code_commit`, `spec_engine_version`,
     `verify_engine_version`, `parser_profile`, `rules_version`, `prompt_sha256`, `task_id`, `base_sha`,
     `p0_sha256`, `model_profile`, `rollout_limit_tokens`, `timeout_seconds`), refusing cross-arm / cross-version reuse.
3. Fail-closed live-model gate: NEVER launches live model calls unless `--authorize-live-models` is explicitly passed.
4. Dry-run `preflight` reports exact new unique physical runs and `live_model_calls_made == 0`.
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
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any, Callable

from .external_baselines import (
    NATIVE_TECH_DIRS,
    PORTABLE_NATIVE_SHELL_ENV,
    _prepare_native_workspace,
    extract_last_agent_message_from_jsonl,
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
from .v53_factorial_runner import (
    _DOCKER_LIFECYCLE_LOCK,
    _hard_teardown_v53_compose_project,
    _reclaim_dead_v53_slot_resources,
    extract_v53_scratch_telemetry,
)
from .v532_selective_contract import (
    V532_ARM_SPECS,
    V532_OPTIONAL_CTRL_ARM,
    V532_RULES_VERSION,
    V532_STAGE2_ARMS,
    V532_STAGE2_PLAN_SCHEMA,
    audit_v532_prompt_symmetry,
    parse_and_apply_v532_structured_delta,
    render_v532_stage2_prompt,
)

BATCH_DIR = BENCH / "batch"
PUBLIC_V53_SPEC_SRC = BATCH_DIR / "public_v53"
PUBLIC_V53_VERIFY_SRC = BATCH_DIR / "public_v53_verify"
PUBLIC_V532_SPEC_SRC = BATCH_DIR / "public_v532"
PUBLIC_V532_VERIFY_SRC = BATCH_DIR / "public_v532_verify"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_v53.identity import resolve_test_identities  # type: ignore

ROLLOUT_LIMIT_TOKENS_S2_V532 = 120_000
REMINDER_TOKENS_S2_V532 = [20_000, 8_000]
TIMEOUT_SECONDS_S2_V532 = 900
V532_PRIVATE_SUBNET_OCTET = 246
V532_UPLINK_SUBNET_OCTET = 247
ALL_SUPPORTED_V532_ARMS: tuple[str, ...] = (*V532_STAGE2_ARMS, V532_OPTIONAL_CTRL_ARM)
PHASE37_THREE_ARMS: tuple[str, ...] = ("A", "B", V532_OPTIONAL_CTRL_ARM)
DEFAULT_HISTORICAL_F1_PLUS_MATERIALS = Path(
    "/data2/wangzuohit/NLPU-experiments/v53-phase3-train197-ds-370k-20261223-v1/materials/arm_F1_plus/tasks"
)


def _normalize_selected_arms(
    selected_arms: list[str] | tuple[str, ...] | None,
    include_v21_ctrl: bool,
) -> list[str]:
    if selected_arms is None:
        return list(V532_STAGE2_ARMS) + ([V532_OPTIONAL_CTRL_ARM] if include_v21_ctrl else [])
    cleaned = [str(a).strip() for a in selected_arms if str(a).strip()]
    if not cleaned:
        raise ValueError("selected_arms must not be empty")
    if len(cleaned) != len(set(cleaned)):
        raise ValueError(f"Duplicate arm names in selected_arms: {cleaned!r}")
    unknown = [a for a in cleaned if a not in ALL_SUPPORTED_V532_ARMS]
    if unknown:
        raise ValueError(f"Unsupported arm names {unknown!r}; expected subset of {ALL_SUPPORTED_V532_ARMS}")
    if include_v21_ctrl and V532_OPTIONAL_CTRL_ARM not in cleaned:
        cleaned.append(V532_OPTIONAL_CTRL_ARM)
    return cleaned

V532ExecutorFn = Callable[[dict[str, Any]], dict[str, Any]]

PORTABLE_V532_ENTRYPOINT = """#!/bin/sh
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
  echo "TI material must not be mounted in v5.3.2 arms" >&2
  exit 66
}
test ! -e /run/sdd-public || {
  echo "/run/sdd-public must not be mounted in v5.3.2 arms" >&2
  exit 66
}
test ! -e /run/fv-tools || {
  echo "Legacy /run/fv-tools must not be mounted in v5.3.2 arms" >&2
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

expect_mode="${V532_EXPECT_MODE:-unset}"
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
    test ! -e /run/v53-verify-v21 || {
      echo "CAPABILITY VIOLATION: /run/v53-verify-v21 mounted inside spec_only arm!" >&2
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
  *)
    echo "Unknown V532_EXPECT_MODE: $expect_mode" >&2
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
marker="$HOME/.v532-stage-started"
( set -C; printf '%s\\n' "v532:${expect_mode}" > "$marker" ) 2>/dev/null || {
  echo "HOME is not fresh; refusing session reuse" >&2
  exit 67
}

umask 077
exec "$@"
"""


def _git_head_sha() -> str:
    try:
        cp = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=False, timeout=5)
        if cp.returncode == 0 and cp.stdout.strip():
            return cp.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _spec_version_for_arm(arm: str) -> str:
    if arm == V532_OPTIONAL_CTRL_ARM:
        return "public-v53-spec-v2.1"
    return f"public-v532-spec-p_{V532_ARM_SPECS[arm]['parser_profile']}"


def _verify_version_for_arm(arm: str) -> str | None:
    if arm == V532_OPTIONAL_CTRL_ARM:
        return "public-v53-verify-v2.1"
    if V532_ARM_SPECS[arm]["mount_mode"] != "spec_and_verify":
        return None
    return f"public-v532-verify-p_{V532_ARM_SPECS[arm]['parser_profile']}"


def _resolve_stage1_task_dir(stage1_model_root: Path, tid: str) -> Path | None:
    for rel in (
        Path("tasks") / tid,
        Path("train157__A_stage1/tasks") / tid,
        Path("train_neg40__A_stage1/tasks") / tid,
    ):
        cand = stage1_model_root / rel
        if (cand / "workspace").is_dir() and (cand / "experiment-inputs/task.md").is_file():
            return cand
    return None


def _load_sealed_native_p0(stage1_model_root: Path, tid: str) -> tuple[bool, list[str], str]:
    """Load canonical sealed Native `P0` from Stage-1 root (read-only)."""
    tdir = _resolve_stage1_task_dir(stage1_model_root, tid)
    ws = (tdir / "workspace") if tdir is not None else None

    for jsonl_name in ("native-train-seals.jsonl", "native-runs.jsonl"):
        jsonl_p = stage1_model_root / jsonl_name
        if jsonl_p.is_file():
            for line in jsonl_p.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                obj = json.loads(line)
                if str(obj.get("task_id") or "") == tid:
                    if obj.get("sealed") is False or obj.get("has_failure"):
                        return False, [], "unsealed"
                    raw_p0 = list(obj.get("canonical_p0") or obj.get("final_pred") or obj.get("testcases") or [])
                    if ws is not None and ws.is_dir() and raw_p0:
                        canon = sorted(set(resolve_test_identities(ws, raw_p0)["canonical_ids"]))
                    else:
                        canon = sorted(set(str(x) for x in raw_p0))
                    return True, canon, ""

    rec_path = stage1_model_root / "sealed" / f"{tid}.json"
    if not rec_path.is_file():
        alt = stage1_model_root / "sealed-records" / f"{tid}.json"
        if alt.is_file():
            rec_path = alt
        else:
            return False, [], "missing_stage1_record"

    doc = read_json(rec_path)
    if doc.get("has_failure") or doc.get("sealed") is False:
        return False, [], "unsealed_stage1_failure"
    raw_p0 = list(doc.get("final_pred") or doc.get("canonical_p0") or doc.get("testcases") or [])
    if ws is not None and ws.is_dir() and raw_p0:
        canon = sorted(set(resolve_test_identities(ws, raw_p0)["canonical_ids"]))
    else:
        canon = sorted(set(str(x) for x in raw_p0))
    return True, canon, ""


def _read_task_base_sha(stage1_task_dir: Path) -> str:
    meta_f = stage1_task_dir / "experiment-inputs/task-meta.json"
    if meta_f.is_file():
        try:
            m = read_json(meta_f)
            if m.get("base_commit"):
                return str(m["base_commit"])
            if m.get("base_sha"):
                return str(m["base_sha"])
        except Exception:
            pass
    return "unknown"


def _compute_arm_fingerprint(
    *,
    code_commit: str,
    arm: str,
    parser_profile: str,
    rules_version: str,
    prompt_sha256: str,
    task_id: str,
    base_sha: str,
    p0_sha256: str,
    model_profile: str,
    rollout_limit_tokens: int,
    timeout_seconds: int,
) -> dict[str, Any]:
    return {
        "code_commit": code_commit,
        "arm": arm,
        "spec_engine_version": _spec_version_for_arm(arm),
        "verify_engine_version": _verify_version_for_arm(arm),
        "parser_profile": parser_profile,
        "rules_version": rules_version,
        "prompt_sha256": prompt_sha256,
        "task_id": task_id,
        "base_sha": base_sha,
        "p0_sha256": p0_sha256,
        "model_profile": model_profile,
        "rollout_limit_tokens": int(rollout_limit_tokens),
        "timeout_seconds": int(timeout_seconds),
    }


def _physical_key_from_fp(fp: dict[str, Any]) -> str:
    return "phys_" + _sha256_canonical(fp)[:24]


def _reclaim_dead_v532_slot_resources(slot: int) -> None:
    """Reclaim non-running `v532-*` / `v53-*` containers and orphaned networks for `slot`."""
    slot_tag = f"-s{slot}"
    try:
        ps_run = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if ps_run.returncode != 0:
            return
        if any(
            nm.strip().startswith(("v532-", "v53-")) and (f"{slot_tag}-" in nm or nm.strip().endswith(slot_tag))
            for nm in ps_run.stdout.splitlines()
        ):
            return
        ps_all = subprocess.run(
            ["docker", "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if ps_all.returncode == 0:
            dead = [
                nm.strip()
                for nm in ps_all.stdout.splitlines()
                if nm.strip().startswith(("v532-", "v53-")) and (f"{slot_tag}-" in nm or nm.strip().endswith(slot_tag))
            ]
            if dead:
                subprocess.run(["docker", "rm", "-f", *dead], capture_output=True, check=False, timeout=30)
        net_ls = subprocess.run(
            ["docker", "network", "ls", "--format", "{{.Name}}"],
            capture_output=True, text=True, check=False, timeout=15,
        )
        if net_ls.returncode == 0:
            orphans = [
                nm.strip()
                for nm in net_ls.stdout.splitlines()
                if nm.strip().startswith(("v532-", "v53-"))
                and (
                    nm.strip().endswith(f"{slot_tag}_baseline-detect-private")
                    or nm.strip().endswith(f"{slot_tag}_baseline-detect-uplink")
                )
            ]
            if orphans:
                subprocess.run(["docker", "network", "rm", *orphans], capture_output=True, check=False, timeout=30)
    except Exception:
        pass


@contextlib.contextmanager
def _acquire_v532_lock(output_dir: Path):
    output_dir.mkdir(parents=True, exist_ok=True)
    lock_path = output_dir / ".v532-stage2-runner.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another v532_stage2_runner instance holds lock {lock_path}") from exc
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps({"pid": os.getpid(), "locked_at": now_utc()}) + "\n")
        fh.flush()
        yield lock_path
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


def prepare_v532_stage2_materials(
    *,
    stage1_model_root: Path,
    output_dir: Path,
    task_ids: list[str],
    model_profile: str = "deepseek-flash",
    include_v21_ctrl: bool = False,
    selected_arms: list[str] | tuple[str, ...] | None = None,
    historical_f1_plus_materials_dir: Path | None = None,
    seed: str = "nlpu-v532-pilot32-order-20261223",
    code_commit: str | None = None,
) -> dict[str, Any]:
    """Build zero-label Stage-2 prompt packages & plan JSON verifying exact `A==C`, `B==D` byte symmetry."""
    if not task_ids or len(task_ids) != len(set(task_ids)):
        raise ValueError("task_ids must be a non-empty list of unique strings")
    spec = resolve_model_profile(model_profile)
    commit = code_commit or _git_head_sha()
    arms = _normalize_selected_arms(selected_arms, include_v21_ctrl)

    hist_ctrl_dir = historical_f1_plus_materials_dir
    if (V532_OPTIONAL_CTRL_ARM in arms) and hist_ctrl_dir is None and DEFAULT_HISTORICAL_F1_PLUS_MATERIALS.is_dir():
        hist_ctrl_dir = DEFAULT_HISTORICAL_F1_PLUS_MATERIALS

    arm_configs: dict[str, dict[str, Any]] = {}
    for a in arms:
        if a == V532_OPTIONAL_CTRL_ARM:
            arm_configs[a] = {
                "arm": a,
                "parser_profile": "v2.1_frozen",
                "mount_mode": "spec_and_verify",
                "rules_version": "v53-v2.1-ctrl",
                "spec_engine_version": "public-v53-spec-v2.1",
                "verify_engine_version": "public-v53-verify-v2.1",
                "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2_V532,
                "timeout_seconds": TIMEOUT_SECONDS_S2_V532,
            }
        else:
            sp = V532_ARM_SPECS[a]
            arm_configs[a] = {
                "arm": a,
                "parser_profile": sp["parser_profile"],
                "mount_mode": sp["mount_mode"],
                "rules_version": sp["rules_version"],
                "spec_engine_version": _spec_version_for_arm(a),
                "verify_engine_version": _verify_version_for_arm(a),
                "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2_V532,
                "timeout_seconds": TIMEOUT_SECONDS_S2_V532,
            }

    output_dir.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    rng = random.Random(seed)

    for tid in task_ids:
        tdir = _resolve_stage1_task_dir(stage1_model_root, tid)
        if tdir is None:
            raise FileNotFoundError(f"Missing Stage-1 workspace or task.md for {tid} under {stage1_model_root}")
        tmd_path = tdir / "experiment-inputs/task.md"
        ws_path = tdir / "workspace"
        task_md = tmd_path.read_text(encoding="utf-8")
        task_md_sha = sha256_file(tmd_path)
        base_sha = _read_task_base_sha(tdir)

        p0_ok, canon_p0, _ = _load_sealed_native_p0(stage1_model_root, tid)
        p0_sha = _sha256_canonical(canon_p0)

        sym = audit_v532_prompt_symmetry(task_markdown=task_md, canonical_p0=canon_p0)
        if not sym["ok"]:
            raise RuntimeError(f"v5.3.2 prompt symmetry/leakage check failed for {tid}: {sym}")

        prompt_sha_by_arm: dict[str, str] = {}
        fp_by_arm: dict[str, dict[str, Any]] = {}
        pkey_by_arm: dict[str, str | None] = {}
        ctrl_matches_hist: bool | None = None

        for a in arms:
            if a == V532_OPTIONAL_CTRL_ARM:
                from .v53_factorial_prompts import render_v53_arm_prompt

                p_txt = render_v53_arm_prompt(
                    arm="F1_plus",
                    task_markdown=task_md,
                    canonical_p0=canon_p0,
                )
                if hist_ctrl_dir is not None:
                    hist_p = hist_ctrl_dir / tid / "prompt.txt"
                    if hist_p.is_file():
                        hist_txt = hist_p.read_text(encoding="utf-8")
                        if p_txt != hist_txt:
                            raise RuntimeError(
                                f"CTRL prompt byte-identity mismatch vs historical F1_plus on {tid}: "
                                f"rendered={len(p_txt)}B != historical={len(hist_txt)}B ({hist_p})"
                            )
                        ctrl_matches_hist = True
            else:
                p_txt = render_v532_stage2_prompt(arm=a, task_markdown=task_md, canonical_p0=canon_p0)
            p_file = output_dir / f"arm_{a}" / "tasks" / tid / "prompt.txt"
            p_file.parent.mkdir(parents=True, exist_ok=True)
            p_file.write_text(p_txt, encoding="utf-8")
            p_sha = sha256_file(p_file)
            prompt_sha_by_arm[a] = p_sha

            cfg = arm_configs[a]
            fp = _compute_arm_fingerprint(
                code_commit=commit,
                arm=a,
                parser_profile=cfg["parser_profile"],
                rules_version=cfg["rules_version"],
                prompt_sha256=p_sha,
                task_id=tid,
                base_sha=base_sha,
                p0_sha256=p0_sha,
                model_profile=spec.profile_name,
                rollout_limit_tokens=cfg["rollout_limit_tokens"],
                timeout_seconds=cfg["timeout_seconds"],
            )
            fp_by_arm[a] = fp
            pkey_by_arm[a] = _physical_key_from_fp(fp) if p0_ok else None

        order = list(arms)
        rng.shuffle(order)
        items.append({
            "task_id": tid,
            "stage1_task_dir": str(tdir),
            "task_md_sha256": task_md_sha,
            "base_sha": base_sha,
            "prerequisite_p0_sealed": p0_ok,
            "canonical_p0": canon_p0,
            "p0_sha256": p0_sha,
            "p0_cardinality": len(canon_p0),
            "prompt_sha256_by_arm": prompt_sha_by_arm,
            "fingerprint_by_arm": fp_by_arm,
            "physical_key_by_arm": pkey_by_arm,
            "arm_execution_order": order,
            "symmetry_audit": {
                "a_eq_c": sym["a_eq_c"],
                "b_eq_d": sym["b_eq_d"],
                "missing_edit_locations": sym.get("missing_edit_locations", []),
                **(
                    {"ctrl_matches_historical_f1_plus": ctrl_matches_hist}
                    if ctrl_matches_hist is not None
                    else {}
                ),
            },
        })

    plan_doc = {
        "schema": V532_STAGE2_PLAN_SCHEMA,
        "created_at": now_utc(),
        "code_commit": commit,
        "model_profile": spec.profile_name,
        "rules_version": V532_RULES_VERSION,
        "arms": arms,
        "arm_configs": arm_configs,
        "task_count": len(items),
        "items": items,
    }
    plan_path = output_dir / "stage2-plan.json"
    write_json(plan_path, plan_doc)
    return plan_doc


def _validate_v532_reusable_record(
    doc: dict[str, Any],
    *,
    source_path: Path,
    expected_fp: dict[str, Any],
) -> None:
    if doc.get("state") != "COMPLETED":
        raise RuntimeError(f"Physical ledger record {source_path} not COMPLETED (state={doc.get('state')!r})")
    actual_fp = doc.get("fingerprint")
    if actual_fp != expected_fp:
        raise RuntimeError(
            f"Refusing cross-version/cross-arm reuse in {source_path}: fingerprint mismatch\n"
            f"  expected={expected_fp}\n"
            f"  actual  ={actual_fp}"
        )


def preflight_v532_stage2(
    *,
    plan_path: Path,
    task_ids_path: Path,
    model_profile: str,
    max_runs: int,
    max_parallel: int = 1,
    slot_base: int = 30,
    output_dir: Path | None = None,
    require_credentials: bool = False,
) -> dict[str, Any]:
    """Fail-closed dry-run preflight (0 live model calls)."""
    if not _is_strict_int(max_runs) or max_runs < 0:
        raise ValueError(f"max_runs must be non-negative int, got {max_runs!r}")
    _validate_slot_range(slot_base, max_parallel)

    plan = read_json(plan_path)
    if plan.get("schema") != V532_STAGE2_PLAN_SCHEMA:
        raise RuntimeError(f"Unsupported plan schema: {plan.get('schema')!r}")
    spec = resolve_model_profile(model_profile)
    if plan.get("model_profile") != spec.profile_name:
        raise RuntimeError(f"Model profile mismatch: {plan.get('model_profile')!r} != {spec.profile_name!r}")

    selected_ids = read_json(task_ids_path)
    if not isinstance(selected_ids, list) or not selected_ids or len(selected_ids) != len(set(selected_ids)):
        raise ValueError("task_ids JSON must be a non-empty list of unique IDs")

    if require_credentials:
        sec = resolve_secret_file(spec)
        if not sec.is_file() or sec.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file: {sec}")

    arms = list(plan["arms"])
    items_by_tid = {str(it["task_id"]): it for it in plan["items"]}
    mat_dir = plan_path.parent

    reused_count = 0
    skipped_missing_p0 = 0
    new_keys: set[str] = set()
    validated_items: list[dict[str, Any]] = []

    for tid in selected_ids:
        if tid not in items_by_tid:
            raise KeyError(f"Task {tid!r} missing from plan {plan_path}")
        it = items_by_tid[tid]
        ws = Path(it["stage1_task_dir"]) / "workspace"
        tmd = Path(it["stage1_task_dir"]) / "experiment-inputs/task.md"
        if not ws.is_dir() or not tmd.is_file() or sha256_file(tmd) != it["task_md_sha256"]:
            raise RuntimeError(f"Workspace/task.md verification failed for {tid}")

        prompt_paths: dict[str, Path] = {}
        for a in arms:
            pf = mat_dir / f"arm_{a}" / "tasks" / tid / "prompt.txt"
            if not pf.is_file() or sha256_file(pf) != it["prompt_sha256_by_arm"][a]:
                raise RuntimeError(f"Prompt missing/tampered for ({tid}, {a})")
            prompt_paths[a] = pf

            pkey = it["physical_key_by_arm"].get(a)
            if not it.get("prerequisite_p0_sealed") or pkey is None:
                skipped_missing_p0 += 1
                continue

            if output_dir is not None:
                arm_lp = output_dir / "physical-ledger" / f"arm_{a}" / f"{pkey}.json"
                if arm_lp.is_file():
                    pdoc = read_json(arm_lp)
                    if pdoc.get("state") == "DISPATCHED":
                        raise RuntimeError(f"PENDING_RECONCILIATION at {arm_lp}; refusing silent re-dispatch")
                    _validate_v532_reusable_record(pdoc, source_path=arm_lp, expected_fp=it["fingerprint_by_arm"][a])
                    reused_count += 1
                    continue
            new_keys.add(f"{a}:{pkey}")

        validated_items.append({**it, "_workspace": str(ws), "_prompt_paths": {k: str(v) for k, v in prompt_paths.items()}})

    if len(new_keys) > max_runs:
        raise RuntimeError(f"Budget cap exceeded: need {len(new_keys)} new physical runs > max_runs={max_runs}")

    return {
        "status": "PREFLIGHT_PASS",
        "live_model_calls_made": 0,
        "schema": V532_STAGE2_PLAN_SCHEMA,
        "code_commit": plan["code_commit"],
        "model_profile": spec.profile_name,
        "arms": arms,
        "arm_configs": plan["arm_configs"],
        "task_count": len(validated_items),
        "skipped_missing_p0": skipped_missing_p0,
        "reused_from_per_arm_ledger": reused_count,
        "new_unique_physical_runs": len(new_keys),
        "max_runs": max_runs,
        "items": validated_items,
    }


def prepare_v532_runtime_bundle(
    *,
    runtime_root: Path,
    model_profile: str,
    parser_profile: str,
    rollout_limit_tokens: int = ROLLOUT_LIMIT_TOKENS_S2_V532,
    reminder_tokens: list[int] | None = None,
) -> dict[str, Path]:
    """Prepare isolated read-only runtime + profile-pinned `public_v532` & `public_v532_verify` bundles."""
    if parser_profile not in {"v2.1", "v2.2", "v2.1_frozen"}:
        raise ValueError(f"Unsupported parser_profile: {parser_profile!r}")
    rems = reminder_tokens if reminder_tokens is not None else list(REMINDER_TOKENS_S2_V532)
    spec = resolve_model_profile(model_profile)

    rt_dst = runtime_root / f"runtime_{spec.profile_name}_{rollout_limit_tokens}"
    sec_dir = runtime_root / f"security_{spec.profile_name}"
    tools_root = runtime_root / f"tools_{parser_profile.replace('.', '_')}"
    v21_spec_dst = runtime_root / "tools_base_v21" / "v53_spec_v21"
    v21_verify_dst = runtime_root / "tools_base_v21" / "v53_verify_v21"

    if not rt_dst.exists():
        src_rt = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
        shutil.copytree(src_rt, rt_dst)
        cfg_toml = rt_dst / "config.toml"
        txt = cfg_toml.read_text(encoding="utf-8")
        assert "limit_tokens = 100000" in txt
        txt = txt.replace("limit_tokens = 100000", f"limit_tokens = {rollout_limit_tokens}")
        txt = txt.replace("[25000, 10000]", str(rems))
        cfg_toml.write_text(txt, encoding="utf-8")
        parsed = tomllib.loads(cfg_toml.read_text(encoding="utf-8"))
        assert parsed["features"]["rollout_budget"]["limit_tokens"] == rollout_limit_tokens
        verify_profile_bundle(spec, rt_dst, BENCH)
        _make_read_only_files(rt_dst)

    if not sec_dir.exists():
        sec_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
        shutil.copy2(BENCH / spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
        ep_f = sec_dir / "v532-entrypoint.sh"
        ep_f.write_text(PORTABLE_V532_ENTRYPOINT, encoding="utf-8")
        ep_f.chmod(0o555)
        nse_f = sec_dir / "native-shell-env.sh"
        nse_f.write_text(PORTABLE_NATIVE_SHELL_ENV, encoding="utf-8")
        nse_f.chmod(0o444)
        sc_f = sec_dir / "sitecustomize.py"
        sc_f.write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")
        sc_f.chmod(0o444)
        _make_read_only_files(sec_dir)

    if not v21_spec_dst.exists():
        shutil.copytree(PUBLIC_V53_SPEC_SRC, v21_spec_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(v21_spec_dst)
    if not v21_verify_dst.exists():
        shutil.copytree(PUBLIC_V53_VERIFY_SRC, v21_verify_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(v21_verify_dst)

    if parser_profile == "v2.1_frozen":
        return {
            "runtime_dir": rt_dst,
            "seccomp_path": sec_dir / "seccomp.json",
            "haproxy_cfg_path": sec_dir / "haproxy.cfg",
            "entrypoint_path": sec_dir / "v532-entrypoint.sh",
            "sitecustomize_path": sec_dir / "sitecustomize.py",
            "spec_dir": v21_spec_dst,
            "verify_dir": v21_verify_dst,
            "spec_v21_dir": v21_spec_dst,
            "verify_v21_dir": v21_verify_dst,
            "is_frozen_ctrl": Path("1"),
        }

    spec_dst = tools_root / "v532_spec"
    verify_dst = tools_root / "v532_verify"
    if not spec_dst.exists():
        shutil.copytree(PUBLIC_V532_SPEC_SRC, spec_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        (spec_dst / "_profile_config.py").write_text(f'PARSER_PROFILE = "{parser_profile}"\n', encoding="utf-8")
        _make_read_only_files(spec_dst)
    if not verify_dst.exists():
        shutil.copytree(PUBLIC_V532_VERIFY_SRC, verify_dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        _make_read_only_files(verify_dst)

    return {
        "runtime_dir": rt_dst,
        "seccomp_path": sec_dir / "seccomp.json",
        "haproxy_cfg_path": sec_dir / "haproxy.cfg",
        "entrypoint_path": sec_dir / "v532-entrypoint.sh",
        "sitecustomize_path": sec_dir / "sitecustomize.py",
        "spec_dir": spec_dst,
        "verify_dir": verify_dst,
        "spec_v21_dir": v21_spec_dst,
        "verify_v21_dir": v21_verify_dst,
    }


def _build_v532_compose_doc(
    *,
    project_name: str,
    task_id: str,
    model_profile: str,
    parser_profile: str,
    mount_mode: str,
    workspace_dir: Path,
    task_input_dir: Path,
    output_dir: Path,
    scratch_dir: Path,
    runtime_bundle: dict[str, Path],
    slot: int,
    include_secret: bool = True,
) -> dict[str, Any]:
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
    priv_prefix = f"10.{V532_PRIVATE_SUBNET_OCTET}.{slot}."
    doc["networks"]["baseline-detect-private"]["ipam"]["config"][0]["subnet"] = f"{priv_prefix}0/24"
    doc["networks"]["baseline-detect-uplink"]["ipam"] = {
        "config": [{"subnet": f"10.{V532_UPLINK_SUBNET_OCTET}.{slot}.0/24"}]
    }
    doc["services"]["baseline-detect-proxy"]["networks"]["baseline-detect-private"]["ipv4_address"] = f"{priv_prefix}2"
    agent_svc = doc["services"]["baseline-detect-agent"]
    agent_svc["networks"]["baseline-detect-private"]["ipv4_address"] = f"{priv_prefix}3"
    agent_svc["extra_hosts"] = [f"{spec.provider_host}={priv_prefix}2"]

    env = agent_svc.setdefault("environment", {})
    if isinstance(env, dict):
        env["V532_EXPECT_MODE"] = mount_mode
        if parser_profile != "v2.1_frozen":
            env["V532_PARSER_PROFILE"] = parser_profile
        if mount_mode == "spec_and_verify" and FV_RUNTIME_DIR.is_dir():
            env["FV_RUNTIME_DIR"] = "/run/fv-runtime"
    elif isinstance(env, list):
        env.append(f"V532_EXPECT_MODE={mount_mode}")
        if parser_profile != "v2.1_frozen":
            env.append(f"V532_PARSER_PROFILE={parser_profile}")
        if mount_mode == "spec_and_verify" and FV_RUNTIME_DIR.is_dir():
            env.append("FV_RUNTIME_DIR=/run/fv-runtime")
    vols: list[Any] = agent_svc.setdefault("volumes", [])
    vols.append({
        "type": "bind",
        "source": str(runtime_bundle["spec_dir"]),
        "target": "/run/v53-spec",
        "read_only": True,
        "bind": {"create_host_path": False},
    })
    if parser_profile != "v2.1_frozen":
        vols.append({
            "type": "bind",
            "source": str(runtime_bundle["spec_v21_dir"]),
            "target": "/run/v53-spec-v21",
            "read_only": True,
            "bind": {"create_host_path": False},
        })
    if mount_mode == "spec_and_verify":
        vols.append({
            "type": "bind",
            "source": str(runtime_bundle["verify_dir"]),
            "target": "/run/v53-verify",
            "read_only": True,
            "bind": {"create_host_path": False},
        })
        if parser_profile != "v2.1_frozen":
            vols.append({
                "type": "bind",
                "source": str(runtime_bundle["verify_v21_dir"]),
                "target": "/run/v53-verify-v21",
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


def run_v532_container_isolation_probe(
    *,
    sample_workspace: Path,
    model_profile: str = "deepseek-flash",
    selected_arms: list[str] | tuple[str, ...] | None = None,
) -> dict[str, Any]:
    """Boot real `--network none` Docker containers verifying selected arms (default all 5) + exit-68 fault guard."""
    probe_arms = _normalize_selected_arms(selected_arms, include_v21_ctrl=(selected_arms is None))
    spec = resolve_model_profile(model_profile)
    catalog_parent = str(Path(spec.catalog_relpath).parent)
    codex_probe_snippet = (
        "export CODEX_HOME=/run/sdd-home/.codex-run && "
        f"mkdir -p \"$CODEX_HOME/{catalog_parent}\" && "
        "cp /run/sdd-home/.codex/config.toml \"$CODEX_HOME/config.toml\" && "
        f"cp /run/sdd-home/.codex/{spec.config_filename} \"$CODEX_HOME/{spec.config_filename}\" && "
        f"cp /run/sdd-home/.codex/{spec.catalog_relpath} \"$CODEX_HOME/{spec.catalog_relpath}\" && "
        "codex --version"
    )
    masked = detect_masked_benchmark_paths()
    results: dict[str, Any] = {}

    needed_profiles: set[str] = {"v2.1"}  # needed for exit-68 fault-injection check
    for arm in probe_arms:
        if arm == V532_OPTIONAL_CTRL_ARM:
            needed_profiles.add("v2.1_frozen")
        else:
            needed_profiles.add(V532_ARM_SPECS[arm]["parser_profile"])

    with tempfile.TemporaryDirectory(prefix="v532-iso-probe-") as td:
        root = Path(td)
        bundles = {
            prof: prepare_v532_runtime_bundle(runtime_root=root / "rt", model_profile=model_profile, parser_profile=prof)
            for prof in sorted(needed_profiles)
        }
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

        for arm in [a for a in V532_STAGE2_ARMS if a in probe_arms]:
            sp = V532_ARM_SPECS[arm]
            prof = sp["parser_profile"]
            mode = sp["mount_mode"]
            rt = bundles[prof]
            inner = (
                f"{codex_probe_snippet} "
                f"&& test ! -e /run/v53-verify && test ! -e /run/v53-verify-v21 && test ! -e /run/fv-runtime "
                f"&& python3 /run/v53-spec/v53_tool.py selftest"
                if mode == "spec_only"
                else f"{codex_probe_snippet} && python3 /run/v53-spec/v53_tool.py selftest && python3 /run/v53-verify/v53_verify.py selftest"
            )
            rt_cfg_dir = rt["runtime_dir"]
            cmd: list[str] = [
                "docker", "run", "--rm", "--network", "none",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
                "--tmpfs", "/run/sdd-home:rw,noexec,nosuid,size=64m,mode=1777",
                "-e", "HOME=/run/sdd-home",
                "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
                "-e", "CODEX_HOME=/run/sdd-home/.codex",
                "-e", f"V532_EXPECT_MODE={mode}",
                "-e", "PYTHONPATH=/run/sitecustomize-dir",
                "-v", f"{rt_cfg_dir}/config.toml:/run/sdd-home/.codex/config.toml:ro",
                "-v", f"{rt_cfg_dir}/{spec.config_filename}:/run/sdd-home/.codex/{spec.config_filename}:ro",
                "-v", f"{rt_cfg_dir}/{spec.catalog_relpath}:/run/sdd-home/.codex/{spec.catalog_relpath}:ro",
                "-v", f"{ws}:/workspace:ro",
                "-v", f"{scratch}/.git:/workspace/.git:ro",
                "-v", f"{scratch}/.agents:/workspace/.agents:ro",
                "-v", f"{inp_d}:/task-input:ro",
                "-v", f"{scratch}:/scratch:rw",
                "-v", f"{out_d}:/output:rw",
                "-v", f"{rt['entrypoint_path']}:/run/v532-entrypoint.sh:ro",
                "-v", f"{rt['sitecustomize_path']}:/run/sitecustomize-dir/sitecustomize.py:ro",
                "-v", f"{rt['spec_dir']}:/run/v53-spec:ro",
                "-v", f"{rt['spec_v21_dir']}:/run/v53-spec-v21:ro",
                "--tmpfs", "/opt/sdd-tools:ro,size=1m",
            ]
            for mp in masked:
                cmd.extend(["--tmpfs", f"{mp}:ro,size=1m"])
            if mode == "spec_and_verify":
                cmd.extend([
                    "-v", f"{rt['verify_dir']}:/run/v53-verify:ro",
                    "-v", f"{rt['verify_v21_dir']}:/run/v53-verify-v21:ro",
                ])
                if FV_RUNTIME_DIR.is_dir():
                    cmd.extend(["-e", "FV_RUNTIME_DIR=/run/fv-runtime", "-v", f"{FV_RUNTIME_DIR}:/run/fv-runtime:ro"])
            cmd.extend(["--entrypoint", "/run/v532-entrypoint.sh", AGENT_IMAGE, "/bin/sh", "-c", inner])
            cp = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
            expected_tag = f"p_{prof}"
            ok = cp.returncode == 0 and expected_tag in cp.stdout
            results[f"arm_{arm}"] = {
                "ok": ok,
                "expected_profile_tag": expected_tag,
                "returncode": cp.returncode,
                "stdout": cp.stdout.strip(),
                "stderr": cp.stderr.strip(),
            }

        # 5th arm: contemporaneous frozen `F1_plus_v21_ctrl` (mounts frozen public_v53 + public_v53_verify ONLY)
        if V532_OPTIONAL_CTRL_ARM in probe_arms:
            rt_ctrl = bundles["v2.1_frozen"]
            ctrl_cfg_dir = rt_ctrl["runtime_dir"]
            ctrl_cmd: list[str] = [
                "docker", "run", "--rm", "--network", "none",
                "--read-only",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
                "--tmpfs", "/run/sdd-home:rw,noexec,nosuid,size=64m,mode=1777",
                "-e", "HOME=/run/sdd-home",
                "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
                "-e", "CODEX_HOME=/run/sdd-home/.codex",
                "-e", "V532_EXPECT_MODE=spec_and_verify",
                "-e", "PYTHONPATH=/run/sitecustomize-dir",
                "-v", f"{ctrl_cfg_dir}/config.toml:/run/sdd-home/.codex/config.toml:ro",
                "-v", f"{ctrl_cfg_dir}/{spec.config_filename}:/run/sdd-home/.codex/{spec.config_filename}:ro",
                "-v", f"{ctrl_cfg_dir}/{spec.catalog_relpath}:/run/sdd-home/.codex/{spec.catalog_relpath}:ro",
                "-v", f"{ws}:/workspace:ro",
                "-v", f"{scratch}/.git:/workspace/.git:ro",
                "-v", f"{scratch}/.agents:/workspace/.agents:ro",
                "-v", f"{inp_d}:/task-input:ro",
                "-v", f"{scratch}:/scratch:rw",
                "-v", f"{out_d}:/output:rw",
                "-v", f"{rt_ctrl['entrypoint_path']}:/run/v532-entrypoint.sh:ro",
                "-v", f"{rt_ctrl['sitecustomize_path']}:/run/sitecustomize-dir/sitecustomize.py:ro",
                "-v", f"{rt_ctrl['spec_dir']}:/run/v53-spec:ro",
                "-v", f"{rt_ctrl['verify_dir']}:/run/v53-verify:ro",
                "--tmpfs", "/opt/sdd-tools:ro,size=1m",
            ]
            for mp in masked:
                ctrl_cmd.extend(["--tmpfs", f"{mp}:ro,size=1m"])
            if FV_RUNTIME_DIR.is_dir():
                ctrl_cmd.extend(["-e", "FV_RUNTIME_DIR=/run/fv-runtime", "-v", f"{FV_RUNTIME_DIR}:/run/fv-runtime:ro"])
            ctrl_cmd.extend([
                "--entrypoint", "/run/v532-entrypoint.sh", AGENT_IMAGE, "/bin/sh", "-c",
                f"{codex_probe_snippet} "
                "&& test ! -e /run/v53-spec-v21 && test ! -e /run/v53-verify-v21 "
                "&& python3 /run/v53-spec/v53_tool.py selftest && python3 /run/v53-verify/v53_verify.py selftest",
            ])
            c_cp = subprocess.run(ctrl_cmd, capture_output=True, text=True, check=False, timeout=60)
            results[f"arm_{V532_OPTIONAL_CTRL_ARM}"] = {
                "ok": (
                    c_cp.returncode == 0
                    and "public-v53-spec-v2.1" in c_cp.stdout
                    and "public-v53-verify-v2.1" in c_cp.stdout
                ),
                "expected_profile_tag": "public-v53-spec-v2.1+public-v53-verify-v2.1",
                "returncode": c_cp.returncode,
                "stdout": c_cp.stdout.strip(),
                "stderr": c_cp.stderr.strip(),
            }

        # Fault-injection: mounting `/run/v53-verify` inside `spec_only` MUST exit 68
        rt_a = bundles["v2.1"]
        fault_cmd: list[str] = [
            "docker", "run", "--rm", "--network", "none",
            "--read-only",
            "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
            "--tmpfs", "/run/sdd-home:rw,noexec,nosuid,size=64m,mode=1777",
            "-e", "HOME=/run/sdd-home",
            "-e", "XDG_CACHE_HOME=/run/sdd-home/.cache",
            "-e", "CODEX_HOME=/run/sdd-home/.codex",
            "-e", "V532_EXPECT_MODE=spec_only",
            "-v", f"{ws}:/workspace:ro",
            "-v", f"{scratch}/.git:/workspace/.git:ro",
            "-v", f"{scratch}/.agents:/workspace/.agents:ro",
            "-v", f"{inp_d}:/task-input:ro",
            "-v", f"{scratch}:/scratch:rw",
            "-v", f"{out_d}:/output:rw",
            "-v", f"{rt_a['entrypoint_path']}:/run/v532-entrypoint.sh:ro",
            "-v", f"{rt_a['spec_dir']}:/run/v53-spec:ro",
            "-v", f"{rt_a['spec_v21_dir']}:/run/v53-spec-v21:ro",
            "-v", f"{rt_a['verify_dir']}:/run/v53-verify:ro",
            "-v", f"{rt_a['verify_v21_dir']}:/run/v53-verify-v21:ro",
            "--tmpfs", "/opt/sdd-tools:ro,size=1m",
            "--entrypoint", "/run/v532-entrypoint.sh", AGENT_IMAGE, "/bin/sh", "-c", "echo leaked",
        ]
        f_cp = subprocess.run(fault_cmd, capture_output=True, text=True, check=False, timeout=60)
        results["fault_injection_verify_in_spec_only_blocked"] = {
            "ok": f_cp.returncode == 68,
            "returncode": f_cp.returncode,
            "stderr": f_cp.stderr.strip(),
        }

    return {
        "schema": "v532-container-isolation-probe-v1",
        "probed_at": now_utc(),
        "live_model_calls_made": 0,
        "passed": all(v["ok"] for v in results.values()),
        "checks": results,
    }


def _default_v532_container_executor(job: dict[str, Any]) -> dict[str, Any]:
    """Run one isolated v5.3.2 Stage-2 container arm."""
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
    p0_f = inp_dir / "p0.json"
    if p0_f.exists():
        p0_f.unlink()
    p0_f.write_text(json.dumps(list(job["canonical_p0"]), indent=2) + "\n", encoding="utf-8")
    _make_read_only_files(inp_dir)

    slot = int(job["slot"])
    timeout_s = int(job["timeout_seconds"])
    proj = f"v532-{arm.lower().replace('_', '')}-{tid.replace('_', '-').lower()[:32]}-s{slot}"
    compose_doc = _build_v532_compose_doc(
        project_name=proj,
        task_id=tid,
        model_profile=spec.profile_name,
        parser_profile=job["parser_profile"],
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
            _reclaim_dead_v532_slot_resources(slot)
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

    import yaml

    compose_f = run_dir / "compose.v532.yaml"
    compose_f.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")

    # Copy read-only bind-mounted Codex configs into a bench-writable CODEX_HOME (mirrors v53_factorial_runner.py)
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

    started = now_utc()
    t0 = time.monotonic()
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
                        _reclaim_dead_v532_slot_resources(slot)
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
            _reclaim_dead_v532_slot_resources(slot)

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


def execute_v532_stage2(
    *,
    plan_path: Path,
    task_ids_path: Path,
    output_dir: Path,
    model_profile: str = "deepseek-flash",
    max_runs: int = 0,
    max_parallel: int = 1,
    slot_base: int = 30,
    authorize_live: bool = False,
    executor_fn: V532ExecutorFn | None = None,
) -> dict[str, Any]:
    """Run preflight, and ONLY if `authorize_live=True`, execute Stage-2 arms with per-arm physical ledgers."""
    output_dir.mkdir(parents=True, exist_ok=True)
    with _acquire_v532_lock(output_dir):
        return _execute_v532_stage2_locked(
            plan_path=plan_path,
            task_ids_path=task_ids_path,
            output_dir=output_dir,
            model_profile=model_profile,
            max_runs=max_runs,
            max_parallel=max_parallel,
            slot_base=slot_base,
            authorize_live=authorize_live,
            executor_fn=executor_fn,
        )


def _execute_v532_stage2_locked(
    *,
    plan_path: Path,
    task_ids_path: Path,
    output_dir: Path,
    model_profile: str,
    max_runs: int,
    max_parallel: int,
    slot_base: int,
    authorize_live: bool,
    executor_fn: V532ExecutorFn | None,
) -> dict[str, Any]:
    pre = preflight_v532_stage2(
        plan_path=plan_path,
        task_ids_path=task_ids_path,
        model_profile=model_profile,
        max_runs=max_runs,
        max_parallel=max_parallel,
        slot_base=slot_base,
        output_dir=output_dir,
        require_credentials=(authorize_live and executor_fn is None),
    )
    if not authorize_live:
        return pre

    if pre["new_unique_physical_runs"] > 0 and not authorize_live:
        raise RuntimeError("Live model calls require --authorize-live-models")

    bundles: dict[str, dict[str, Path]] = {}
    if executor_fn is None:
        rt_root = output_dir / "runtime"
        for a in pre["arms"]:
            prof = pre["arm_configs"][a]["parser_profile"]
            if prof not in bundles:
                bundles[prof] = prepare_v532_runtime_bundle(
                    runtime_root=rt_root,
                    model_profile=pre["model_profile"],
                    parser_profile=prof,
                )

    phys_lock = threading.Lock()
    abort_event = threading.Event()
    consecutive_zero_token_startup_failures = 0
    cb_threshold = max(4, max_parallel)
    dispatched = 0
    done = 0
    total_jobs = sum(len(it["arm_execution_order"]) for it in pre["items"])
    logical_dir = output_dir / "logical-ledger"
    logical_dir.mkdir(parents=True, exist_ok=True)
    slot_q: queue.Queue[int] = queue.Queue()
    for s in range(slot_base, slot_base + max_parallel):
        slot_q.put(s)

    def _run_one(it: dict[str, Any], arm: str) -> tuple[str, str, dict[str, Any]]:
        nonlocal dispatched, done, consecutive_zero_token_startup_failures
        if abort_event.is_set():
            raise RuntimeError("Systemic zero-token container startup fault detected; aborting batch")
        tid = str(it["task_id"])
        cfg = pre["arm_configs"][arm]
        fp = it["fingerprint_by_arm"][arm]
        pkey = it["physical_key_by_arm"].get(arm)
        arm_phys_dir = output_dir / "physical-ledger" / f"arm_{arm}"
        arm_phys_dir.mkdir(parents=True, exist_ok=True)
        log_file = logical_dir / f"{tid}__{arm}.json"

        if not it.get("prerequisite_p0_sealed") or pkey is None:
            rec = {
                "arm": arm,
                "status": "MISSING_PREREQUISITE_P0",
                "sealed": False,
                "has_failure": True,
                "final_pred": [],
                "p1_unfiltered_ids": [],
                "valid_add": [],
                "valid_remove": [],
                "usage": None,
                "fingerprint": fp,
            }
            _atomic_write_json(log_file, rec)
            with phys_lock:
                done += 1
            return tid, arm, rec

        phys_file = arm_phys_dir / f"{pkey}.json"
        with phys_lock:
            if phys_file.is_file():
                pdoc = read_json(phys_file)
                _validate_v532_reusable_record(pdoc, source_path=phys_file, expected_fp=fp)
                rec = {**pdoc["result"], "reused_from_physical_key": pkey}
                _atomic_write_json(log_file, rec)
                done += 1
                return tid, arm, rec
            if dispatched >= max_runs:
                raise RuntimeError(f"max_runs={max_runs} reached before dispatching ({tid}, {arm})")
            dispatched += 1
            _atomic_write_json(
                phys_file,
                {"state": "DISPATCHED", "physical_key": pkey, "fingerprint": fp, "dispatched_at": now_utc()},
            )

        slot = slot_q.get()
        try:
            run_dir = output_dir / "runs" / tid / arm
            scratch_dir = run_dir / "scratch"
            scratch_dir.mkdir(parents=True, exist_ok=True)
            job = {
                "task_id": tid,
                "arm": arm,
                "parser_profile": cfg["parser_profile"],
                "mount_mode": cfg["mount_mode"],
                "timeout_seconds": cfg["timeout_seconds"],
                "model_profile": pre["model_profile"],
                "base_workspace": it["_workspace"],
                "stage1_task_dir": it["stage1_task_dir"],
                "prompt_path": it["_prompt_paths"][arm],
                "canonical_p0": list(it["canonical_p0"]),
                "arm_run_dir": run_dir,
                "scratch_dir": scratch_dir,
                "runtime_bundle": bundles.get(cfg["parser_profile"]),
                "slot": slot,
            }
            exec_fn = executor_fn or _default_v532_container_executor
            raw_exec = exec_fn(job)
        finally:
            slot_q.put(slot)

        if raw_exec.get("pre_dispatch_error") and not raw_exec.get("agent_dispatched", True):
            with phys_lock:
                dispatched = max(0, dispatched - 1)
                with contextlib.suppress(OSError):
                    phys_file.unlink()
            raise RuntimeError(f"Pre-dispatch fault on ({tid}, {arm}): {raw_exec.get('failure_reason')}")

        raw_txt = str(raw_exec.get("raw_response") or "")
        if arm == V532_OPTIONAL_CTRL_ARM:
            from .v53_factorial_runner import parse_and_canonicalize_v53_output

            p_out = parse_and_canonicalize_v53_output(
                stage="stage2",
                repo_root=Path(it["_workspace"]),
                raw_text=raw_txt,
                canonical_p0=list(it["canonical_p0"]),
                container_error=raw_exec.get("failure_reason"),
            )
            delta_res = {
                "ok": not p_out["has_failure"],
                "parse_error": p_out["failure_reason"],
                "p1": p_out["final_pred"],
                "p1_unfiltered_ids": p_out["final_pred"],
                "valid_add": p_out["valid_add"],
                "valid_remove": p_out["valid_remove"],
                "valid_add_records": [],
                "valid_remove_records": [],
                "quarantined_add": [],
                "quarantined_remove": [],
            }
        else:
            delta_res = parse_and_apply_v532_structured_delta(
                repo_root=Path(it["_workspace"]),
                canonical_p0=list(it["canonical_p0"]),
                raw_text=raw_txt,
                gate_policy="G1",
            )

        execution_failed = bool(raw_exec.get("failure_reason"))
        parse_failed = not bool(delta_res["ok"])
        has_fail = execution_failed or parse_failed

        parsed_output_before_fallback = {
            "parse_ok": bool(delta_res["ok"]),
            "parse_error": delta_res.get("parse_error"),
            "parsed_p1": list(delta_res["p1"]),
            "parsed_p1_unfiltered_ids": list(delta_res["p1_unfiltered_ids"]),
            "parsed_valid_add": list(delta_res["valid_add"]),
            "parsed_valid_remove": list(delta_res["valid_remove"]),
        }

        if has_fail:
            p0_clean = sorted(set(str(x) for x in it["canonical_p0"]))
            effective_p1 = list(p0_clean)
            effective_unfiltered = list(p0_clean)
            effective_add: list[str] = []
            effective_rem: list[str] = []
            effective_add_recs: list[dict[str, Any]] = []
            effective_rem_recs: list[dict[str, Any]] = []
            fallback_to_p0 = True
        else:
            effective_p1 = list(delta_res["p1"])
            effective_unfiltered = list(delta_res["p1_unfiltered_ids"])
            effective_add = list(delta_res["valid_add"])
            effective_rem = list(delta_res["valid_remove"])
            effective_add_recs = list(delta_res["valid_add_records"])
            effective_rem_recs = list(delta_res["valid_remove_records"])
            fallback_to_p0 = False

        telemetry = extract_v53_scratch_telemetry(run_dir / "scratch", effective_p1)
        # Preserve missing usage as `None` (never synthesize 0)!
        raw_usage = raw_exec.get("usage")
        usage_val = _normalize_usage(raw_usage) if isinstance(raw_usage, dict) else None

        res_rec = {
            "arm": arm,
            "parser_profile": cfg["parser_profile"],
            "mount_mode": cfg["mount_mode"],
            "rules_version": cfg["rules_version"],
            "gate_policy": "v21_list" if arm == V532_OPTIONAL_CTRL_ARM else "G1",
            "status": "FAILED_FALLBACK" if has_fail else "OK",
            "sealed": True,
            "has_failure": has_fail,
            "execution_failed": execution_failed,
            "parse_failed": parse_failed,
            "failure_reason": raw_exec.get("failure_reason") or delta_res.get("parse_error"),
            "final_pred": effective_p1,
            "p1_unfiltered_ids": effective_unfiltered,
            "valid_add": effective_add,
            "valid_remove": effective_rem,
            "valid_add_records": effective_add_recs,
            "valid_remove_records": effective_rem_recs,
            "quarantined_add": delta_res["quarantined_add"],
            "quarantined_remove": delta_res["quarantined_remove"],
            "non_canonical_edit_locations": list(delta_res.get("non_canonical_edit_locations") or []),
            "fallback_to_p0": fallback_to_p0,
            "parsed_output_before_fallback": parsed_output_before_fallback,
            "physical_key": pkey,
            "reused_from_physical_key": None,
            "fingerprint": fp,
            "elapsed_seconds": raw_exec.get("elapsed_seconds"),
            "usage": usage_val,
            "telemetry": telemetry,
        }
        _atomic_write_json(
            phys_file,
            {"state": "COMPLETED", "physical_key": pkey, "fingerprint": fp, "completed_at": now_utc(), "result": res_rec},
        )
        _atomic_write_json(log_file, res_rec)
        with phys_lock:
            done += 1
            cur = done
            no_tokens = (usage_val is None or usage_val.get("input_tokens") is None)
            if has_fail and no_tokens and parsed_output_before_fallback["parse_error"] == "empty_response":
                consecutive_zero_token_startup_failures += 1
                if consecutive_zero_token_startup_failures >= cb_threshold:
                    abort_event.set()
            elif not no_tokens or raw_txt.strip():
                consecutive_zero_token_startup_failures = 0
        print(
            f"[v5.3.2] ({cur}/{total_jobs}) {tid} {arm} status={res_rec['status']} "
            f"+{len(res_rec['valid_add'])}/-{len(res_rec['valid_remove'])}",
            flush=True,
        )
        return tid, arm, res_rec

    jobs: list[tuple[dict[str, Any], str]] = []
    max_a = max((len(it["arm_execution_order"]) for it in pre["items"]), default=0)
    for idx in range(max_a):
        for it in pre["items"]:
            if idx < len(it["arm_execution_order"]):
                jobs.append((it, it["arm_execution_order"][idx]))

    arms_by_tid: dict[str, dict[str, Any]] = {it["task_id"]: {} for it in pre["items"]}
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = [pool.submit(_run_one, it, arm) for it, arm in jobs]
        for fut in as_completed(futs):
            t_r, a_r, r_rec = fut.result()
            arms_by_tid[t_r][a_r] = r_rec
    if abort_event.is_set():
        raise RuntimeError("Systemic zero-token container startup fault detected; aborting batch")

    runs_jsonl = output_dir / "stage2-runs.jsonl"
    with runs_jsonl.open("w", encoding="utf-8") as fh:
        for it in pre["items"]:
            tid = it["task_id"]
            row = {
                "task_id": tid,
                "canonical_p0": it["canonical_p0"],
                "p0_cardinality": it["p0_cardinality"],
                "arms": {a: arms_by_tid[tid][a] for a in pre["arms"]},
            }
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    return {
        "schema": "v532-stage2-run-completion-v1",
        "completed_at": now_utc(),
        "code_commit": pre["code_commit"],
        "model_profile": pre["model_profile"],
        "arms": pre["arms"],
        "task_count": len(pre["items"]),
        "dispatched_physical_runs": dispatched,
        "runs_jsonl": str(runs_jsonl),
        "runs_jsonl_sha256": sha256_file(runs_jsonl),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_prep = sub.add_parser("prepare")
    p_prep.add_argument("--stage1-model-root", type=Path, required=True)
    p_prep.add_argument("--task-ids", type=Path, required=True)
    p_prep.add_argument("--output-dir", type=Path, required=True)
    p_prep.add_argument("--model-profile", default="deepseek-flash")
    p_prep.add_argument("--include-v21-ctrl", action="store_true")
    p_prep.add_argument("--arms", type=str, default=None, help="Comma-separated arms, e.g. A,B,F1_plus_v21_ctrl")
    p_prep.add_argument("--historical-f1-plus-materials", type=Path, default=None)

    p_pre = sub.add_parser("preflight")
    p_pre.add_argument("--plan", type=Path, required=True)
    p_pre.add_argument("--task-ids", type=Path, required=True)
    p_pre.add_argument("--output-dir", type=Path, required=True)
    p_pre.add_argument("--model-profile", default="deepseek-flash")
    p_pre.add_argument("--max-runs", type=int, required=True)
    p_pre.add_argument("--max-parallel", type=int, default=8)
    p_pre.add_argument("--slot-base", type=int, default=30)

    p_run = sub.add_parser("run")
    p_run.add_argument("--plan", type=Path, required=True)
    p_run.add_argument("--task-ids", type=Path, required=True)
    p_run.add_argument("--output-dir", type=Path, required=True)
    p_run.add_argument("--model-profile", default="deepseek-flash")
    p_run.add_argument("--max-runs", type=int, required=True)
    p_run.add_argument("--max-parallel", type=int, default=8)
    p_run.add_argument("--slot-base", type=int, default=30)
    p_run.add_argument("--authorize-live-models", action="store_true")

    p_probe = sub.add_parser("probe-isolation")
    p_probe.add_argument("--sample-workspace", type=Path, required=True)
    p_probe.add_argument("--model-profile", default="deepseek-flash")
    p_probe.add_argument("--arms", type=str, default=None, help="Comma-separated arms, e.g. A,B,F1_plus_v21_ctrl")

    args = parser.parse_args()
    sel_arms = [x.strip() for x in args.arms.split(",") if x.strip()] if getattr(args, "arms", None) else None
    if args.command == "prepare":
        tids = read_json(args.task_ids)
        doc = prepare_v532_stage2_materials(
            stage1_model_root=args.stage1_model_root,
            output_dir=args.output_dir,
            task_ids=tids,
            model_profile=args.model_profile,
            include_v21_ctrl=args.include_v21_ctrl,
            selected_arms=sel_arms,
            historical_f1_plus_materials_dir=args.historical_f1_plus_materials,
        )
        print(json.dumps({
            "status": "PREPARED",
            "task_count": doc["task_count"],
            "arms": doc["arms"],
            "plan": str(args.output_dir / "stage2-plan.json"),
        }, indent=2))
        return 0
    if args.command == "probe-isolation":
        res = run_v532_container_isolation_probe(
            sample_workspace=args.sample_workspace,
            model_profile=args.model_profile,
            selected_arms=sel_arms,
        )
        print(json.dumps(res, indent=2))
        return 0 if res["passed"] else 1
    if args.command == "preflight":
        pre = preflight_v532_stage2(
            plan_path=args.plan,
            task_ids_path=args.task_ids,
            model_profile=args.model_profile,
            max_runs=args.max_runs,
            max_parallel=args.max_parallel,
            slot_base=args.slot_base,
            output_dir=args.output_dir,
            require_credentials=False,
        )
        # Emit concise summary without huge prompt paths
        summary = {k: v for k, v in pre.items() if k != "items"}
        print(json.dumps(summary, indent=2))
        return 0

    res = execute_v532_stage2(
        plan_path=args.plan,
        task_ids_path=args.task_ids,
        output_dir=args.output_dir,
        model_profile=args.model_profile,
        max_runs=args.max_runs,
        max_parallel=args.max_parallel,
        slot_base=args.slot_base,
        authorize_live=args.authorize_live_models,
    )
    print(json.dumps({k: v for k, v in res.items() if k != "items"}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
