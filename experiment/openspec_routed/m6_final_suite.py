"""Turnkey M6 Final Blind Evaluation & 3-Group Ablation Suite Orchestrator.

Manages the single-shot blind test across:
  - Splits: `id_test` (48 PRs across 7 ID repos) + `ood_test` (45 PRs across 3 unseen OOD repos) = 93 blind PRs
  - Ablation Groups (93 x 3 = 279 runs):
      1. `v2_4`          : OpenSpec-Routed v2.4 baseline (`--spec-version v2.4`)
      2. `v3_norm_only`  : OpenSpec-Routed v3 Track-A SDD Norm only (`--spec-version v3 --no-implicit-probe`)
      3. `v3_full`       : OpenSpec-Routed v3_final Track-A + Track-B `repo-constraints` (`--spec-version v3 --implicit-probe`)

Strict Scientific & Governance Guarantees:
  - Cryptographically verifies SHA256 digests of frozen `v3_final` code before `prepare-all` and before `run`.
  - `prepare-all` performs zero model calls and NEVER reads `HOST-ten-repo-labels.json`.
  - Crash-safe & resumable: re-running `run` or `start_m6.sh` resumes from `ledger.sqlite3` without repeating sealed tasks.
  - `evaluate` runs single-shot paired bootstrap CIs and paired sign-flip permutation p-values across all 3 contrasts.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import random
import sqlite3
import stat
from typing import Any

from .model_profiles import CLI_MODEL_PROFILE_CHOICES, DEFAULT_MODEL_PROFILE, resolve_model_profile
from .multirepo_runner import (
    PROJECT,
    authorize_output,
    now_utc,
    prepare_split_run,
    read_json,
    run_authorized_targets,
    run_offline_probes,
    sha256_file,
    verify_lock,
    write_json,
)

DEFAULT_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_SUITE_ROOT = Path("/data2/wangzuohit/NLPU-experiments/m6-final-20261207-v1")

# Cryptographic freeze lock from Active Dev Round-2 freeze (`bb20e20ca398968f63fe40b55fe865892db4af38`)
PINNED_V3_FINAL_SHA256: dict[str, str] = {
    "experiment/openspec_routed/openspec_v3_overlay.py": "9edc4e4288d0ae3d404592db80612d7e46efddc4422c377415b7af03c77bace0",
    "sdd-bench/scrapy-sdd/batch/public_fv/fv.py": "20373eec2cb42a03f8ab4079e9fd3bf38f36edd9d7f812b64317b31a35264d2a",
    "experiment/openspec_routed/multirepo_runner.py": "2feac2c4c1966cbc1cf9596be9f096cd100294a91e213f2851527eb537b63594",
}

M6_SUBRUN_SPECS: list[dict[str, Any]] = [
    {
        "key": "id_test__v2_4",
        "split": "id_test",
        "group": "v2_4",
        "group_label": "OpenSpec-Routed v2.4 (Baseline)",
        "spec_version": "v2.4",
        "implicit_probe": False,
    },
    {
        "key": "id_test__v3_norm_only",
        "split": "id_test",
        "group": "v3_norm_only",
        "group_label": "OpenSpec-Routed v3-Norm-Only (Track A)",
        "spec_version": "v3",
        "implicit_probe": False,
    },
    {
        "key": "id_test__v3_full",
        "split": "id_test",
        "group": "v3_full",
        "group_label": "OpenSpec-Routed v3-Full (Track A + Track B)",
        "spec_version": "v3",
        "implicit_probe": True,
    },
    {
        "key": "ood_test__v2_4",
        "split": "ood_test",
        "group": "v2_4",
        "group_label": "OpenSpec-Routed v2.4 (Baseline)",
        "spec_version": "v2.4",
        "implicit_probe": False,
    },
    {
        "key": "ood_test__v3_norm_only",
        "split": "ood_test",
        "group": "v3_norm_only",
        "group_label": "OpenSpec-Routed v3-Norm-Only (Track A)",
        "spec_version": "v3",
        "implicit_probe": False,
    },
    {
        "key": "ood_test__v3_full",
        "split": "ood_test",
        "group": "v3_full",
        "group_label": "OpenSpec-Routed v3-Full (Track A + Track B)",
        "spec_version": "v3",
        "implicit_probe": True,
    },
]


def verify_frozen_v3_code(project_root: Path = PROJECT) -> dict[str, str]:
    verified: dict[str, str] = {}
    for rel, expected in PINNED_V3_FINAL_SHA256.items():
        fpath = project_root / rel
        if not fpath.is_file():
            raise RuntimeError(f"Missing frozen file: {fpath}")
        actual = sha256_file(fpath)
        if actual != expected:
            raise RuntimeError(
                f"Frozen v3_final code drift detected on {rel}: expected {expected}, got {actual}"
            )
        verified[rel] = actual
    return verified


def _write_turnkey_scripts(suite_root: Path, data_root: Path) -> dict[str, str]:
    start_sh = suite_root / "start_m6.sh"
    status_sh = suite_root / "status_m6.sh"

    start_content = f"""#!/usr/bin/env bash
set -euo pipefail

SUITE_ROOT="{suite_root}"
DATA_ROOT="{data_root}"
WORKTREE="{PROJECT}"
MAX_PARALLEL="${{MAX_PARALLEL:-6}}"
MODE="bg"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --fg|--foreground)
      MODE="fg"
      shift
      ;;
    --bg|--background)
      MODE="bg"
      shift
      ;;
    --max-parallel)
      MAX_PARALLEL="$2"
      shift 2
      ;;
    *)
      echo "Unknown argument: $1 (supported: --bg | --fg | --max-parallel N)" >&2
      exit 2
      ;;
  esac
done

PID_FILE="$SUITE_ROOT/m6-runner.pid"
LOG_FILE="$SUITE_ROOT/m6-runner.log"

if [[ -f "$PID_FILE" ]]; then
  OLD_PID="$(cat "$PID_FILE" 2>/dev/null || true)"
  if [[ -n "$OLD_PID" ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "[M6] Already running (PID=$OLD_PID). Check progress with: $SUITE_ROOT/status_m6.sh"
    exit 0
  fi
fi

CMD=(python3 -B -m experiment.openspec_routed.m6_final_suite run
     --suite-root "$SUITE_ROOT"
     --data-root "$DATA_ROOT"
     --authorize-live-models
     --max-parallel "$MAX_PARALLEL")

cd "$WORKTREE"
if [[ "$MODE" == "fg" ]]; then
  echo "$$" > "$PID_FILE"
  echo "[M6] Starting foreground execution (max_parallel=$MAX_PARALLEL)..."
  exec "${{CMD[@]}}" 2>&1 | tee -a "$LOG_FILE"
else
  nohup "${{CMD[@]}}" >> "$LOG_FILE" 2>&1 &
  NEW_PID=$!
  echo "$NEW_PID" > "$PID_FILE"
  echo "[M6] Launched in background! PID=$NEW_PID (max_parallel=$MAX_PARALLEL)"
  echo "[M6] Live log     : tail -f $LOG_FILE"
  echo "[M6] Live status  : $SUITE_ROOT/status_m6.sh"
  echo "[M6] Final report : $SUITE_ROOT/M6_FINAL_REPORT.md (auto-generated on completion)"
fi
"""

    status_content = f"""#!/usr/bin/env bash
set -euo pipefail
cd "{PROJECT}"
python3 -B -m experiment.openspec_routed.m6_final_suite status --suite-root "{suite_root}"
"""

    start_sh.write_text(start_content, encoding="utf-8")
    status_sh.write_text(status_content, encoding="utf-8")
    for s in (start_sh, status_sh):
        s.chmod(s.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return {"start_script": str(start_sh), "status_script": str(status_sh)}


def prepare_m6_suite(
    *,
    data_root: Path,
    suite_root: Path,
    model_profile: str = DEFAULT_MODEL_PROFILE,
) -> dict[str, Any]:
    m_spec = resolve_model_profile(model_profile)
    verified_hashes = verify_frozen_v3_code()
    suite_root.mkdir(parents=True, exist_ok=True)

    subruns_meta: list[dict[str, Any]] = []
    total_tasks = 0
    total_probed_repos = 0

    for spec in M6_SUBRUN_SPECS:
        sub_dir = suite_root / spec["key"]
        if not (sub_dir / "plan.json").is_file():
            print(f"[M6 prepare] Building {spec['key']} (model_profile={m_spec.profile_name}) ...", flush=True)
            plan = prepare_split_run(
                data_root=data_root,
                split_name=spec["split"],
                output_dir=sub_dir,
                with_ti=True,
                spec_version=spec["spec_version"],
                implicit_probe=spec["implicit_probe"],
                model_profile=m_spec.profile_name,
            )
        else:
            plan = verify_lock(sub_dir)
            existing_mp = plan.get("model_profile", DEFAULT_MODEL_PROFILE)
            if existing_mp != m_spec.profile_name:
                raise ValueError(
                    f"Existing M6 subrun {sub_dir} is locked to model_profile={existing_mp!r}, "
                    f"cannot reuse for {m_spec.profile_name!r}"
                )

        if not (sub_dir / "offline-acceptance.json").is_file():
            print(f"[M6 probe] Probing offline containers for {spec['key']} ...", flush=True)
            probe_res = run_offline_probes(sub_dir)
        else:
            probe_res = read_json(sub_dir / "offline-acceptance.json")
        assert probe_res["status"] == "PASS", f"Offline probe failed on {spec['key']}"

        auth = authorize_output(
            sub_dir,
            note="Pre-authorized turnkey M6 blind test suite per user instruction",
        )
        assert auth["formal_execution_authorized"] is True

        n_targets = len(plan["targets"])
        total_tasks += n_targets
        total_probed_repos += int(probe_res["probed_repositories"])
        subruns_meta.append({
            **spec,
            "output_dir": str(sub_dir),
            "version": plan["version"],
            "target_count": n_targets,
            "plan_sha256": auth["plan_sha256"],
            "probed_repositories": probe_res["probed_repositories"],
            "offline_probe_status": probe_res["status"],
            "authorized": True,
        })

    scripts = _write_turnkey_scripts(suite_root, data_root)
    manifest = {
        "schema": "m6-turnkey-suite-v1",
        "prepared_at": now_utc(),
        "model_profile": m_spec.profile_name,
        "model_slug": m_spec.model_slug,
        "data_root": str(data_root),
        "suite_root": str(suite_root),
        "worktree": str(PROJECT),
        "pinned_v3_final_sha256": verified_hashes,
        "total_subruns": len(subruns_meta),
        "total_blind_runs": total_tasks,
        "total_offline_container_probes": total_probed_repos,
        "model_requests_during_prep": 0,
        "gold_labels_touched_during_prep": False,
        "scripts": scripts,
        "subruns": subruns_meta,
    }
    write_json(suite_root / "suite-manifest.json", manifest)
    return manifest


def get_suite_status(suite_root: Path) -> dict[str, Any]:
    manifest = read_json(suite_root / "suite-manifest.json")
    pid_file = suite_root / "m6-runner.pid"
    runner_pid = None
    runner_alive = False
    if pid_file.is_file():
        raw_pid = pid_file.read_text(encoding="utf-8").strip()
        if raw_pid.isdigit():
            runner_pid = int(raw_pid)
            runner_alive = Path(f"/proc/{runner_pid}").exists()

    rows = []
    tot_sealed = tot_failed = tot_running = tot_targets = 0
    for sr in manifest["subruns"]:
        sdir = Path(sr["output_dir"])
        db_path = sdir / "ledger.sqlite3"
        sealed = failed = running = 0
        if db_path.is_file():
            with sqlite3.connect(db_path) as db:
                for (_tid, st) in db.execute("SELECT task_id, state FROM runs"):
                    if st == "DETECT_SEALED":
                        sealed += 1
                    elif st == "RUNNING":
                        running += 1
                    else:
                        failed += 1
        n_t = int(sr["target_count"])
        tot_targets += n_t
        tot_sealed += sealed
        tot_failed += failed
        tot_running += running
        rows.append({
            "key": sr["key"],
            "target_count": n_t,
            "sealed": sealed,
            "running": running,
            "failed": failed,
            "complete": (sdir / "completion.json").is_file() and (sealed + failed == n_t),
        })

    return {
        "checked_at": now_utc(),
        "runner_pid": runner_pid,
        "runner_alive": runner_alive,
        "overall_completed": tot_sealed + tot_failed,
        "overall_sealed": tot_sealed,
        "overall_running": tot_running,
        "overall_failed": tot_failed,
        "overall_total": tot_targets,
        "report_ready": (suite_root / "M6_FINAL_REPORT.md").is_file(),
        "subruns": rows,
    }


def _draft_to_set(draft_path: Path, sealed: bool) -> set[str]:
    if not sealed or not draft_path.is_file():
        return set()
    doc = read_json(draft_path)
    out: set[str] = set()
    for c in doc.get("candidates") or []:
        p = c.get("path", "")
        for s in c.get("symbols") or []:
            if p and s:
                out.add(f"{p}::{s}")
    return out


def _prf(pred: set[str], gold: set[str]) -> tuple[int, int, int, float, float, float]:
    tp = len(pred & gold)
    fp = len(pred - gold)
    fn = len(gold - pred)
    if not gold:
        p = 1.0 if not pred else 0.0
        r = 1.0
        f1 = 1.0 if not pred else 0.0
    else:
        p = tp / len(pred) if pred else 0.0
        r = tp / len(gold)
        f1 = (2 * p * r / (p + r)) if (p + r) > 0 else 0.0
    return tp, fp, fn, p, r, f1


def paired_significance(
    scores_a: list[float],
    scores_b: list[float],
    *,
    n_iter: int = 10_000,
    seed: int = 20261207,
) -> dict[str, Any]:
    """Paired bootstrap 95% CI + two-sided paired sign-flip permutation p-value for (A - B)."""
    assert len(scores_a) == len(scores_b) and len(scores_a) > 0
    n = len(scores_a)
    diffs = [a - b for a, b in zip(scores_a, scores_b)]
    obs_delta = sum(diffs) / n
    wins = sum(1 for d in diffs if d > 1e-9)
    losses = sum(1 for d in diffs if d < -1e-9)
    ties = n - wins - losses

    rng = random.Random(seed)
    boot_means = []
    for _ in range(n_iter):
        s = sum(diffs[rng.randrange(n)] for _ in range(n)) / n
        boot_means.append(s)
    boot_means.sort()
    ci_low = boot_means[int(0.025 * n_iter)]
    ci_high = boot_means[int(0.975 * n_iter)]

    nonzero = [d for d in diffs if abs(d) > 1e-9]
    if not nonzero:
        p_val = 1.0
    else:
        m = len(nonzero)
        obs_abs = abs(sum(nonzero))
        extreme = 0
        for _ in range(n_iter):
            perm_sum = abs(sum(d if rng.getrandbits(1) else -d for d in nonzero))
            if perm_sum >= obs_abs - 1e-12:
                extreme += 1
        p_val = (extreme + 1) / (n_iter + 1)

    return {
        "n_tasks": n,
        "mean_a": round(sum(scores_a) / n, 4),
        "mean_b": round(sum(scores_b) / n, 4),
        "mean_delta": round(obs_delta, 4),
        "bootstrap_95ci": [round(ci_low, 4), round(ci_high, 4)],
        "paired_permutation_p_two_sided": round(p_val, 4),
        "wins_ties_losses": {"wins": wins, "ties": ties, "losses": losses},
    }


def evaluate_m6_suite(*, data_root: Path, suite_root: Path) -> dict[str, Any]:
    manifest = read_json(suite_root / "suite-manifest.json")
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    per_subrun_metrics: dict[str, dict[str, Any]] = {}
    per_group_split_task_f1: dict[tuple[str, str], dict[str, float]] = {}
    per_group_split_task_rec: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}

    for sr in manifest["subruns"]:
        key = sr["key"]
        split = sr["split"]
        grp = sr["group"]
        sdir = Path(sr["output_dir"])
        plan = read_json(sdir / "plan.json")

        tp_sum = fp_sum = fn_sum = 0
        sealed_cnt = empty_cnt = perfect_cnt = pos_cnt = 0
        p_list: list[float] = []
        r_list: list[float] = []
        f1_list: list[float] = []
        tok_list: list[int] = []
        rc_cnt = 0
        by_route: dict[str, list[float]] = defaultdict(list)
        by_repo: dict[str, list[float]] = defaultdict(list)
        task_f1_map: dict[str, float] = {}
        task_detail_map: dict[str, dict[str, Any]] = {}

        for t in plan["targets"]:
            tid = t["task_id"]
            repo = t["repo"]
            route = t["stage1_route"]
            t_dir = Path(t["task_dir"])
            seal_path = t_dir / "seal.json"
            sealed = seal_path.is_file() and read_json(seal_path).get("state") == "DETECT_SEALED"
            if sealed:
                sealed_cnt += 1
            pred = _draft_to_set(t_dir / "planning-artifacts/detection-draft.json", sealed)
            gold = set(host_labels[tid]["gold_testcases"])
            tp, fp, fn, p_v, r_v, f1_v = _prf(pred, gold)
            tp_sum += tp
            fp_sum += fp
            fn_sum += fn

            if gold:
                pos_cnt += 1
                if not pred:
                    empty_cnt += 1
                if abs(f1_v - 1.0) < 1e-9:
                    perfect_cnt += 1
                p_list.append(p_v)
                r_list.append(r_v)
                f1_list.append(f1_v)
                by_route[route].append(f1_v)
                by_repo[repo].append(f1_v)
                task_f1_map[tid] = f1_v
                task_detail_map[tid] = {
                    "repo": repo,
                    "route": route,
                    "tp": tp,
                    "fp": fp,
                    "fn": fn,
                    "empty": len(pred) == 0,
                    "p": p_v,
                    "r": r_v,
                    "f1": f1_v,
                }

            ufile = t_dir / "output/token-usage.json"
            if ufile.is_file():
                ud = read_json(ufile)
                if isinstance(ud.get("total_tokens"), int):
                    tok_list.append(ud["total_tokens"])
            jfile = t_dir / "output/agent.jsonl"
            if jfile.is_file():
                jtxt = jfile.read_text(encoding="utf-8", errors="ignore")
                cmd_lines = [ln for ln in jtxt.splitlines() if '"command_execution"' in ln or '"command":' in ln]
                if "repo-constraints" in ("\n".join(cmd_lines) if cmd_lines else jtxt):
                    rc_cnt += 1

        mi_p = tp_sum / (tp_sum + fp_sum) if (tp_sum + fp_sum) else 0.0
        mi_r = tp_sum / (tp_sum + fn_sum) if (tp_sum + fn_sum) else 0.0
        mi_f1 = (2 * mi_p * mi_r / (mi_p + mi_r)) if (mi_p + mi_r) else 0.0
        tok_sorted = sorted(tok_list)

        per_group_split_task_f1[(split, grp)] = task_f1_map
        per_group_split_task_rec[(split, grp)] = task_detail_map
        per_subrun_metrics[key] = {
            "split": split,
            "group": grp,
            "group_label": sr["group_label"],
            "total_tasks": len(plan["targets"]),
            "sealed_count": sealed_cnt,
            "positive_tasks": pos_cnt,
            "empty_count": empty_cnt,
            "empty_rate": round(empty_cnt / pos_cnt, 4) if pos_cnt else 0.0,
            "perfect_f1_count": perfect_cnt,
            "perfect_f1_rate": round(perfect_cnt / pos_cnt, 4) if pos_cnt else 0.0,
            "macro": {
                "precision": round(sum(p_list) / len(p_list), 4) if p_list else 0.0,
                "recall": round(sum(r_list) / len(r_list), 4) if r_list else 0.0,
                "f1": round(sum(f1_list) / len(f1_list), 4) if f1_list else 0.0,
            },
            "micro": {
                "tp": tp_sum,
                "fp": fp_sum,
                "fn": fn_sum,
                "precision": round(mi_p, 4),
                "recall": round(mi_r, 4),
                "f1": round(mi_f1, 4),
            },
            "by_stage1_route_f1": {rt: {"n": len(vs), "macro_f1": round(sum(vs) / len(vs), 4)} for rt, vs in sorted(by_route.items())},
            "by_repo_f1": {rp: {"n": len(vs), "macro_f1": round(sum(vs) / len(vs), 4)} for rp, vs in sorted(by_repo.items())},
            "telemetry": {
                "median_total_tokens": tok_sorted[len(tok_sorted) // 2] if tok_sorted else 0,
                "repo_constraints_called_tasks": rc_cnt,
            },
        }

    # Combined 93-PR metrics per group
    combined_93: dict[str, Any] = {}
    for grp in ("v2_4", "v3_norm_only", "v3_full"):
        recs = {
            **per_group_split_task_rec[("id_test", grp)],
            **per_group_split_task_rec[("ood_test", grp)],
        }
        n_pos = len(recs)
        tp_s = sum(x["tp"] for x in recs.values())
        fp_s = sum(x["fp"] for x in recs.values())
        fn_s = sum(x["fn"] for x in recs.values())
        mi_p = tp_s / (tp_s + fp_s) if (tp_s + fp_s) else 0.0
        mi_r = tp_s / (tp_s + fn_s) if (tp_s + fn_s) else 0.0
        mi_f1 = (2 * mi_p * mi_r / (mi_p + mi_r)) if (mi_p + mi_r) else 0.0
        emp_s = sum(1 for x in recs.values() if x["empty"])
        perf_s = sum(1 for x in recs.values() if abs(x["f1"] - 1.0) < 1e-9)
        combined_93[grp] = {
            "positive_tasks": n_pos,
            "empty_count": emp_s,
            "empty_rate": round(emp_s / n_pos, 4) if n_pos else 0.0,
            "perfect_f1_count": perf_s,
            "macro": {
                "precision": round(sum(x["p"] for x in recs.values()) / n_pos, 4) if n_pos else 0.0,
                "recall": round(sum(x["r"] for x in recs.values()) / n_pos, 4) if n_pos else 0.0,
                "f1": round(sum(x["f1"] for x in recs.values()) / n_pos, 4) if n_pos else 0.0,
            },
            "micro": {
                "tp": tp_s,
                "fp": fp_s,
                "fn": fn_s,
                "precision": round(mi_p, 4),
                "recall": round(mi_r, 4),
                "f1": round(mi_f1, 4),
            },
        }

    # Paired statistical contrasts across ID-Test, OOD-Test, and Combined-93
    contrasts = [
        ("v3_full_vs_v2_4", "v3_full", "v2_4"),
        ("v3_norm_only_vs_v2_4", "v3_norm_only", "v2_4"),
        ("v3_full_vs_v3_norm_only", "v3_full", "v3_norm_only"),
    ]
    significance: dict[str, dict[str, Any]] = {"id_test": {}, "ood_test": {}, "combined_93": {}}
    for cname, ga, gb in contrasts:
        for sp in ("id_test", "ood_test"):
            tids = sorted(per_group_split_task_f1[(sp, ga)].keys())
            sa = [per_group_split_task_f1[(sp, ga)][k] for k in tids]
            sb = [per_group_split_task_f1[(sp, gb)][k] for k in tids]
            significance[sp][cname] = paired_significance(sa, sb)
        all_id = sorted(per_group_split_task_f1[("id_test", ga)].keys())
        all_ood = sorted(per_group_split_task_f1[("ood_test", ga)].keys())
        sa_all = [per_group_split_task_f1[("id_test", ga)][k] for k in all_id] + [per_group_split_task_f1[("ood_test", ga)][k] for k in all_ood]
        sb_all = [per_group_split_task_f1[("id_test", gb)][k] for k in all_id] + [per_group_split_task_f1[("ood_test", gb)][k] for k in all_ood]
        significance["combined_93"][cname] = paired_significance(sa_all, sb_all)

    eval_doc = {
        "schema": "m6-single-shot-blind-evaluation-v1",
        "evaluated_at": now_utc(),
        "pinned_v3_final_sha256": manifest["pinned_v3_final_sha256"],
        "subruns": per_subrun_metrics,
        "combined_93": combined_93,
        "paired_significance": significance,
    }
    write_json(suite_root / "m6-final-evaluation.json", eval_doc)
    _write_markdown_report(suite_root / "M6_FINAL_REPORT.md", eval_doc)
    return eval_doc


def _write_markdown_report(path: Path, doc: dict[str, Any]) -> None:
    sr = doc["subruns"]
    c93 = doc["combined_93"]
    sig = doc["paired_significance"]

    def row_line(label: str, m: dict[str, Any]) -> str:
        return (
            f"| {label} | `{m['macro']['precision']:.4f}` | `{m['macro']['recall']:.4f}` | "
            f"**`{m['macro']['f1']:.4f}`** | `{m['micro']['f1']:.4f}` | "
            f"`{m['empty_count']}/{m['positive_tasks']}` (`{m['empty_rate']*100:.1f}%`) | `{m['perfect_f1_count']}` |"
        )

    lines = [
        "# M6 一次性盲测与三组消融终测报告（ID-Test 48 题 + OOD-Test 45 题 = 93 题）",
        "",
        f"- 评估时间：`{doc['evaluated_at']}`",
        "- 评估协议：`testcase-v1` 单次锁定盲测（`250,000` rollout fuse，`Train-Only` TI 静态权重）",
        "",
        "## 1. 同分布时间后置盲测集 `ID-Test`（7 仓，48 题）",
        "",
        "| 消融组 | Macro P | Macro R | Macro F1 | Micro F1 | 空预测数（率） | 满分题数 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        row_line("Group 1: `v2.4` 基线", sr["id_test__v2_4"]),
        row_line("Group 2: `v3-Norm-Only`（仅轨道 A 规范）", sr["id_test__v3_norm_only"]),
        row_line("Group 3: `v3-Full`（轨道 A + `repo-constraints`）", sr["id_test__v3_full"]),
        "",
        "## 2. 零样本跨仓库盲测集 `OOD-Test`（`click` / `fastapi` / `networkx`，45 题）",
        "",
        "| 消融组 | Macro P | Macro R | Macro F1 | Micro F1 | 空预测数（率） | 满分题数 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        row_line("Group 1: `v2.4` 基线", sr["ood_test__v2_4"]),
        row_line("Group 2: `v3-Norm-Only`（仅轨道 A 规范）", sr["ood_test__v3_norm_only"]),
        row_line("Group 3: `v3-Full`（轨道 A + `repo-constraints`）", sr["ood_test__v3_full"]),
        "",
        "## 3. 全盲测总集 `Combined Blind Test`（10 仓，93 题）",
        "",
        "| 消融组 | Macro P | Macro R | Macro F1 | Micro F1 | 空预测数（率） | 满分题数 |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
        row_line("Group 1: `v2.4` 基线", c93["v2_4"]),
        row_line("Group 2: `v3-Norm-Only`（仅轨道 A 规范）", c93["v3_norm_only"]),
        row_line("Group 3: `v3-Full`（轨道 A + `repo-constraints`）", c93["v3_full"]),
        "",
        "## 4. 配对统计显著性检验（10,000 次 Bootstrap 95% CI + 双侧配对符号置换检验）",
        "",
        "| 数据集切片 | 对比组（A vs B） | Mean $\\Delta$ Macro F1 | 95% Bootstrap CI | 双侧配对 $p$-value | 胜 / 平 / 负 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: |",
    ]
    for sp_label, sp_key in [("`ID-Test` (48)", "id_test"), ("`OOD-Test` (45)", "ood_test"), ("`Combined` (93)", "combined_93")]:
        for c_label, c_key in [
            ("`v3-Full` vs `v2.4`（总增益）", "v3_full_vs_v2_4"),
            ("`v3-Norm-Only` vs `v2.4`（轨道 A 纯规范增益）", "v3_norm_only_vs_v2_4"),
            ("`v3-Full` vs `v3-Norm-Only`（轨道 B 探针增益）", "v3_full_vs_v3_norm_only"),
        ]:
            s = sig[sp_key][c_key]
            wtl = s["wins_ties_losses"]
            lines.append(
                f"| {sp_label} | {c_label} | `{s['mean_delta']:+.4f}` | "
                f"`[{s['bootstrap_95ci'][0]:+.4f}, {s['bootstrap_95ci'][1]:+.4f}]` | "
                f"`{s['paired_permutation_p_two_sided']:.4f}` | `{wtl['wins']} / {wtl['ties']} / {wtl['losses']}` |"
            )

    lines.extend([
        "",
        "## 5. 全部 10 个仓库的 Macro F1 明细对比",
        "",
        "| 仓库（切片） | 题数 | `v2.4` | `v3-Norm-Only` | `v3-Full` | `v3-Full - v2.4` |",
        "| :--- | :---: | :---: | :---: | :---: | :---: |",
    ])
    for sp_tag, sp_prefix in [("ID", "id_test"), ("OOD", "ood_test")]:
        repos = sorted(sr[f"{sp_prefix}__v2_4"]["by_repo_f1"].keys())
        for rp in repos:
            n_rp = sr[f"{sp_prefix}__v2_4"]["by_repo_f1"][rp]["n"]
            f_24 = sr[f"{sp_prefix}__v2_4"]["by_repo_f1"][rp]["macro_f1"]
            f_no = sr[f"{sp_prefix}__v3_norm_only"]["by_repo_f1"][rp]["macro_f1"]
            f_fu = sr[f"{sp_prefix}__v3_full"]["by_repo_f1"][rp]["macro_f1"]
            lines.append(
                f"| `{rp}` ({sp_tag}) | `{n_rp}` | `{f_24:.4f}` | `{f_no:.4f}` | **`{f_fu:.4f}`** | `{f_fu - f_24:+.4f}` |"
            )

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_m6_suite(
    *,
    data_root: Path,
    suite_root: Path,
    authorize_live: bool = False,
    max_parallel: int = 6,
) -> dict[str, Any]:
    if not authorize_live:
        raise RuntimeError("Live model execution refused: pass --authorize-live-models explicitly")
    verify_frozen_v3_code()
    manifest = read_json(suite_root / "suite-manifest.json")

    for idx, sr in enumerate(manifest["subruns"], 1):
        sdir = Path(sr["output_dir"])
        write_json(suite_root / "m6-suite-status.json", {
            "stage": "RUNNING_SUBRUN",
            "current_index": idx,
            "total_subruns": len(manifest["subruns"]),
            "current_subrun": sr["key"],
            "max_parallel": max_parallel,
            "updated_at": now_utc(),
        })
        print(f"\n=== [M6 {idx}/{len(manifest['subruns'])}] Running {sr['key']} ({sr['target_count']} PRs, max_parallel={max_parallel}) ===", flush=True)
        res = run_authorized_targets(sdir, authorize_live=True, max_parallel=max_parallel)
        print(f"=== [M6 {idx}/{len(manifest['subruns'])}] Completed {sr['key']}: {res} ===", flush=True)

    print("\n=== [M6] All 6 subruns sealed! Computing single-shot blind evaluation & significance report... ===", flush=True)
    eval_doc = evaluate_m6_suite(data_root=data_root, suite_root=suite_root)
    write_json(suite_root / "m6-suite-status.json", {
        "stage": "COMPLETE",
        "completed_at": now_utc(),
        "evaluation_json": str(suite_root / "m6-final-evaluation.json"),
        "report_markdown": str(suite_root / "M6_FINAL_REPORT.md"),
    })
    return eval_doc


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_prep = sub.add_parser("prepare-all")
    p_prep.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_prep.add_argument("--suite-root", type=Path, default=DEFAULT_SUITE_ROOT)
    p_prep.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_stat = sub.add_parser("status")
    p_stat.add_argument("--suite-root", type=Path, default=DEFAULT_SUITE_ROOT)

    p_run = sub.add_parser("run")
    p_run.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_run.add_argument("--suite-root", type=Path, default=DEFAULT_SUITE_ROOT)
    p_run.add_argument("--authorize-live-models", action="store_true")
    p_run.add_argument("--max-parallel", type=int, default=6)

    p_eval = sub.add_parser("evaluate")
    p_eval.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_eval.add_argument("--suite-root", type=Path, default=DEFAULT_SUITE_ROOT)

    args = parser.parse_args()
    if args.action == "prepare-all":
        res = prepare_m6_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            model_profile=args.model_profile,
        )
        print(json.dumps({
            "status": "M6_TURNKEY_READY",
            "model_profile": res["model_profile"],
            "model_slug": res["model_slug"],
            "total_subruns": res["total_subruns"],
            "total_blind_runs": res["total_blind_runs"],
            "total_offline_container_probes": res["total_offline_container_probes"],
            "scripts": res["scripts"],
        }, indent=2))
        return 0
    if args.action == "status":
        st = get_suite_status(args.suite_root)
        print(json.dumps(st, indent=2))
        return 0
    if args.action == "run":
        ev = run_m6_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            authorize_live=args.authorize_live_models,
            max_parallel=args.max_parallel,
        )
        print(json.dumps({"status": "M6_EVALUATION_COMPLETE", "combined_93": ev["combined_93"]}, indent=2))
        return 0
    if args.action == "evaluate":
        ev = evaluate_m6_suite(data_root=args.data_root, suite_root=args.suite_root)
        print(json.dumps({"status": "M6_EVALUATION_COMPLETE", "combined_93": ev["combined_93"]}, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
