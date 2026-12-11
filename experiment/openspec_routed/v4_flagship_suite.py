"""OpenSpec-Routed v4 Flagship Orchestrator:
- Milestone V4-2: 0-Token Offline Diagnostic on Full-Train hard cases & high-FP tasks
- Milestone V4-3: Grey-Box Full-Dev (33 Active + 30 Negative = 63 PRs) preparation, execution & Gold-blind aggregate evaluation
- Milestone V4-4:
    * Track E1: Paired 93-PR Positive Blind Test (reusing sealed M6 v2.4, v3-Norm-Only & v3-Full + running v4-No-ShortCircuit & v4-Full)
    * Track E2: Brand-new 80-PR Negative/Add-Only Blind Test (Specificity + Mode-C New-Test File Placement Accuracy)
    * Track E3: Downstream `Detect -> Update -> pytest` Executable Pass@1 Verification on 12 held-out Scrapy baseline images
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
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
import time
from typing import Any
import yaml

from .m6_final_suite import _draft_to_set, _prf, paired_significance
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
    DEEPSEEK_SECRET_FILE,
    FV_RUNTIME_DIR,
    PORTABLE_SITECUSTOMIZE,
    PORTABLE_STAGE_ENTRYPOINT,
    PROJECT,
    PROXY_IMAGE,
    REFERENCE_SECURITY_TASK,
    REMINDER_TOKENS,
    ROLLOUT_LIMIT_TOKENS,
    TIMEOUT_SECONDS,
    _api_refusal,
    _extract_api_error_text,
    _formal_launch_cmd,
    _hardlink_or_copy_tree,
    _make_read_only_files,
    authorize_output,
    detect_masked_scrapy_paths,
    evaluate_aggregate,
    now_utc,
    prepare_split_run,
    read_json,
    render_task_compose,
    run_authorized_targets,
    run_offline_probes,
    sha256_file,
    verify_lock,
    write_json,
)
from .reverse_analyzer import PORTABLE_TEST_RE, RAW_PR_SOURCES
from .scorer import score_pr_text

DEFAULT_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")
DEFAULT_NEG_DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v4-negative-data-20261208-v1")

RAW_PR_SOURCES_10: dict[str, Path] = {
    **RAW_PR_SOURCES,
    "fastapi/fastapi": Path("/data2/wangzuohit/NLPU-experiments/ood3-collection-20261204-v1/fastapi__fastapi/raw_prs/fastapi__fastapi.jsonl"),
    "networkx/networkx": Path("/data2/wangzuohit/NLPU-experiments/ood3-collection-20261204-v1/networkx__networkx/raw_prs/networkx__networkx.jsonl"),
    "pallets/click": Path("/data2/wangzuohit/NLPU-experiments/ood3-collection-20261204-v1/pallets__click/raw_prs/pallets__click.jsonl"),
}
TRAIN157_V24_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v2.4-train157-baseline-20261204-v1")
REV157_ROOT = Path("/data2/wangzuohit/NLPU-experiments/sdd-reverse-analysis-train157-20261204-v1")
DEV33_V24_SEALED = Path("/data2/wangzuohit/NLPU-experiments/dev33-v2.4-baseline-20261206-v1")
DEV33_V3_SEALED = Path("/data2/wangzuohit/NLPU-experiments/dev33-v3-round2-20261206-v1")
M6_SEALED_ROOT = Path("/data2/wangzuohit/NLPU-experiments/m6-final-20261207-v1")

DEFAULT_V4_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v4-dev63-20261208-v1")
DEFAULT_V4_E1_E2_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v4-flagship-e1-e2-20261208-v1")
DEFAULT_V4_E3_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v4-flagship-e3-update-20261208-v1")
FV_CLI = BENCH / "batch/public_fv/fv.py"


# ----------------------- Milestone V4-2: 0-Token Offline Diagnostic -----------------------
TRAIN_HARD_DIAGNOSTIC_CASES: list[dict[str, Any]] = [
    {
        "task_id": "scrapy__scrapy__pr7846",
        "category": "P2_CROSS_FILE_BASE_SUITE",
        "prod_symbols": "scrapy/core/downloader/handlers/http11.py,scrapy/core/downloader/handlers/http2.py",
        "planned_calls": "",
        "anchors": "ip_address,idna,hostname",
        "paths": "tests/test_downloader_handlers_http2.py",
    },
    {
        "task_id": "scrapy__scrapy__pr7575",
        "category": "P2_CROSS_FILE_BASE_SUITE",
        "prod_symbols": "scrapy/core/downloader/handlers/http11.py",
        "planned_calls": "",
        "anchors": "proxy,https,connect",
        "paths": "tests/test_proxy_connect.py",
    },
    {
        "task_id": "pandas-dev__pandas__pr70740",
        "category": "P2_CROSS_FILE_BASE_SUITE",
        "prod_symbols": "pandas/core/arrays/base.py::ExtensionArray",
        "planned_calls": "",
        "anchors": "delete,concatenate,__array_function__",
        "paths": "pandas/tests/extension/test_arrow.py",
    },
    {
        "task_id": "ansible__ansible__pr87149",
        "category": "P2_MONKEYPATCH_INTERCEPT_HAZARD",
        "prod_symbols": "lib/ansible/module_utils/basic.py::AnsibleModule",
        "planned_calls": "os.makedirs",
        "anchors": "AnsibleModule,tmpdir,makedirs",
        "paths": "",
    },
    {
        "task_id": "pandas-dev__pandas__pr65885",
        "category": "P2_NAMESPACE_DICT_INTROSPECTION",
        "prod_symbols": "pandas/__init__.py",
        "planned_calls": "",
        "anchors": "lazy,__dict__,serializable",
        "paths": "",
    },
    {
        "task_id": "scrapy__scrapy__pr7986",
        "category": "P2_STRING_LITERAL_MODULE_PATH",
        "prod_symbols": "scrapy/core/http2/stream.py",
        "planned_calls": "",
        "anchors": "scrapy.core.http2.stream,stream",
        "paths": "",
    },
    {
        "task_id": "pandas-dev__pandas__pr66537",
        "category": "P3_XFAIL_MARKER_REVERSAL",
        "prod_symbols": "pandas/core/indexes/base.py::Index.astype",
        "planned_calls": "",
        "anchors": "astype,NotImplementedError,arrow,columns",
        "paths": "",
    },
    {
        "task_id": "ansible__ansible__pr87540",
        "category": "P3_VERSION_SKIP_GUARD",
        "prod_symbols": "test/lib/ansible_test/_internal/commands/sanity/pylint.py",
        "planned_calls": "",
        "anchors": "3.15,pylint,version",
        "paths": "",
    },
    {
        "task_id": "scikit-learn__scikit-learn__pr13864",
        "category": "P3_CANONICAL_PARAMETRIZE_MODE_B",
        "prod_symbols": "sklearn/metrics/pairwise.py::pairwise_distances",
        "planned_calls": "",
        "anchors": "pairwise_distances,boolean,DataConversionWarning",
        "paths": "sklearn/metrics/tests/test_pairwise.py",
    },
    {
        "task_id": "scikit-learn__scikit-learn__pr25092",
        "category": "P1_SIBLING_COVERAGE_GAP_MATRIX",
        "prod_symbols": "sklearn/ensemble/_hist_gradient_boosting/gradient_boosting.py",
        "planned_calls": "",
        "anchors": "categorical,feature_names,encoding",
        "paths": "sklearn/ensemble/_hist_gradient_boosting/tests/test_gradient_boosting.py",
    },
]


def run_train_offline_diagnostic(*, data_root: Path, output_path: Path) -> dict[str, Any]:
    """Run 0-token offline verification of v3 `repo-constraints` vs v4 `compile-spec-card` + `RepoTestGraph`."""
    split_manifest = read_json(data_root / "split-manifest.json")
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)
    by_tid = {r["task_id"]: r for r in split_manifest["records"] if r["split"] == "train"}

    case_reports: list[dict[str, Any]] = []
    v3_hits = 0
    v4_top8_must_audit_graph_hits = 0
    v4_top8_must_audit_nograph_hits = 0
    v4_full_card_graph_hits = 0

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for idx, case in enumerate(TRAIN_HARD_DIAGNOSTIC_CASES):
            tid = case["task_id"]
            row = by_tid[tid]
            snap = Path(row["base_snapshot_path"])
            gold_set = set(host_labels[tid]["gold_testcases"])
            gold_files = {g.split("::", 1)[0] for g in gold_set}

            # 1. v3 `repo-constraints` baseline
            v3_cmd = [
                sys.executable, str(FV_CLI), "repo-constraints",
                "--repository", str(snap),
                "--anchors", case["anchors"],
                "--paths", case["paths"],
                "--max-bytes", "8192",
            ]
            p_v3 = subprocess.run(v3_cmd, check=True, capture_output=True, text=True)
            doc_v3 = json.loads(p_v3.stdout)
            v3_ids: set[str] = set()
            for x in doc_v3.get("marker_and_version_guards") or []:
                v3_ids.add(x["id"])
            for x in doc_v3.get("indirect_couplings") or []:
                v3_ids.add(x["id"])
            for fp in doc_v3.get("candidate_file_profiles") or []:
                for sm in fp.get("canonical_parametrized_homes") or []:
                    v3_ids.add(sm["id"])
            hit_v3 = bool(gold_set & v3_ids)
            if hit_v3:
                v3_hits += 1

            # 2. v4 `compile-spec-card` (with RepoTestGraph vs --no-repo-graph)
            card_with_graph = tmp_dir / f"card_graph_{idx}.json"
            card_no_graph = tmp_dir / f"card_nograph_{idx}.json"
            cmd_base = [
                sys.executable,
                str(FV_CLI),
                "compile-spec-card",
                "--repository",
                str(snap),
                "--prod-symbols",
                case["prod_symbols"],
                "--planned-calls",
                case["planned_calls"],
                "--anchors",
                case["anchors"],
                "--paths",
                case["paths"],
            ]
            t0 = time.monotonic()
            subprocess.run(cmd_base + ["--out-card", str(card_with_graph)], check=True, capture_output=True, text=True)
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            subprocess.run(cmd_base + ["--no-repo-graph", "--out-card", str(card_no_graph)], check=True, capture_output=True, text=True)

            doc_g = read_json(card_with_graph)
            doc_ng = read_json(card_no_graph)

            def surfaced_ids_and_files(doc: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
                top8_ma = {x["test_id"] for x in (doc.get("must_audit_candidates") or [])}
                ids: set[str] = set(top8_ma)
                files: set[str] = set(doc.get("stem_isomorphic_files") or [])
                for x in doc.get("interception_hazards") or []:
                    ids.add(x["test_id"])
                    files.add(x["test_id"].split("::", 1)[0])
                for x in doc.get("marker_and_version_guards") or []:
                    ids.add(x["id"])
                    files.add(x["id"].split("::", 1)[0])
                for x in doc.get("indirect_couplings") or []:
                    ids.add(x["id"])
                    files.add(x["id"].split("::", 1)[0])
                for cfb in doc.get("cross_file_base_suites") or []:
                    files.add(cfb["base_file"])
                    for b_id in cfb.get("top_valid_base_test_ids") or []:
                        ids.add(b_id)
                for fp in doc.get("candidate_files_and_siblings") or []:
                    files.add(fp["path"])
                    for sm in fp.get("sibling_matrix") or []:
                        ids.add(sm["id"])
                return top8_ma, ids, files

            ma_g, ids_g, files_g = surfaced_ids_and_files(doc_g)
            ma_ng, _ids_ng, _files_ng = surfaced_ids_and_files(doc_ng)

            hit_ma_g = bool(gold_set & ma_g)
            hit_ma_ng = bool(gold_set & ma_ng)
            hit_id_g = bool(gold_set & ids_g)
            hit_file_g = bool(gold_files & files_g)
            if hit_ma_g:
                v4_top8_must_audit_graph_hits += 1
            if hit_ma_ng:
                v4_top8_must_audit_nograph_hits += 1
            if hit_id_g:
                v4_full_card_graph_hits += 1

            case_reports.append({
                "task_id": tid,
                "category": case["category"],
                "gold_count": len(gold_set),
                "v3_repo_constraints_hit": hit_v3,
                "v4_top8_must_audit_without_graph_hit": hit_ma_ng,
                "v4_top8_must_audit_with_graph_hit": hit_ma_g,
                "v4_full_card_exact_id_hit": hit_id_g,
                "v4_matched_gold_ids": sorted(gold_set & ids_g),
                "v4_file_hit": hit_file_g,
                "elapsed_ms": elapsed_ms,
            })

    # Diagnostic B: Simulate Rule S1/S2 FP-pruning potential across Full-Train 1A multi-prediction tasks
    rev_summary = read_json(REV157_ROOT / "reverse-analysis-summary.json")
    multi_pred_1a_fp_tasks = 0
    same_file_fp_in_1a_with_tp = 0
    for t_meta in rev_summary["tasks"]:
        if t_meta["stage1_route"] == "1A_FULL_PROSE" and t_meta["tp"] >= 1 and t_meta["fp"] >= 1:
            multi_pred_1a_fp_tasks += 1
            rcard = read_json(REV157_ROOT / "reverse_cards" / f"{t_meta['task_id']}.json")
            gold_files = {g.split("::", 1)[0] for g in rcard["gold_testcases"]}
            for fp_item in rcard.get("fp_backward_localization") or []:
                fp_id = fp_item if isinstance(fp_item, str) else fp_item.get("pred_id", "")
                if fp_id and fp_id.split("::", 1)[0] in gold_files:
                    same_file_fp_in_1a_with_tp += 1

    n_cases = len(TRAIN_HARD_DIAGNOSTIC_CASES)
    report = {
        "schema": "v4-train-offline-diagnostic-v2",
        "evaluated_at": now_utc(),
        "model_requests": 0,
        "hard_cases_tested": n_cases,
        "v3_repo_constraints_exact_id_hits": v3_hits,
        "v4_top8_must_audit_hits_without_repo_graph": v4_top8_must_audit_nograph_hits,
        "v4_top8_must_audit_hits_with_repo_graph": v4_top8_must_audit_graph_hits,
        "v4_full_card_exact_id_hits": v4_full_card_graph_hits,
        "v3_recall_rate": round(v3_hits / n_cases, 4),
        "v4_top8_must_audit_recall_without_graph": round(v4_top8_must_audit_nograph_hits / n_cases, 4),
        "v4_top8_must_audit_recall_with_graph": round(v4_top8_must_audit_graph_hits / n_cases, 4),
        "v4_full_card_recall_rate": round(v4_full_card_graph_hits / n_cases, 4),
        "train_1a_mixed_tp_fp_analysis": {
            "1a_tasks_with_both_tp_and_fp": multi_pred_1a_fp_tasks,
            "same_file_sibling_fps_targetable_by_s1_s2": same_file_fp_in_1a_with_tp,
        },
        "cases": case_reports,
    }
    write_json(output_path, report)
    return report


# ----------------------- Track E2: True Negative Dataset Builder & Evaluator -----------------------
def _load_ground_truth_added_test_files(needed: list[tuple[str, int]]) -> dict[tuple[str, int], list[str]]:
    by_repo: dict[str, set[int]] = defaultdict(set)
    for rp, pid in needed:
        by_repo[rp].add(pid)
    out: dict[tuple[str, int], list[str]] = {}
    for repo, pids in by_repo.items():
        src = RAW_PR_SOURCES_10.get(repo)
        if not src or not src.is_file():
            continue
        with src.open(encoding="utf-8") as f:
            for ln in f:
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                pid = int(rec["pr_id"])
                if pid in pids:
                    tfiles = sorted(
                        cf["filename"]
                        for cf in (rec.get("changed_files") or [])
                        if PORTABLE_TEST_RE.search(cf.get("filename", ""))
                    )
                    out[(repo, pid)] = tfiles
    return out


def build_true_negative_dataset(
    *,
    pos_data_root: Path = DEFAULT_DATA_ROOT,
    neg_data_root: Path = DEFAULT_NEG_DATA_ROOT,
) -> dict[str, Any]:
    """Deterministically materialize 110 strictly AST-verified Mode-C Add-Only Negative PRs
    (`final_status == EXCLUDED_NO_MODIFIED_EXISTING_TEST`, `target_test_count == 0`, `gold_testcases == []`):
      - 30 Negative Dev + 44 ID-Negative Blind Test (chronological split within 6 ID repos)
      - 36 OOD-Negative Blind Test (12 per unseen OOD repo: fastapi, networkx, pallets/click)
    Zero network calls; leaves sealed M1 `ten-repo-data-20261204-v1` untouched."""
    if (neg_data_root / "split-manifest.json").is_file() and (neg_data_root / "ten-repo-enriched-prs.jsonl").is_file():
        return read_json(neg_data_root / "split-manifest.json")

    import posixpath
    from pathlib import PurePosixPath
    import random
    import tarfile

    wa_root = Path("/data2/wangzuohit/NLPU-experiments/test-intention/weight-audit-four-repos-20261119-v1")
    b1_dec = Path("/data2/wangzuohit/NLPU-experiments/multi-repo-screening-20261119-v1/all-pr-decisions.jsonl")
    b2_dec = Path("/data2/wangzuohit/NLPU-experiments/new-repos-screening-allow-ci-unknown-20261127-v1/all-pr-decisions.jsonl")
    b2_coll = Path("/data2/wangzuohit/NLPU-experiments/new-repos-closed-pr-20261127-v1")
    ood_dec = Path("/data2/wangzuohit/NLPU-experiments/ood3-screening-20261204-v1/all-pr-decisions.jsonl")
    ood_coll = Path("/data2/wangzuohit/NLPU-experiments/ood3-collection-20261204-v1")

    id_quotas = {
        "django/django": (7, 11),
        "pandas-dev/pandas": (7, 11),
        "scikit-learn/scikit-learn": (7, 10),
        "psf/requests": (4, 6),
        "ansible/ansible": (4, 4),
        "matplotlib/matplotlib": (1, 2),
    }
    ood_quotas = {
        "fastapi/fastapi": 12,
        "networkx/networkx": 12,
        "pallets/click": 12,
    }

    neg_decisions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for dec_file in (b1_dec, b2_dec, ood_dec):
        for ln in dec_file.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            r = json.loads(ln)
            if r.get("hard_filter_pass") and r.get("final_status") == "EXCLUDED_NO_MODIFIED_EXISTING_TEST":
                assert int(r.get("target_test_count") or 0) == 0
                repo = r["repo"]
                bsha = r["base_sha"]
                rkey = repo.replace("/", "__")
                if repo in ("ansible/ansible", "matplotlib/matplotlib", "pandas-dev/pandas"):
                    if not (wa_root / "archives" / rkey / f"{bsha}.tar.gz").is_file():
                        continue
                elif repo in ("django/django", "psf/requests", "scikit-learn/scikit-learn"):
                    if not (b2_coll / "base-snapshots" / rkey / bsha).is_dir():
                        continue
                neg_decisions[repo].append(r)

    # Load raw PR records for candidate IDs
    raw_by_key: dict[tuple[str, int], dict[str, Any]] = {}
    for repo, cands in neg_decisions.items():
        want_pids = {int(x["pr_id"]) for x in cands}
        src = RAW_PR_SOURCES_10[repo]
        with src.open(encoding="utf-8") as f:
            for ln in f:
                if not ln.strip():
                    continue
                rec = json.loads(ln)
                pid = int(rec["pr_id"])
                if pid in want_pids:
                    raw_by_key[(repo, pid)] = rec

    neg_data_root.mkdir(parents=True, exist_ok=True)
    snap_out_root = neg_data_root / "full-base-snapshots"
    snap_out_root.mkdir(parents=True, exist_ok=True)

    def materialize_base_snapshot(repo: str, bsha: str) -> Path:
        rkey = repo.replace("/", "__")
        existing_pos = pos_data_root / "full-base-snapshots" / rkey / bsha
        if existing_pos.is_dir():
            return existing_pos
        if repo in ("django/django", "psf/requests", "scikit-learn/scikit-learn"):
            p = b2_coll / "base-snapshots" / rkey / bsha
            assert p.is_dir(), f"Missing batch2 snapshot: {p}"
            return p
        if repo in ("fastapi/fastapi", "networkx/networkx", "pallets/click"):
            existing_ood = ood_coll / "base-snapshots" / rkey / bsha
            if existing_ood.is_dir():
                return existing_ood
            dest = snap_out_root / rkey / bsha
            if dest.is_dir():
                return dest
            gcache = ood_coll / "git-cache" / rkey
            dest.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix=".ood-neg-", dir=dest.parent) as tmp:
                stg = Path(tmp) / "src"
                stg.mkdir()
                idx_f = Path(tmp) / "index"
                env = dict(os.environ, GIT_INDEX_FILE=str(idx_f), GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
                subprocess.run(["git", "-C", str(gcache), "read-tree", bsha], env=env, check=True, capture_output=True)
                subprocess.run(["git", "-C", str(gcache), "checkout-index", "--all", f"--prefix={stg}/"], env=env, check=True, capture_output=True)
                stg.rename(dest)
            return dest
        # batch1 tar.gz unpack
        dest = snap_out_root / rkey / bsha
        stamp = dest.parent / f"{bsha}.complete.json"
        if dest.is_dir() and stamp.is_file():
            return dest
        archive = wa_root / "archives" / rkey / f"{bsha}.tar.gz"
        assert archive.is_file(), f"Missing archive {archive}"
        dest.parent.mkdir(parents=True, exist_ok=True)
        stg = dest.parent / f".stage-{bsha}"
        if stg.exists():
            shutil.rmtree(stg)
        stg.mkdir(parents=True)
        links = []
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                parts = PurePosixPath(member.name).parts
                rel = PurePosixPath(*parts[1:])
                if not rel.parts:
                    continue
                assert not rel.is_absolute() and ".." not in rel.parts
                out_p = stg / str(rel)
                if member.isfile():
                    out_p.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as s_f, out_p.open("wb") as d_f:
                        shutil.copyfileobj(s_f, d_f)
                    if member.mode & 0o111:
                        out_p.chmod(0o755)
                elif member.issym():
                    norm = posixpath.normpath(posixpath.join(str(rel.parent), member.linkname))
                    if not member.linkname.startswith("/") and norm != ".." and not norm.startswith("../"):
                        links.append((str(rel), member.linkname))
        for r_s, tgt in links:
            lp = stg / r_s
            lp.parent.mkdir(parents=True, exist_ok=True)
            lp.symlink_to(tgt)
        if dest.exists():
            shutil.rmtree(dest)
        stg.rename(dest)
        stamp.write_text(json.dumps({"repo": repo, "base_sha": bsha}) + "\n", encoding="utf-8")
        return dest

    selected_records: list[dict[str, Any]] = []
    enriched_lines: list[str] = []
    neg_labels: dict[str, Any] = {}

    def build_candidate_rows(repo: str) -> list[dict[str, Any]]:
        rows = []
        for dec in neg_decisions[repo]:
            pid = int(dec["pr_id"])
            raw = raw_by_key.get((repo, pid))
            if not raw:
                continue
            tfiles = [cf["filename"] for cf in (raw.get("changed_files") or []) if PORTABLE_TEST_RE.search(cf.get("filename", ""))]
            if not tfiles:
                continue
            title = str(raw.get("title") or "")
            body = str(raw.get("body") or "")
            created_at = str(raw.get("created_at") or raw.get("merged_at") or "")
            merged_at = str(raw.get("merged_at") or created_at)
            sc = score_pr_text(title=title, pr_body=body, inlined_issues=[], skipped_pr_refs=[], skipped_external_refs=[])
            tid = f"{repo.replace('/', '__')}__pr{pid}"
            rows.append({
                "task_id": tid,
                "repo": repo,
                "pr_id": pid,
                "base_sha": raw["base_sha"],
                "pr_created_at": created_at,
                "pr_merged_at": merged_at,
                "pr_author": str(raw.get("author") or "unknown"),
                "title": title,
                "body": body,
                "readiness_score": sc["total_score"],
                "stage1_route": sc["stage1_route"],
                "completeness_subtype": sc["completeness_subtype"],
                "is_bare_missing_backport": bool(sc["metrics"]["is_bare_backport"] and sc["stage1_route"] == "1C_INFO_MISSING"),
                "added_test_files": sorted(tfiles),
            })
        return sorted(rows, key=lambda x: (x["pr_created_at"], x["pr_id"]))

    # 1. ID True Negatives: deterministic sample then chronological split (earlier -> dev, later -> id_test)
    for repo, (n_dev, n_test) in sorted(id_quotas.items()):
        pool = build_candidate_rows(repo)
        need = n_dev + n_test
        assert len(pool) >= need, f"Insufficient true negatives for {repo}: {len(pool)} < {need}"
        rng = random.Random(f"v4-neg-20261208::{repo}")
        non_bare = [r for r in pool if not r["is_bare_missing_backport"]]
        src_pool = non_bare if len(non_bare) >= need else pool
        chosen = sorted(rng.sample(src_pool, need), key=lambda x: (x["pr_created_at"], x["pr_id"]))
        for idx_c, item in enumerate(chosen):
            sp = "dev" if idx_c < n_dev else "id_test"
            snap_p = materialize_base_snapshot(repo, item["base_sha"])
            selected_records.append({
                "task_id": item["task_id"],
                "repo": repo,
                "pr_id": item["pr_id"],
                "base_sha": item["base_sha"],
                "pr_created_at": item["pr_created_at"],
                "pr_merged_at": item["pr_merged_at"],
                "title": item["title"],
                "readiness_score": item["readiness_score"],
                "stage1_route": item["stage1_route"],
                "completeness_subtype": item["completeness_subtype"],
                "is_bare_missing_backport": item["is_bare_missing_backport"],
                "inlined_issue_count": 0,
                "fit_repo_path": str(snap_p),
                "base_snapshot_path": str(snap_p),
                "split": sp,
                "active": True,
                "v24_status": "TRUE_NEGATIVE_ADD_ONLY",
            })

    # 2. OOD True Negatives: 12 per unseen OOD repo
    for repo, n_ood in sorted(ood_quotas.items()):
        pool = build_candidate_rows(repo)
        assert len(pool) >= n_ood, f"Insufficient OOD true negatives for {repo}: {len(pool)} < {n_ood}"
        rng = random.Random(f"v4-neg-20261208::{repo}")
        non_bare = [r for r in pool if not r["is_bare_missing_backport"]]
        src_pool = non_bare if len(non_bare) >= n_ood else pool
        chosen = sorted(rng.sample(src_pool, n_ood), key=lambda x: (x["pr_created_at"], x["pr_id"]))
        for item in chosen:
            snap_p = materialize_base_snapshot(repo, item["base_sha"])
            selected_records.append({
                "task_id": item["task_id"],
                "repo": repo,
                "pr_id": item["pr_id"],
                "base_sha": item["base_sha"],
                "pr_created_at": item["pr_created_at"],
                "pr_merged_at": item["pr_merged_at"],
                "title": item["title"],
                "readiness_score": item["readiness_score"],
                "stage1_route": item["stage1_route"],
                "completeness_subtype": item["completeness_subtype"],
                "is_bare_missing_backport": item["is_bare_missing_backport"],
                "inlined_issue_count": 0,
                "fit_repo_path": str(snap_p),
                "base_snapshot_path": str(snap_p),
                "split": "ood_test",
                "active": True,
                "v24_status": "TRUE_NEGATIVE_ADD_ONLY",
            })

    # Write ten-repo-enriched-prs.jsonl, host-only labels (all empty gold_testcases=[]), shared TI weights & bundle cache symlink
    for rec in selected_records:
        raw = raw_by_key[(rec["repo"], rec["pr_id"])]
        enriched_lines.append(json.dumps({
            "task_id": rec["task_id"],
            "repo": rec["repo"],
            "pr_id": rec["pr_id"],
            "base_sha": rec["base_sha"],
            "pr_created_at": rec["pr_created_at"],
            "pr_merged_at": rec["pr_merged_at"],
            "pr_author": str(raw.get("author") or "unknown"),
            "title": rec["title"],
            "body": str(raw.get("body") or ""),
            "enriched_body": str(raw.get("body") or ""),
            "inlined_issues": [],
            "skipped_pr_refs": [],
            "skipped_external_refs": [],
            "skipped_other_refs": [],
        }, ensure_ascii=False))
        neg_labels[rec["task_id"]] = {"gold_testcases": [], "kind": "TRUE_NEGATIVE_ADD_ONLY"}

    (neg_data_root / "ten-repo-enriched-prs.jsonl").write_text("\n".join(enriched_lines) + "\n", encoding="utf-8")
    shutil.copy2(pos_data_root / "train-only-ti-weights.json", neg_data_root / "train-only-ti-weights.json")
    ti_link = neg_data_root / "ti-bundles-fast10"
    if not ti_link.exists():
        ti_link.symlink_to(pos_data_root / "ti-bundles-fast10")
    write_json(neg_data_root / "host-only/HOST-ten-repo-labels.json", {"labels": neg_labels})

    split_counts = Counter(r["split"] for r in selected_records)
    manifest = {
        "schema_version": "v4-true-negative-add-only-v1",
        "created_at": now_utc(),
        "total_prs": len(selected_records),
        "split_counts": dict(split_counts),
        "records": selected_records,
    }
    write_json(neg_data_root / "split-manifest.json", manifest)
    return manifest


def evaluate_negative_and_placement(*, data_root: Path, output_dir: Path, blind_summary_only: bool = False) -> dict[str, Any]:
    """Evaluate Specificity (false-alarm suppression) and Mode-C new-test file placement on Negative/Add-Only PRs."""
    plan = read_json(output_dir / "plan.json")
    needed = [(t["repo"], int(t["pr_id"])) for t in plan["targets"]]
    gt_files_map = _load_ground_truth_added_test_files(needed)

    n_total = len(plan["targets"])
    n_sealed = 0
    n_true_empty = 0
    total_false_positives = 0
    n_placement_emitted = 0
    n_exact_file_hit = 0
    n_same_dir_hit = 0

    for t in plan["targets"]:
        repo = t["repo"]
        pid = int(t["pr_id"])
        t_dir = Path(t["task_dir"])
        seal_file = t_dir / "seal.json"
        sealed = seal_file.is_file() and read_json(seal_file).get("state") == "DETECT_SEALED"
        if not sealed:
            continue
        n_sealed += 1
        draft_file = t_dir / "planning-artifacts/detection-draft.json"
        preds: set[str] = set()
        if draft_file.is_file():
            dd = read_json(draft_file)
            for c in dd.get("candidates") or []:
                for s in c.get("symbols") or []:
                    if c.get("path") and s:
                        preds.add(f"{c['path']}::{s}")
        if not preds:
            n_true_empty += 1
        else:
            total_false_positives += len(preds)

        pl_file = t_dir / "planning-artifacts/new-test-placement.json"
        gt_tfiles = gt_files_map.get((repo, pid), [])
        if pl_file.is_file():
            n_placement_emitted += 1
            pl_doc = read_json(pl_file)
            pred_tf = str(pl_doc.get("target_file", "")).strip().lstrip("/")
            if pred_tf and gt_tfiles:
                if pred_tf in gt_tfiles:
                    n_exact_file_hit += 1
                    n_same_dir_hit += 1
                else:
                    pred_dir = str(Path(pred_tf).parent.as_posix())
                    if any(str(Path(gf).parent.as_posix()) == pred_dir for gf in gt_tfiles):
                        n_same_dir_hit += 1

    denom = n_sealed if n_sealed else 0
    res = {
        "schema": "v4-negative-specificity-and-placement-v1",
        "evaluated_at": now_utc(),
        "version": plan.get("version"),
        "split": plan.get("split"),
        "total_negative_tasks": n_total,
        "sealed_count": n_sealed,
        "true_empty_count": n_true_empty,
        "specificity_true_empty_rate": round(n_true_empty / denom, 4) if denom else 0.0,
        "total_false_positive_methods": total_false_positives,
        "avg_fp_per_negative_pr": round(total_false_positives / denom, 3) if denom else 0.0,
        "mode_c_placement": {
            "emitted_count": n_placement_emitted,
            "exact_file_top1_hits": n_exact_file_hit,
            "same_directory_hits": n_same_dir_hit,
            "exact_file_accuracy_over_emitted": round(n_exact_file_hit / n_placement_emitted, 4) if n_placement_emitted else 0.0,
            "same_dir_accuracy_over_emitted": round(n_same_dir_hit / n_placement_emitted, 4) if n_placement_emitted else 0.0,
            "exact_file_accuracy_over_all_negative": round(n_exact_file_hit / denom, 4) if denom else 0.0,
            "same_dir_accuracy_over_all_negative": round(n_same_dir_hit / denom, 4) if denom else 0.0,
        },
    }
    out_name = "negative-aggregate-metrics.json" if blind_summary_only else "negative-evaluation.json"
    write_json(output_dir / out_name, res)
    return res


# ----------------------- Milestone V4-3 & V4-4 (Tracks E1 & E2) Suite Orchestration -----------------------
V4_DEV_SUBRUN_SPECS: list[dict[str, Any]] = [
    {
        "key": "dev_active__v4_full",
        "split": "dev",
        "subset_mode": "active",
        "use_true_negative_data": False,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
    {
        "key": "dev_negative__v2_4",
        "split": "dev",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v2_4",
        "spec_version": "v2.4",
        "v4_spec_compiler": False,
        "v4_repo_graph": False,
        "v4_short_circuit": False,
    },
    {
        "key": "dev_negative__v4_full",
        "split": "dev",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
]

V4_E1_E2_SUBRUN_SPECS: list[dict[str, Any]] = [
    # Track E1: 93 Positive Blind PRs (48 ID-Test + 45 OOD-Test; v2_4 & v3_full reused from sealed M6)
    {
        "key": "id_test__v4_no_short_circuit",
        "track": "E1_POSITIVE",
        "split": "id_test",
        "subset_mode": "active",
        "use_true_negative_data": False,
        "group": "v4_no_short_circuit",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": False,
    },
    {
        "key": "id_test__v4_full",
        "track": "E1_POSITIVE",
        "split": "id_test",
        "subset_mode": "active",
        "use_true_negative_data": False,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
    {
        "key": "ood_test__v4_no_short_circuit",
        "track": "E1_POSITIVE",
        "split": "ood_test",
        "subset_mode": "active",
        "use_true_negative_data": False,
        "group": "v4_no_short_circuit",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": False,
    },
    {
        "key": "ood_test__v4_full",
        "track": "E1_POSITIVE",
        "split": "ood_test",
        "subset_mode": "active",
        "use_true_negative_data": False,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
    # Track E2: 80 Brand-New Untouched True Negative/Add-Only Blind PRs (44 ID-Neg + 36 OOD-Neg)
    {
        "key": "id_neg__v2_4",
        "track": "E2_NEGATIVE",
        "split": "id_test",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v2_4",
        "spec_version": "v2.4",
        "v4_spec_compiler": False,
        "v4_repo_graph": False,
        "v4_short_circuit": False,
    },
    {
        "key": "id_neg__v4_full",
        "track": "E2_NEGATIVE",
        "split": "id_test",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
    {
        "key": "ood_neg__v2_4",
        "track": "E2_NEGATIVE",
        "split": "ood_test",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v2_4",
        "spec_version": "v2.4",
        "v4_spec_compiler": False,
        "v4_repo_graph": False,
        "v4_short_circuit": False,
    },
    {
        "key": "ood_neg__v4_full",
        "track": "E2_NEGATIVE",
        "split": "ood_test",
        "subset_mode": "active",
        "use_true_negative_data": True,
        "group": "v4_full",
        "spec_version": "v4",
        "v4_spec_compiler": True,
        "v4_repo_graph": True,
        "v4_short_circuit": True,
    },
]


def prepare_subrun_suite(
    *,
    data_root: Path,
    suite_root: Path,
    specs: list[dict[str, Any]],
    schema_name: str,
    neg_data_root: Path = DEFAULT_NEG_DATA_ROOT,
    model_profile: str = DEFAULT_MODEL_PROFILE,
) -> dict[str, Any]:
    """Prepare and offline-probe all subruns in `specs` with ZERO model calls and formal_execution_authorized=False."""
    m_spec = resolve_model_profile(model_profile)
    if any(sp.get("use_true_negative_data") for sp in specs):
        build_true_negative_dataset(pos_data_root=data_root, neg_data_root=neg_data_root)
    suite_root.mkdir(parents=True, exist_ok=True)
    subruns_meta: list[dict[str, Any]] = []
    total_targets = 0
    total_probes = 0
    for spec in specs:
        eff_data_root = neg_data_root if spec.get("use_true_negative_data") else data_root
        sub_dir = suite_root / spec["key"]
        if not (sub_dir / "plan.json").is_file():
            print(f"[prepare] Building {spec['key']} (model_profile={m_spec.profile_name}) ...", flush=True)
            plan = prepare_split_run(
                data_root=eff_data_root,
                split_name=spec["split"],
                output_dir=sub_dir,
                with_ti=True,
                spec_version=spec["spec_version"],
                subset_mode=spec["subset_mode"],
                implicit_probe=(spec["spec_version"] in ("v3", "v4")),
                v4_spec_compiler=spec["v4_spec_compiler"],
                v4_repo_graph=spec["v4_repo_graph"],
                v4_short_circuit=spec["v4_short_circuit"],
                skill_mode=spec.get("skill_mode", "auto"),
                model_profile=m_spec.profile_name,
            )
        else:
            plan = verify_lock(sub_dir)
            existing_mp = plan.get("model_profile", DEFAULT_MODEL_PROFILE)
            if existing_mp != m_spec.profile_name:
                raise ValueError(
                    f"Existing subrun {sub_dir} is locked to model_profile={existing_mp!r}, "
                    f"cannot reuse for {m_spec.profile_name!r}"
                )
        if not (sub_dir / "offline-acceptance.json").is_file():
            print(f"[probe] Offline container probe for {spec['key']} ...", flush=True)
            probe_res = run_offline_probes(sub_dir)
        else:
            probe_res = read_json(sub_dir / "offline-acceptance.json")
        assert probe_res["status"] == "PASS", f"Offline probe failed on {spec['key']}"
        n_t = len(plan["targets"])
        total_targets += n_t
        total_probes += int(probe_res["probed_repositories"])
        subruns_meta.append({
            **spec,
            "model_profile": m_spec.profile_name,
            "model_slug": m_spec.model_slug,
            "output_dir": str(sub_dir),
            "version": plan["version"],
            "target_count": n_t,
            "probed_repositories": probe_res["probed_repositories"],
            "offline_probe_status": probe_res["status"],
        })
    manifest = {
        "schema": schema_name,
        "prepared_at": now_utc(),
        "model_profile": m_spec.profile_name,
        "model_slug": m_spec.model_slug,
        "data_root": str(data_root),
        "suite_root": str(suite_root),
        "total_subruns": len(subruns_meta),
        "total_runs": total_targets,
        "total_offline_container_probes": total_probes,
        "model_requests_during_prep": 0,
        "subruns": subruns_meta,
    }
    write_json(suite_root / "suite-manifest.json", manifest)
    return manifest


def run_subrun_suite(*, suite_root: Path, authorize_live: bool, max_parallel: int) -> dict[str, Any]:
    if not authorize_live:
        raise RuntimeError("Refusing live model calls without explicit --authorize-live-models")
    manifest = read_json(suite_root / "suite-manifest.json")
    results = []
    for sr in manifest["subruns"]:
        sdir = Path(sr["output_dir"])
        auth_file = sdir / "authorization.json"
        if not (auth_file.is_file() and read_json(auth_file).get("formal_execution_authorized") is True):
            authorize_output(sdir, note="Authorized explicitly by user for V4 Flagship evaluation")
        print(f"[run] Executing {sr['key']} ({sr['target_count']} targets, max_parallel={max_parallel}) ...", flush=True)
        comp = run_authorized_targets(sdir, authorize_live=authorize_live, max_parallel=max_parallel)
        results.append({"key": sr["key"], **comp})
    out = {"status": "COMPLETE", "finished_at": now_utc(), "subruns": results}
    write_json(suite_root / "suite-completion.json", out)
    return out


def evaluate_dev_suite(*, data_root: Path, suite_root: Path) -> dict[str, Any]:
    """Gold-blind aggregate evaluation on Full Dev (33 Active + 30 Negative = 63 PRs)."""
    active_v24 = evaluate_aggregate(data_root=data_root, output_dir=DEV33_V24_SEALED)
    active_v3 = evaluate_aggregate(data_root=data_root, output_dir=DEV33_V3_SEALED)
    active_v4 = evaluate_aggregate(data_root=data_root, output_dir=suite_root / "dev_active__v4_full")
    neg_v24 = evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "dev_negative__v2_4", blind_summary_only=True)
    neg_v4 = evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "dev_negative__v4_full", blind_summary_only=True)
    summary = {
        "schema": "v4-dev63-gold-blind-aggregate-v1",
        "evaluated_at": now_utc(),
        "active_dev_33": {
            "v2_4": active_v24,
            "v3_full": active_v3,
            "v4_full": active_v4,
        },
        "negative_dev_30": {
            "v2_4": neg_v24,
            "v4_full": neg_v4,
        },
    }
    write_json(suite_root / "dev63-aggregate-summary.json", summary)
    return summary


def _load_per_task_rows(output_dir: Path, host_labels: dict[str, Any]) -> list[dict[str, Any]]:
    plan = read_json(output_dir / "plan.json")
    all_targets = list(plan.get("reused_targets", [])) + list(plan.get("targets", []))
    rows: list[dict[str, Any]] = []
    for t in sorted(all_targets, key=lambda x: x["task_id"]):
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        seal_file = t_dir / "seal.json"
        sealed = seal_file.is_file() and read_json(seal_file).get("state") == "DETECT_SEALED"
        pred = _draft_to_set(t_dir / "planning-artifacts/detection-draft.json", sealed)
        gold = set(host_labels[tid]["gold_testcases"])
        tp, fp, fn, p, r, f1 = _prf(pred, gold)
        rows.append({
            "task_id": tid,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": p,
            "recall": r,
            "f1": f1,
            "empty_prediction": (len(pred) == 0),
        })
    return rows


def evaluate_e1_e2_suite(*, data_root: Path, suite_root: Path, m6_sealed_root: Path = M6_SEALED_ROOT) -> dict[str, Any]:
    """Evaluate Track E1 (93 Positive Blind PRs with paired bootstrap/permutation) and Track E2 (80 Negative Blind PRs)."""
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    e1_dirs = {
        ("id_test", "v2_4"): m6_sealed_root / "id_test__v2_4",
        ("id_test", "v3_norm_only"): m6_sealed_root / "id_test__v3_norm_only",
        ("id_test", "v3_full"): m6_sealed_root / "id_test__v3_full",
        ("id_test", "v4_no_short_circuit"): suite_root / "id_test__v4_no_short_circuit",
        ("id_test", "v4_full"): suite_root / "id_test__v4_full",
        ("ood_test", "v2_4"): m6_sealed_root / "ood_test__v2_4",
        ("ood_test", "v3_norm_only"): m6_sealed_root / "ood_test__v3_norm_only",
        ("ood_test", "v3_full"): m6_sealed_root / "ood_test__v3_full",
        ("ood_test", "v4_no_short_circuit"): suite_root / "ood_test__v4_no_short_circuit",
        ("ood_test", "v4_full"): suite_root / "ood_test__v4_full",
    }

    per_split_group_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    per_split_group_agg: dict[tuple[str, str], dict[str, Any]] = {}
    for (sp, grp), sdir in e1_dirs.items():
        agg = evaluate_aggregate(data_root=data_root, output_dir=sdir)
        rows = _load_per_task_rows(sdir, host_labels)
        per_split_group_agg[(sp, grp)] = agg
        per_split_group_rows[(sp, grp)] = rows

    # Note: paired_significance(scores_a, scores_b) computes (A - B), so g_new is A and g_base is B
    contrasts = [
        ("v4_full_vs_v2_4", "v4_full", "v2_4"),
        ("v4_full_vs_v3_full", "v4_full", "v3_full"),
        ("v4_full_vs_v4_no_short_circuit", "v4_full", "v4_no_short_circuit"),
        ("v4_no_short_circuit_vs_v3_full", "v4_no_short_circuit", "v3_full"),
    ]
    e1_significance: dict[str, dict[str, Any]] = {}
    for sp in ("id_test", "ood_test", "combined_93"):
        e1_significance[sp] = {}
        for cname, g_new, g_base in contrasts:
            if sp == "combined_93":
                rows_new = per_split_group_rows[("id_test", g_new)] + per_split_group_rows[("ood_test", g_new)]
                rows_base = per_split_group_rows[("id_test", g_base)] + per_split_group_rows[("ood_test", g_base)]
            else:
                rows_new = per_split_group_rows[(sp, g_new)]
                rows_base = per_split_group_rows[(sp, g_base)]
            map_new = {r["task_id"]: r["f1"] for r in rows_new}
            map_base = {r["task_id"]: r["f1"] for r in rows_base}
            tids = sorted(map_new.keys())
            e1_significance[sp][cname] = paired_significance(
                [map_new[t] for t in tids],
                [map_base[t] for t in tids],
            )

    # Combined-93 group summaries
    combined_93_groups: dict[str, Any] = {}
    for grp in ("v2_4", "v3_norm_only", "v3_full", "v4_no_short_circuit", "v4_full"):
        all_rows = per_split_group_rows[("id_test", grp)] + per_split_group_rows[("ood_test", grp)]
        tp = sum(r["tp"] for r in all_rows)
        fp = sum(r["fp"] for r in all_rows)
        fn = sum(r["fn"] for r in all_rows)
        mp = tp / (tp + fp) if (tp + fp) else 0.0
        mr = tp / (tp + fn) if (tp + fn) else 0.0
        mf1 = (2 * mp * mr / (mp + mr)) if (mp + mr) else 0.0
        combined_93_groups[grp] = {
            "total_tasks": len(all_rows),
            "macro_f1": round(sum(r["f1"] for r in all_rows) / len(all_rows), 4),
            "micro_f1": round(mf1, 4),
            "empty_prediction_rate": round(sum(1 for r in all_rows if r["empty_prediction"]) / len(all_rows), 4),
            "tp": tp,
            "fp": fp,
            "fn": fn,
        }

    # Track E2: 80 Negative Blind PRs (44 ID-Neg + 36 OOD-Neg)
    e2_results = {
        "id_neg_44": {
            "v2_4": evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "id_neg__v2_4"),
            "v4_full": evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "id_neg__v4_full"),
        },
        "ood_neg_36": {
            "v2_4": evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "ood_neg__v2_4"),
            "v4_full": evaluate_negative_and_placement(data_root=data_root, output_dir=suite_root / "ood_neg__v4_full"),
        },
    }
    combined_80_neg: dict[str, Any] = {}
    for grp in ("v2_4", "v4_full"):
        r_id = e2_results["id_neg_44"][grp]
        r_ood = e2_results["ood_neg_36"][grp]
        tot_n = r_id["total_negative_tasks"] + r_ood["total_negative_tasks"]
        tot_sealed = r_id["sealed_count"] + r_ood["sealed_count"]
        tot_empty = r_id["true_empty_count"] + r_ood["true_empty_count"]
        tot_fp = r_id["total_false_positive_methods"] + r_ood["total_false_positive_methods"]
        tot_em = r_id["mode_c_placement"]["emitted_count"] + r_ood["mode_c_placement"]["emitted_count"]
        tot_ex = r_id["mode_c_placement"]["exact_file_top1_hits"] + r_ood["mode_c_placement"]["exact_file_top1_hits"]
        tot_sd = r_id["mode_c_placement"]["same_directory_hits"] + r_ood["mode_c_placement"]["same_directory_hits"]
        combined_80_neg[grp] = {
            "total_negative_tasks": tot_n,
            "sealed_count": tot_sealed,
            "true_empty_count": tot_empty,
            "specificity_true_empty_rate": round(tot_empty / tot_sealed, 4) if tot_sealed else 0.0,
            "total_false_positive_methods": tot_fp,
            "avg_fp_per_negative_pr": round(tot_fp / tot_sealed, 3) if tot_sealed else 0.0,
            "mode_c_placement": {
                "emitted_count": tot_em,
                "exact_file_top1_hits": tot_ex,
                "same_directory_hits": tot_sd,
                "exact_file_accuracy_over_emitted": round(tot_ex / tot_em, 4) if tot_em else 0.0,
                "same_dir_accuracy_over_emitted": round(tot_sd / tot_em, 4) if tot_em else 0.0,
                "exact_file_accuracy_over_all_negative": round(tot_ex / tot_sealed, 4) if tot_sealed else 0.0,
                "same_dir_accuracy_over_all_negative": round(tot_sd / tot_sealed, 4) if tot_sealed else 0.0,
            },
        }
    e2_results["combined_neg_80"] = combined_80_neg

    out = {
        "schema": "v4-flagship-e1-e2-evaluation-v1",
        "evaluated_at": now_utc(),
        "track_e1_positive_93": {
            "id_test_48": {grp: per_split_group_agg[("id_test", grp)] for grp in ("v2_4", "v3_norm_only", "v3_full", "v4_no_short_circuit", "v4_full")},
            "ood_test_45": {grp: per_split_group_agg[("ood_test", grp)] for grp in ("v2_4", "v3_norm_only", "v3_full", "v4_no_short_circuit", "v4_full")},
            "combined_93": combined_93_groups,
            "paired_significance": e1_significance,
        },
        "track_e2_negative_80": e2_results,
    }
    write_json(suite_root / "v4-e1-e2-evaluation.json", out)
    return out


# ----------------------- Track E3: Downstream Detect -> Update -> pytest Pass@1 -----------------------
UPDATE_STAGE_PROMPT = (
    "Perform only the Update implementation phase. Read /task-input/task.md. "
    "Do not run tests. Never modify production code or project configuration. Modify only tests/. "
    "Use only /input/detection-manifest.json and the mounted sealed planning artifacts at "
    "/workspace/openspec/changes to update the localized test methods in place so they verify "
    "the requested behavior and contract clauses; do not modify test files outside the sealed candidate paths."
)


def _load_scrapy_prod_patches(pr_ids: set[int]) -> dict[int, list[dict[str, Any]]]:
    src = RAW_PR_SOURCES["scrapy/scrapy"]
    out: dict[int, list[dict[str, Any]]] = {}
    with src.open(encoding="utf-8") as f:
        for ln in f:
            if not ln.strip():
                continue
            rec = json.loads(ln)
            pid = int(rec["pr_id"])
            if pid in pr_ids:
                prod_cfs = [
                    cf for cf in (rec.get("changed_files") or [])
                    if not PORTABLE_TEST_RE.search(cf.get("filename", ""))
                ]
                out[pid] = prod_cfs
    return out


def render_update_task_compose(
    *,
    project_name: str,
    task_id: str,
    workspace_dir: Path,
    sealed_planning_dir: Path,
    sealed_manifest_path: Path,
    task_input_dir: Path,
    output_dir: Path,
    runtime_dir: Path,
    public_detect_dir: Path,
    seccomp_path: Path,
    haproxy_cfg_path: Path,
    entrypoint_path: Path,
    sitecustomize_path: Path,
    subnet_octet: int,
    include_secret: bool,
    model_profile: str = DEFAULT_MODEL_PROFILE,
    secret_file: Path | None = None,
) -> dict[str, Any]:
    """Build official `SDD_STAGE=update` `mode-sealed-detect` Docker Compose specification:
    `/workspace` read-only, `/workspace/tests` writable, `/workspace/openspec/changes` read-only,
    `/input/detection-manifest.json` read-only."""
    doc = render_task_compose(
        project_name=project_name,
        task_id=task_id,
        workspace_dir=workspace_dir,
        planning_dir=sealed_planning_dir,
        task_input_dir=task_input_dir,
        output_dir=output_dir,
        runtime_dir=runtime_dir,
        public_detect_dir=public_detect_dir,
        fv_tools_dir=None,
        fv_runtime_dir=None,
        seccomp_path=seccomp_path,
        haproxy_cfg_path=haproxy_cfg_path,
        entrypoint_path=entrypoint_path,
        sitecustomize_path=sitecustomize_path,
        subnet_octet=subnet_octet,
        masked_site_packages=[],
        include_secret=include_secret,
        model_profile=model_profile,
        secret_file=secret_file,
    )
    agent_svc = doc["services"].pop("openspec-detect-agent")
    proxy_svc = doc["services"].pop("openspec-detect-proxy")
    agent_svc["profiles"] = ["openspec-update"]
    proxy_svc["profiles"] = ["openspec-update"]
    agent_svc["depends_on"] = {"openspec-update-proxy": {"condition": "service_healthy", "required": True}}
    agent_svc["environment"]["SDD_STAGE"] = "update"
    agent_svc["environment"]["UPDATE_TARGET_POLICY"] = "sealed-detect"
    agent_svc["labels"]["sdd.stage"] = "update"
    proxy_svc["labels"]["sdd.stage"] = "update"

    # Update volumes: make /workspace/openspec/changes read_only, mount /workspace/tests read-write & /input/detection-manifest.json read_only
    new_vols = []
    for v in agent_svc["volumes"]:
        if v.get("target") == "/workspace/openspec/changes":
            v = {**v, "read_only": True}
        new_vols.append(v)
    new_vols.append({
        "type": "bind",
        "source": str(workspace_dir / "tests"),
        "target": "/workspace/tests",
        "bind": {"create_host_path": False},
    })
    new_vols.append({
        "type": "bind",
        "source": str(sealed_manifest_path),
        "target": "/input/detection-manifest.json",
        "read_only": True,
        "bind": {"create_host_path": False},
    })
    agent_svc["volumes"] = new_vols
    doc["services"]["openspec-update-agent"] = agent_svc
    doc["services"]["openspec-update-proxy"] = proxy_svc
    return doc


def prepare_e3_update_suite(
    *,
    data_root: Path,
    e3_root: Path,
    dev_v4_root: Path = DEFAULT_V4_DEV_ROOT,
    e1_v4_root: Path = DEFAULT_V4_E1_E2_ROOT,
    model_profile: str = DEFAULT_MODEL_PROFILE,
) -> dict[str, Any]:
    """Prepare Track E3 downstream `Update` runs on the 12 held-out Scrapy PRs (5 Dev + 7 ID-Test) x 3 groups."""
    m_spec = resolve_model_profile(model_profile)
    split_manifest = read_json(data_root / "split-manifest.json")
    scrapy_heldout = [
        r for r in split_manifest["records"]
        if r["repo"] == "scrapy/scrapy" and r.get("active", r.get("is_active")) and r["split"] in ("dev", "id_test")
    ]
    source_map = {
        ("dev", "v2_4"): DEV33_V24_SEALED,
        ("dev", "v3_full"): DEV33_V3_SEALED,
        ("dev", "v4_full"): dev_v4_root / "dev_active__v4_full",
        ("id_test", "v2_4"): M6_SEALED_ROOT / "id_test__v2_4",
        ("id_test", "v3_full"): M6_SEALED_ROOT / "id_test__v3_full",
        ("id_test", "v4_full"): e1_v4_root / "id_test__v4_full",
    }

    e3_root.mkdir(parents=True, exist_ok=True)
    exec_root = e3_root / "execution-root"
    rt_dir = exec_root / "runtime"
    sec_dir = exec_root / "security"
    pub_dir = exec_root / "public_detect"
    for d in (rt_dir, sec_dir, pub_dir):
        d.mkdir(parents=True, exist_ok=True)

    src_runtime = BENCH / "environments/agent-runtime/codex-0.153.4_node-24.20.0_uv-0.12.10_linux-amd64/config-templates"
    shutil.copytree(src_runtime, rt_dir, dirs_exist_ok=True)
    profile_bundle_audit = verify_profile_bundle(m_spec, rt_dir, BENCH)
    shutil.copytree(BENCH / "batch/public_detect", pub_dir, dirs_exist_ok=True)
    shutil.copy2(REFERENCE_SECURITY_TASK / "compose/security/seccomp.json", sec_dir / "seccomp.json")
    shutil.copy2(BENCH / m_spec.haproxy_cfg_relpath, sec_dir / "haproxy.cfg")
    (sec_dir / "sdd-stage-entrypoint").write_text(PORTABLE_STAGE_ENTRYPOINT, encoding="utf-8")
    (sec_dir / "sdd-stage-entrypoint").chmod(0o755)
    (sec_dir / "sitecustomize.py").write_text(PORTABLE_SITECUSTOMIZE, encoding="utf-8")

    # Upgrade config.toml token cap to ROLLOUT_LIMIT_TOKENS (250k) matching Detect
    cfg_toml = (rt_dir / "config.toml").read_text(encoding="utf-8")
    cfg_toml = cfg_toml.replace("limit_tokens = 100000", f"limit_tokens = {ROLLOUT_LIMIT_TOKENS}")
    (rt_dir / "config.toml").write_text(cfg_toml, encoding="utf-8")
    _make_read_only_files(rt_dir)
    _make_read_only_files(pub_dir)

    targets: list[dict[str, Any]] = []
    for row in sorted(scrapy_heldout, key=lambda x: (x["split"], int(x["pr_id"]))):
        tid = row["task_id"]
        sp = row["split"]
        base_sha = row["base_sha"]
        base_snap = Path(row["base_snapshot_path"])
        # Verify baseline Docker image exists locally
        img_chk = subprocess.run(
            ["docker", "image", "inspect", f"scrapy-sdd-batch-baseline:{base_sha}"],
            capture_output=True, text=True,
        )
        assert img_chk.returncode == 0, f"Missing baseline image scrapy-sdd-batch-baseline:{base_sha}"

        for grp in ("v2_4", "v3_full", "v4_full"):
            detect_root = source_map[(sp, grp)]
            detect_plan = read_json(detect_root / "plan.json")
            det_target = next(
                t for t in (detect_plan.get("targets", []) + detect_plan.get("reused_targets", []))
                if t["task_id"] == tid
            )
            det_tdir = Path(det_target["task_dir"])
            draft_path = det_tdir / "planning-artifacts/detection-draft.json"
            assert draft_path.is_file(), f"Missing sealed detection-draft.json at {draft_path}"
            draft_doc = read_json(draft_path)
            candidates = draft_doc.get("candidates") or []

            run_key = f"{grp}__{tid}"
            u_dir = e3_root / "tasks" / run_key
            ws_dir = u_dir / "workspace"
            in_dir = u_dir / "sealed-input"
            out_dir = u_dir / "output"
            if ws_dir.exists():
                for p in sorted(ws_dir.rglob("*"), reverse=True):
                    if p.is_dir() and not p.is_symlink():
                        os.chmod(p, 0o755)
                os.chmod(ws_dir, 0o755)
                shutil.rmtree(ws_dir)
            for d in (in_dir, out_dir):
                d.mkdir(parents=True, exist_ok=True)
            os.chmod(out_dir, 0o777)

            shutil.copytree(base_snap, ws_dir, symlinks=True)
            os.chmod(ws_dir, 0o755)
            for p in ws_dir.rglob("*"):
                if p.is_dir() and not p.is_symlink():
                    os.chmod(p, 0o755)
                elif p.is_file() and not p.is_symlink():
                    os.chmod(p, 0o644)
            # Ensure tests/ is writable for user 1007 inside container and initialize clean base git commit for diff extraction
            for p in (ws_dir / "tests").rglob("*"):
                if p.is_dir() and not p.is_symlink():
                    os.chmod(p, 0o777)
                elif p.is_file() and not p.is_symlink():
                    os.chmod(p, 0o666)
            os.chmod(ws_dir / "tests", 0o777)
            (ws_dir / "openspec/changes").mkdir(parents=True, exist_ok=True)
            (ws_dir / "openspec/specs").mkdir(parents=True, exist_ok=True)
            (ws_dir / ".codex").mkdir(parents=True, exist_ok=True)
            src_skills = REFERENCE_SECURITY_TASK / "runs/openspec/detect/workspace/.agents/skills"
            if src_skills.is_dir():
                shutil.copytree(src_skills, ws_dir / ".agents/skills", dirs_exist_ok=True)
            else:
                (ws_dir / ".agents").mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", str(ws_dir)], check=True)
            subprocess.run(["git", "-C", str(ws_dir), "config", "user.email", "bench@sdd.local"], check=True)
            subprocess.run(["git", "-C", str(ws_dir), "config", "user.name", "sdd-bench"], check=True)
            subprocess.run(["git", "-C", str(ws_dir), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(ws_dir), "commit", "-q", "-m", "base"], check=True)

            # Copy sealed planning-artifacts & build sealed detection-manifest.json
            sealed_plan_copy = in_dir / "planning-artifacts"
            if sealed_plan_copy.exists():
                shutil.rmtree(sealed_plan_copy)
            shutil.copytree(det_tdir / "planning-artifacts", sealed_plan_copy)
            _make_read_only_files(sealed_plan_copy)

            manifest_doc = {
                "schema_version": 1,
                "manifest_type": "SEALED_DETECTION",
                "task_id": tid,
                "method": "openspec",
                "group": grp,
                "base_sha": base_sha,
                "candidates": candidates,
            }
            manifest_path = in_dir / "detection-manifest.json"
            write_json(manifest_path, manifest_doc)
            manifest_path.chmod(0o444)
            (u_dir / "prompt.txt").write_text(UPDATE_STAGE_PROMPT + "\n", encoding="utf-8")

            targets.append({
                "run_key": run_key,
                "group": grp,
                "split": sp,
                "task_id": tid,
                "pr_id": int(row["pr_id"]),
                "base_sha": base_sha,
                "base_snapshot_path": str(base_snap),
                "task_dir": str(u_dir),
                "task_input_dir": str(det_tdir / "experiment-inputs"),
                "sealed_planning_dir": str(sealed_plan_copy),
                "sealed_manifest_path": str(manifest_path),
                "candidate_paths": sorted({c["path"] for c in candidates if c.get("path")}),
                "has_nonempty_detect_candidates": bool(candidates),
            })

    plan = {
        "schema": "v4-e3-downstream-update-plan-v1",
        "prepared_at": now_utc(),
        "model_profile": m_spec.profile_name,
        "model_slug": m_spec.model_slug,
        "model_bundle_audit": profile_bundle_audit,
        "total_heldout_scrapy_prs": len(scrapy_heldout),
        "total_update_targets": len(targets),
        "model_requests_during_prep": 0,
        "targets": targets,
    }
    write_json(e3_root / "plan.json", plan)
    return plan


def run_e3_update_suite(*, e3_root: Path, authorize_live: bool, max_parallel: int = 4) -> dict[str, Any]:
    """Execute Track E3 `SDD_STAGE=update` containers for targets with non-empty sealed candidates (empty candidates short-circuit cleanly with 0 tokens)."""
    if not authorize_live:
        raise RuntimeError("Refusing live Update model calls without explicit --authorize-live-models")
    plan = read_json(e3_root / "plan.json")
    m_spec = resolve_model_profile(plan.get("model_profile", DEFAULT_MODEL_PROFILE))
    secret_file = resolve_secret_file(m_spec)
    assert secret_file.is_file(), f"Missing secret file for {m_spec.profile_name}: {secret_file}"
    exec_root = e3_root / "execution-root"
    db_path = e3_root / "ledger.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS update_runs (run_key TEXT PRIMARY KEY, state TEXT NOT NULL, detail TEXT NOT NULL)")
        done = {
            rk for (rk, st) in db.execute("SELECT run_key, state FROM update_runs")
            if st in ("UPDATE_DONE", "SKIPPED_EMPTY_DETECT", "FAILED")
        }

    if str(BENCH) not in sys.path:
        sys.path.insert(0, str(BENCH))
    from batch.token_usage import record_usage

    pending = [t for t in plan["targets"] if t["run_key"] not in done]
    slots: queue.Queue[int] = queue.Queue()
    for s in range(1, max_parallel + 1):
        slots.put(90 + s)
    db_lock = threading.Lock()
    abort_event = threading.Event()

    def run_one(t: dict[str, Any]) -> tuple[str, str]:
        rk = t["run_key"]
        u_dir = Path(t["task_dir"])
        out_dir = u_dir / "output"
        if not t["has_nonempty_detect_candidates"]:
            (out_dir / "candidate.patch").write_text("", encoding="utf-8")
            detail = {"finished_at": now_utc(), "reason": "EMPTY_DETECT_CANDIDATES"}
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO update_runs VALUES (?, ?, ?)", (rk, "SKIPPED_EMPTY_DETECT", json.dumps(detail)))
            return rk, "SKIPPED_EMPTY_DETECT"
        if abort_event.is_set():
            return rk, "ABORTED_API_REFUSAL"
        slot = slots.get()
        proj = f"upd-{rk.replace('_', '-')[:40]}-s{slot}"
        cfile = u_dir / "compose.update.yaml"
        try:
            compose_doc = render_update_task_compose(
                project_name=proj,
                task_id=t["task_id"],
                workspace_dir=u_dir / "workspace",
                sealed_planning_dir=Path(t["sealed_planning_dir"]),
                sealed_manifest_path=Path(t["sealed_manifest_path"]),
                task_input_dir=Path(t["task_input_dir"]),
                output_dir=out_dir,
                runtime_dir=exec_root / "runtime",
                public_detect_dir=exec_root / "public_detect",
                seccomp_path=exec_root / "security/seccomp.json",
                haproxy_cfg_path=exec_root / "security/haproxy.cfg",
                entrypoint_path=exec_root / "security/sdd-stage-entrypoint",
                sitecustomize_path=exec_root / "security/sitecustomize.py",
                subnet_octet=slot,
                include_secret=True,
                model_profile=m_spec.profile_name,
                secret_file=secret_file,
            )
            cfile.write_text(yaml.safe_dump(compose_doc, sort_keys=False), encoding="utf-8")
            env = dict(os.environ, SDD_DETECT_DEADLINE_EPOCH=str(int(time.time()) + TIMEOUT_SECONDS))
            base_cmd = ["docker", "compose", "-f", str(cfile), "--profile", "openspec-update", "--project-name", proj]
            subprocess.run(base_cmd + ["up", "-d", "--wait", "--wait-timeout", "120", "openspec-update-proxy"],
                           env=env, check=True, capture_output=True, text=True)
            prompt_text = (u_dir / "prompt.txt").read_text(encoding="utf-8")
            res = subprocess.run(
                base_cmd + ["run", "--rm", "--no-deps", "openspec-update-agent", "/bin/sh", "-c", _formal_launch_cmd(m_spec.profile_name)],
                env=env, input=prompt_text, text=True, capture_output=True,
            )
            (out_dir / "agent.jsonl").write_text(res.stdout, encoding="utf-8")
            (out_dir / "agent.stderr.log").write_text(res.stderr, encoding="utf-8")
            record_usage(out_dir / "agent.jsonl", exit_code=res.returncode)

            ws_dir = u_dir / "workspace"
            subprocess.run(["git", "-C", str(ws_dir), "add", "-N", "tests"], capture_output=True, check=False)
            diff_proc = subprocess.run(["git", "-C", str(ws_dir), "diff", "HEAD", "--", "tests"], capture_output=True, text=True, check=True)
            patch_text = diff_proc.stdout
            (out_dir / "candidate.patch").write_text(patch_text, encoding="utf-8")

            if _api_refusal(_extract_api_error_text(res.stdout, res.stderr), m_spec.profile_name):
                abort_event.set()
                st = "REFUSED_API_BALANCE_OR_KEY"
            else:
                st = "UPDATE_DONE" if bool(patch_text.strip()) else "FAILED"
            detail = {"finished_at": now_utc(), "returncode": res.returncode, "patch_bytes": len(patch_text.encode("utf-8"))}
            with db_lock, sqlite3.connect(db_path) as db:
                db.execute("INSERT OR REPLACE INTO update_runs VALUES (?, ?, ?)", (rk, st, json.dumps(detail)))
            print(f"[{st}] {rk} (patch_bytes={detail['patch_bytes']})", flush=True)
            return rk, st
        finally:
            if cfile.is_file():
                subprocess.run(["docker", "compose", "-f", str(cfile), "--profile", "openspec-update", "--project-name", proj, "down", "-v", "--remove-orphans"],
                               capture_output=True, check=False)
            slots.put(slot)

    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        futs = [pool.submit(run_one, t) for t in pending]
        for f in as_completed(futs):
            f.result()

    with sqlite3.connect(db_path) as db:
        counts = Counter(st for (_, st) in db.execute("SELECT run_key, state FROM update_runs"))
    comp = {"status": "COMPLETE", "finished_at": now_utc(), "counts": dict(counts)}
    write_json(e3_root / "update-completion.json", comp)
    return comp


def evaluate_patch_in_scrapy_baseline_container(
    *,
    base_sha: str,
    base_snapshot: Path,
    prod_changed_files: list[dict[str, Any]],
    candidate_test_patch: str,
    target_test_files: list[str],
    work_dir: Path,
) -> dict[str, Any]:
    """Run offline `--network none` pytest inside `scrapy-sdd-batch-baseline:<base_sha>` on Base and Head."""
    image = f"scrapy-sdd-batch-baseline:{base_sha}"
    if not candidate_test_patch.strip() or not target_test_files:
        return {
            "has_nonempty_patch": False,
            "head_pass": False,
            "base_fail_head_pass": False,
            "detail": "EMPTY_CANDIDATE_PATCH_OR_TARGETS",
        }

    def run_pytest_on_tree(tree_dir: Path) -> tuple[int, str]:
        cmd = [
            "docker", "run", "--rm", "--network", "none",
            "--cpus", "2", "--memory", "4g",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
            "--tmpfs", "/tmp:rw,nosuid,nodev,mode=1777",
            "--mount", f"type=bind,src={tree_dir},dst=/workspace",
            "--workdir", "/workspace",
            "--env", "PYTHONDONTWRITEBYTECODE=1",
            image,
            "python", "-m", "pytest", "-q", "-p", "no:cacheprovider", "--basetemp=/tmp/pytest-evaluation",
            *target_test_files,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        return proc.returncode, (proc.stdout + "\n" + proc.stderr)[-1200:]

    # 1. Test on Base (candidate test patch applied, WITHOUT production fix)
    base_tree = work_dir / "eval_base_tree"
    if base_tree.exists():
        for p in sorted(base_tree.rglob("*"), reverse=True):
            if p.is_dir() and not p.is_symlink():
                os.chmod(p, 0o755)
        os.chmod(base_tree, 0o755)
        shutil.rmtree(base_tree)
    shutil.copytree(base_snapshot, base_tree, symlinks=True)
    os.chmod(base_tree, 0o755)
    for p in base_tree.rglob("*"):
        if p.is_dir() and not p.is_symlink():
            p.chmod(0o755)
        elif p.is_file() and not p.is_symlink():
            p.chmod(0o644)
    p_file = work_dir / "candidate.patch"
    p_file.write_text(candidate_test_patch, encoding="utf-8")
    ap_base = subprocess.run(["git", "apply", "--whitespace=nowarn", str(p_file)], cwd=base_tree, capture_output=True, text=True)
    if ap_base.returncode != 0:
        return {
            "has_nonempty_patch": True,
            "head_pass": False,
            "base_fail_head_pass": False,
            "detail": f"PATCH_APPLY_FAILED: {ap_base.stderr[:300]}",
        }
    rc_base, out_base = run_pytest_on_tree(base_tree)

    # 2. Test on Head (candidate test patch + real production patch applied)
    head_tree = work_dir / "eval_head_tree"
    if head_tree.exists():
        shutil.rmtree(head_tree)
    shutil.copytree(base_tree, head_tree, symlinks=True)

    # Reconstruct unified diff for production files from GitHub changed_files patches (preserve trailing space on blank diff lines!)
    prod_diff_chunks: list[str] = []
    for cf in prod_changed_files:
        fn = cf.get("filename", "")
        prev_fn = cf.get("previous_filename") or fn
        pt = cf.get("patch")
        st = cf.get("status", "modified")
        if not fn or not pt:
            continue
        pt_clean = pt.rstrip("\r\n")
        if st == "added":
            prod_diff_chunks.append(f"diff --git a/{fn} b/{fn}\nnew file mode 100644\n--- /dev/null\n+++ b/{fn}\n{pt_clean}\n")
        elif st == "removed":
            prod_diff_chunks.append(f"diff --git a/{fn} b/{fn}\ndeleted file mode 100644\n--- a/{fn}\n+++ /dev/null\n{pt_clean}\n")
        else:
            prod_diff_chunks.append(f"diff --git a/{prev_fn} b/{fn}\n--- a/{prev_fn}\n+++ b/{fn}\n{pt_clean}\n")

    is_test_only_pr = (len(prod_changed_files) == 0)
    if prod_diff_chunks:
        prod_patch_file = work_dir / "prod_head.patch"
        prod_patch_file.write_text("".join(prod_diff_chunks), encoding="utf-8")
        ap_head = subprocess.run(["git", "apply", "--whitespace=nowarn", "--recount", str(prod_patch_file)], cwd=head_tree, capture_output=True, text=True)
        if ap_head.returncode != 0:
            ap_head2 = subprocess.run(["patch", "-p1", "--batch", "--forward", "-i", str(prod_patch_file)], cwd=head_tree, capture_output=True, text=True)
            if ap_head2.returncode != 0:
                return {
                    "has_nonempty_patch": True,
                    "is_test_only_pr": is_test_only_pr,
                    "head_pass": False,
                    "base_fail_head_pass": False,
                    "detail": f"PROD_PATCH_APPLY_FAILED: {ap_head.stderr[:200]} | {ap_head2.stdout[:200]}",
                }
        rc_head, out_head = run_pytest_on_tree(head_tree)
    else:
        # TEST_ONLY_PR: production tree on Head is identical to Base
        rc_head, out_head = rc_base, out_base

    shutil.rmtree(base_tree, ignore_errors=True)
    shutil.rmtree(head_tree, ignore_errors=True)

    return {
        "has_nonempty_patch": True,
        "is_test_only_pr": is_test_only_pr,
        "base_pytest_rc": rc_base,
        "head_pytest_rc": rc_head,
        "head_pass": rc_head == 0,
        "base_fail_head_pass": (rc_base != 0 and rc_head == 0),
        "head_tail": out_head,
        "base_tail": out_base,
    }


def evaluate_e3_update_suite(*, data_root: Path, e3_root: Path) -> dict[str, Any]:
    """Run offline `--network none` pytest verification across all 12 Scrapy PRs x 3 groups (`v2_4`, `v3_full`, `v4_full`)."""
    plan = read_json(e3_root / "plan.json")
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)
    pr_ids = {int(t["pr_id"]) for t in plan["targets"]}
    prod_patches = _load_scrapy_prod_patches(pr_ids)

    def eval_single_target(t: dict[str, Any]) -> dict[str, Any]:
        rk = t["run_key"]
        grp = t["group"]
        tid = t["task_id"]
        u_dir = Path(t["task_dir"])
        patch_file = u_dir / "output/candidate.patch"
        patch_text = patch_file.read_text(encoding="utf-8") if patch_file.is_file() else ""
        gold_files = sorted({g.split("::", 1)[0] for g in host_labels[tid]["gold_testcases"]})
        cand_files = list(t["candidate_paths"])
        union_files = sorted(set(cand_files) | set(gold_files))

        modified_files: list[str] = []
        for ln in patch_text.splitlines():
            if ln.startswith("+++ b/"):
                modified_files.append(ln[6:].strip())
        in_scope = bool(modified_files) and set(modified_files).issubset(set(cand_files))
        touches_gold_file = bool(set(modified_files) & set(gold_files))
        p_cfs = prod_patches.get(int(t["pr_id"]), [])
        is_test_only = (len(p_cfs) == 0)

        eval_dir = u_dir / "pytest-eval"
        eval_dir.mkdir(parents=True, exist_ok=True)
        # Match official scrapy-sdd evaluator.py: run pytest on modified_files (`patch_paths`) mounted at `/workspace`
        pytest_targets = modified_files if modified_files else union_files
        res_union = evaluate_patch_in_scrapy_baseline_container(
            base_sha=t["base_sha"],
            base_snapshot=Path(t["base_snapshot_path"]),
            prod_changed_files=p_cfs,
            candidate_test_patch=patch_text,
            target_test_files=pytest_targets,
            work_dir=eval_dir,
        )
        strict_mixed_pass = bool(in_scope and res_union.get("base_fail_head_pass"))
        unified_pass = bool(
            (in_scope and touches_gold_file and res_union.get("head_pass"))
            if is_test_only
            else strict_mixed_pass
        )
        return {
            "run_key": rk,
            "task_id": tid,
            "split": t["split"],
            "group": grp,
            "pr_kind": "TEST_ONLY_PR" if is_test_only else "MIXED_CODE_AND_TEST_PR",
            "in_scope_patch": in_scope,
            "touches_gold_file": touches_gold_file,
            "modified_files": modified_files,
            "union_test_files": union_files,
            **res_union,
            "strict_sdd_pass_at_1": strict_mixed_pass,
            "unified_executable_pass_at_1": unified_pass,
        }

    all_eval_rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futs = [pool.submit(eval_single_target, t) for t in plan["targets"]]
        for f in as_completed(futs):
            all_eval_rows.append(f.result())

    by_group_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sorted(all_eval_rows, key=lambda x: (x["split"], x["task_id"])):
        by_group_rows[r["group"]].append(r)

    group_summaries: dict[str, Any] = {}
    for grp in ("v2_4", "v3_full", "v4_full"):
        rows = by_group_rows[grp]
        n = len(rows)
        mixed_rows = [r for r in rows if r["pr_kind"] == "MIXED_CODE_AND_TEST_PR"]
        test_only_rows = [r for r in rows if r["pr_kind"] == "TEST_ONLY_PR"]
        n_m = len(mixed_rows)
        n_to = len(test_only_rows)
        group_summaries[grp] = {
            "total_prs": n,
            "mixed_code_and_test_prs": n_m,
            "test_only_prs": n_to,
            "nonempty_in_scope_patches": sum(1 for r in rows if r["in_scope_patch"]),
            "head_pass_count": sum(1 for r in rows if r["in_scope_patch"] and r.get("head_pass")),
            "head_pass_rate": round(sum(1 for r in rows if r["in_scope_patch"] and r.get("head_pass")) / n, 4) if n else 0.0,
            "mixed_pr_base_fail_head_pass_count": sum(1 for r in mixed_rows if r["strict_sdd_pass_at_1"]),
            "mixed_pr_base_fail_head_pass_rate": round(sum(1 for r in mixed_rows if r["strict_sdd_pass_at_1"]) / n_m, 4) if n_m else 0.0,
            "test_only_pr_pass_count": sum(1 for r in test_only_rows if r["unified_executable_pass_at_1"]),
            "unified_executable_pass_at_1_count": sum(1 for r in rows if r["unified_executable_pass_at_1"]),
            "unified_executable_pass_at_1_rate": round(sum(1 for r in rows if r["unified_executable_pass_at_1"]) / n, 4) if n else 0.0,
        }

    out = {
        "schema": "v4-e3-downstream-pytest-evaluation-v1",
        "evaluated_at": now_utc(),
        "group_summaries": group_summaries,
        "runs": by_group_rows,
    }
    write_json(e3_root / "v4-e3-pytest-evaluation.json", out)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_diag = sub.add_parser("diagnose-train-offline")
    p_diag.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_diag.add_argument(
        "--output",
        type=Path,
        default=Path("/data2/wangzuohit/NLPU-experiments/v4-train-offline-diagnostic-20261208.json"),
    )

    p_bneg = sub.add_parser("build-true-negative-dataset")
    p_bneg.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_bneg.add_argument("--neg-data-root", type=Path, default=DEFAULT_NEG_DATA_ROOT)

    p_neg = sub.add_parser("evaluate-negative")
    p_neg.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_neg.add_argument("--output", type=Path, required=True)
    p_neg.add_argument("--blind-summary-only", action="store_true")

    p_pdev = sub.add_parser("prepare-dev")
    p_pdev.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_pdev.add_argument("--suite-root", type=Path, default=DEFAULT_V4_DEV_ROOT)
    p_pdev.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_rdev = sub.add_parser("run-dev")
    p_rdev.add_argument("--suite-root", type=Path, default=DEFAULT_V4_DEV_ROOT)
    p_rdev.add_argument("--authorize-live-models", action="store_true")
    p_rdev.add_argument("--max-parallel", type=int, default=6)

    p_edev = sub.add_parser("evaluate-dev")
    p_edev.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_edev.add_argument("--suite-root", type=Path, default=DEFAULT_V4_DEV_ROOT)

    p_pe12 = sub.add_parser("prepare-e1-e2")
    p_pe12.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_pe12.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E1_E2_ROOT)
    p_pe12.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_re12 = sub.add_parser("run-e1-e2")
    p_re12.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E1_E2_ROOT)
    p_re12.add_argument("--authorize-live-models", action="store_true")
    p_re12.add_argument("--max-parallel", type=int, default=6)

    p_ee12 = sub.add_parser("evaluate-e1-e2")
    p_ee12.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_ee12.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E1_E2_ROOT)

    p_pe3 = sub.add_parser("prepare-e3")
    p_pe3.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_pe3.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E3_ROOT)
    p_pe3.add_argument("--dev-v4-root", type=Path, default=DEFAULT_V4_DEV_ROOT)
    p_pe3.add_argument("--e1-v4-root", type=Path, default=DEFAULT_V4_E1_E2_ROOT)
    p_pe3.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_re3 = sub.add_parser("run-e3")
    p_re3.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E3_ROOT)
    p_re3.add_argument("--authorize-live-models", action="store_true")
    p_re3.add_argument("--max-parallel", type=int, default=4)

    p_ee3 = sub.add_parser("evaluate-e3")
    p_ee3.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_ee3.add_argument("--suite-root", type=Path, default=DEFAULT_V4_E3_ROOT)

    args = parser.parse_args()
    if args.action == "diagnose-train-offline":
        rep = run_train_offline_diagnostic(data_root=args.data_root, output_path=args.output)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "build-true-negative-dataset":
        rep = build_true_negative_dataset(pos_data_root=args.data_root, neg_data_root=args.neg_data_root)
        print(json.dumps({
            "schema_version": rep["schema_version"],
            "total_prs": rep["total_prs"],
            "split_counts": rep["split_counts"],
        }, ensure_ascii=False, indent=2))
        return 0
    if args.action == "evaluate-negative":
        rep = evaluate_negative_and_placement(
            data_root=args.data_root,
            output_dir=args.output,
            blind_summary_only=args.blind_summary_only,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "prepare-dev":
        rep = prepare_subrun_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            specs=V4_DEV_SUBRUN_SPECS,
            schema_name="v4-dev63-suite-v1",
            model_profile=args.model_profile,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "run-dev":
        rep = run_subrun_suite(suite_root=args.suite_root, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "evaluate-dev":
        rep = evaluate_dev_suite(data_root=args.data_root, suite_root=args.suite_root)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "prepare-e1-e2":
        rep = prepare_subrun_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            specs=V4_E1_E2_SUBRUN_SPECS,
            schema_name="v4-flagship-e1-e2-suite-v1",
            model_profile=args.model_profile,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "run-e1-e2":
        rep = run_subrun_suite(suite_root=args.suite_root, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "evaluate-e1-e2":
        rep = evaluate_e1_e2_suite(data_root=args.data_root, suite_root=args.suite_root)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "prepare-e3":
        rep = prepare_e3_update_suite(
            data_root=args.data_root,
            e3_root=args.suite_root,
            dev_v4_root=args.dev_v4_root,
            e1_v4_root=args.e1_v4_root,
            model_profile=args.model_profile,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "run-e3":
        rep = run_e3_update_suite(e3_root=args.suite_root, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    if args.action == "evaluate-e3":
        rep = evaluate_e3_update_suite(data_root=args.data_root, e3_root=args.suite_root)
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
