"""Offline validation and explicitly authorized sequential three-model v5.1 Stage 1."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
from pathlib import Path
import subprocess
import sys

from .external_baselines import verify_lock
from .model_profiles import resolve_model_profile, resolve_secret_file
from .v51_static_evidence_pipeline import DEFAULT_STAGE1_SUITE_ROOT

PROFILES = ("deepseek-flash", "glm-5-3-flash", "glm-5-4")
SPLITS = {"train157__A_stage1": 157, "train_neg40__A_stage1": 40}


def check_suite(root: Path) -> dict:
    """Validate locked inputs, budgets, offline probes and credential file presence only."""
    reference = {}
    reports = []
    for profile in PROFILES:
        spec = resolve_model_profile(profile)
        secret = resolve_secret_file(spec)
        if not secret.is_file() or secret.stat().st_size == 0:
            raise RuntimeError(f"Missing or empty credential file for {profile}: {secret}")
        for split, count in SPLITS.items():
            directory = root / profile / split
            plan = verify_lock(directory)
            acceptance = json.loads((directory / "offline-acceptance.json").read_text())
            if (plan["model_profile"] != profile or acceptance.get("model_profile") != profile
                    or acceptance.get("status") != "PASS"):
                raise RuntimeError(f"Profile or offline acceptance mismatch: {directory}")
            targets = plan["targets"]
            if len(targets) != count or len({t["task_id"] for t in targets}) != count:
                raise RuntimeError(f"Unexpected target set: {directory}")
            budget = (plan["rollout_per_target"], plan["timeout_seconds"], plan["formal_attempts"])
            if budget != (250000, 2700, 1):
                raise RuntimeError(f"Unexpected budget: {directory}: {budget}")
            inputs = sorted((t["task_id"], t["base_sha"], t["task_md_sha256"],
                             t["prompt_sha256"]) for t in targets)
            signature = (budget, inputs, plan["split_manifest_sha256"], plan["masked_site_packages"])
            if split in reference and signature != reference[split]:
                raise RuntimeError(f"Cross-model input mismatch: {directory}")
            reference[split] = signature
            reports.append({"model": profile, "split": split, "tasks": count,
                            "offline_status": "PASS", "credential_file_present": True,
                            "input_signature": hashlib.sha256(json.dumps(inputs).encode()).hexdigest()})
    return {"status": "PASS", "total_planned_runs": 591, "batches": reports}


def run_suite(root: Path, *, authorize_live: bool = False, max_parallel: int = 5) -> None:
    if not authorize_live:
        raise RuntimeError("Live execution requires --authorize-live-models")
    if not 1 <= max_parallel <= 5:
        raise ValueError("--max-parallel must be between 1 and 5")
    # Keep this lock for the entire suite. Separate models run sequentially.
    with (root / ".three-model-suite.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("A three-model suite is already running") from exc
        check_suite(root)  # Validate ALL models before any API call.
        for profile in PROFILES:
            log = root / profile / "stage1-launch.log"
            print(f"Starting {profile}: 197 tasks; log: {log}", flush=True)
            command = [sys.executable, "-u", "-m",
                       "experiment.openspec_routed.v51_static_evidence_pipeline",
                       "run-train-stage1", "--suite-root", str(root),
                       "--model-profile", profile, "--max-parallel", str(max_parallel),
                       "--slot-base", "20", "--authorize-live-models"]
            with log.open("a", encoding="utf-8") as output:
                result = subprocess.run(command, stdout=output, stderr=subprocess.STDOUT,
                                        cwd=Path(__file__).resolve().parents[2])
            if result.returncode:
                raise RuntimeError(f"{profile} stopped (exit {result.returncode}); inspect {log}")
            print(f"Finished {profile}; inspect stage1-completion.json for sealed counts", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("check", "run"))
    parser.add_argument("--suite-root", type=Path, default=DEFAULT_STAGE1_SUITE_ROOT)
    parser.add_argument("--authorize-live-models", action="store_true")
    parser.add_argument("--max-parallel", type=int, default=5)
    args = parser.parse_args()
    if args.command == "check":
        print(json.dumps(check_suite(args.suite_root), indent=2))
    else:
        run_suite(args.suite_root, authorize_live=args.authorize_live_models,
                  max_parallel=args.max_parallel)


if __name__ == "__main__":
    main()
