"""Deterministic, zero-API-cost 5-source experiment progress scanner for NLPU.

Scans:
1. Git worktrees (including autoresearch TSV ledgers, run.log, and recent git commits)
2. /data2/wangzuohit/NLPU-experiments/* (execution ledgers, lock files, host-eval JSON/MD)
3. /data2/wangzuohit/NLPU-data/experiment-artifacts/analysis/* (offline analysis & plans)
4. Main repository *plan*.md / experiment/*.md & context/_candidates/pending/*
5. Live running host experiment processes & containers (read-only `ps` / `docker ps`)
"""

from __future__ import annotations

import csv
import datetime as dt
import fnmatch
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .schema import slugify_id, utc_now_iso
from .storage import REPO_ROOT, TrackerStorage

DEFAULT_WORKTREES_ROOT = Path("/data2/wangzuohit/NLPU-worktrees")
DEFAULT_EXPERIMENTS_ROOT = Path("/data2/wangzuohit/NLPU-experiments")
DEFAULT_ANALYSIS_ROOT = Path("/data2/wangzuohit/NLPU-data/experiment-artifacts/analysis")
DEFAULT_PENDING_CANDIDATES_ROOT = REPO_ROOT / "context" / "_candidates" / "pending"

PROCESS_KEYWORDS_RE = re.compile(
    r"(sdd-experiment|multirepo_runner|v4[0-9_]*_suite|v5[0-9_]*_(runner|suite|loro|replay|ablation)|"
    r"autoresearch_(lab|topn)|candidate_policy\.py|topn_policy\.py|trace_batch\.py|mine_samples\.py)",
    re.IGNORECASE,
)


def _iso_from_mtime(mtime: float) -> str:
    return dt.datetime.fromtimestamp(mtime, dt.timezone.utc).replace(microsecond=0).isoformat()


def _age_badge(mtime: float, now_ts: float | None = None) -> str:
    now_val = now_ts if now_ts is not None else dt.datetime.now(dt.timezone.utc).timestamp()
    delta_sec = max(0.0, now_val - mtime)
    if delta_sec < 3600:
        return f"{max(1, int(delta_sec // 60))} 分钟前更新"
    if delta_sec < 86400:
        return f"{int(delta_sec // 3600)} 小时前更新"
    return f"{int(delta_sec // 86400)} 天前更新"


def infer_target_node_id(name_or_path: str, available_node_ids: set[str]) -> str:
    """Heuristically route a discovered directory/file to the best matching NLPU sub-goal."""
    low = name_or_path.lower()
    candidates: list[tuple[tuple[str, ...], str]] = [
        (("v54", "v532", "v5.3.2", "v5.4", "phase39", "phase37", "phase35", "phase34", "phase31", "autoresearch-lab", "autoresearch_lab", "s2opt", "htr"), "g5-3-v53-v54"),
        (("v53", "v5.3", "factorial"), "g5-3-v53-v54"),
        (("v52", "v5.2", "top-n", "topn", "autoresearch-topn", "autoresearch_topn", "c-0033", "t12", "t13", "pctm"), "g5-2-v52-contract"),
        (("v51", "v5-", "v5_", "t10", "t9", "t7"), "g5-1-v51-stage2"),
        (("v46", "v45", "v44", "v43", "v42", "v41", "v4-", "v4_", "blind93-native"), "g4-3-v4-multimodel"),
        (("m6-final", "dev33-v3", "s-star", "reverse-analysis", "train157", "v3"), "g4-2-v3-multirepo"),
        (("openspec-routed-v1", "openspec-routed-v2", "fv-phase0", "v2.4", "openspec_routed_v1"), "g4-1-v1-v24"),
        (("production-to-test",), "g3-1-prod-to-test"),
        (("b21", "b2-", "b2baseline", "ds-base", "baseline-remaining68", "external-baselines", "external-bench"), "g3-2-direct-b2-b21"),
        (("dynamic-d", "g-weight", "g-experiment", "g-materials", "static-ti", "bcef", "test-intention", "test_intention", "ti-"), "g2-2-test-intention"),
        (("bm25", "tfidf", "bge", "jina"), "g2-1-retrieval"),
        (("c-0032", "ten-repo", "ood3", "multi-repo", "new-repos", "four-repo", "seven-repo"), "g1-2-multirepo-tenrepo"),
    ]
    for keywords, target_id in candidates:
        if target_id in available_node_ids and any(k in low for k in keywords):
            return target_id
    for fallback in ("g5-3-v53-v54", "root-nlpu"):
        if fallback in available_node_ids:
            return fallback
    return next(iter(available_node_ids), "")


def _parse_tsv_summary(tsv_path: Path) -> dict[str, Any]:
    try:
        lines = [ln for ln in tsv_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return {}
    if len(lines) < 2:
        return {"rows": 0}
    reader = list(csv.DictReader(lines, delimiter="\t"))
    if not reader:
        return {"rows": 0}
    last = reader[-1]
    kept = [r for r in reader if r.get("status") == "keep"]
    highlight_row = kept[-1] if kept else last
    desc = (
        highlight_row.get("notes")
        or highlight_row.get("description")
        or last.get("notes")
        or last.get("description")
        or ""
    )
    tag = highlight_row.get("tag") or highlight_row.get("commit") or ""
    metric_bits = []
    for col in ("loro_macro_f1", "ideal_pp", "ds_fn_fp", "glm_fn_fp", "neg_clean_empty"):
        if highlight_row.get(col):
            metric_bits.append(f"{col}={highlight_row[col]}")
    return {
        "rows": len(reader),
        "kept_rows": len(kept),
        "latest_tag": tag,
        "metric_summary": ", ".join(metric_bits),
        "highlight": desc[:220],
    }


def _extract_markdown_digest(md_path: Path) -> tuple[str, str]:
    """Return (heading_title, first_substantive_paragraph)."""
    try:
        text = md_path.read_text(encoding="utf-8", errors="replace")[:16384]
    except OSError:
        return md_path.name, ""
    title = md_path.stem
    paragraph_lines: list[str] = []
    in_frontmatter = False
    for idx, raw_line in enumerate(text.splitlines()):
        line = raw_line.strip()
        if idx == 0 and line == "---":
            in_frontmatter = True
            continue
        if in_frontmatter:
            if line == "---":
                in_frontmatter = False
            continue
        if line.startswith("# ") and title == md_path.stem:
            title = line[2:].strip()
            continue
        if not line or line.startswith(("#", "|", "---", "<!--", "```", "<details", "</details", "<a ")):
            if paragraph_lines:
                break
            continue
        cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", line)
        paragraph_lines.append(cleaned)
        if sum(len(x) for x in paragraph_lines) > 240:
            break
    return title, " ".join(paragraph_lines)[:280]


def _extract_eval_json_summary(host_eval_dir: Path) -> dict[str, Any]:
    if not host_eval_dir.is_dir():
        return {}
    json_files = sorted(host_eval_dir.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    if not json_files:
        return {}
    latest = json_files[0]
    info: dict[str, Any] = {"eval_file": latest.name}
    try:
        if latest.stat().st_size <= 2 * 1024 * 1024:
            payload = json.loads(latest.read_text(encoding="utf-8", errors="replace"))
            if isinstance(payload, dict):
                if "schema" in payload:
                    info["schema"] = str(payload["schema"])
                if "live_model_calls_made" in payload:
                    info["live_model_calls_made"] = payload["live_model_calls_made"]
                if isinstance(payload.get("macro_positive"), dict) and payload["macro_positive"].get("f1") is not None:
                    f1 = float(payload["macro_positive"]["f1"])
                    info["macro_f1_pct"] = round(f1 * 100 if f1 <= 1.0 else f1, 2)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        pass
    return info


def scan_active_processes() -> list[dict[str, str]]:
    """Read-only inspection of running local experiment scripts and sdd-bench containers."""
    active: list[dict[str, str]] = []
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid,etimes,args"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        for line in proc.stdout.splitlines()[1:]:
            parts = line.strip().split(None, 2)
            if len(parts) < 3:
                continue
            pid, etimes, cmd = parts
            if "exp_tracker" in cmd or "grep" in cmd:
                continue
            if PROCESS_KEYWORDS_RE.search(cmd):
                active.append(
                    {
                        "kind": "process",
                        "id": f"pid-{pid}",
                        "elapsed_sec": etimes,
                        "command": cmd[:200],
                    }
                )
    except (OSError, subprocess.SubprocessError):
        pass

    try:
        dproc = subprocess.run(
            ["docker", "ps", "--format", "{{.ID}}\t{{.Image}}\t{{.Status}}\t{{.Names}}"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if dproc.returncode == 0:
            for line in dproc.stdout.splitlines():
                if not line.strip():
                    continue
                if any(tok in line.lower() for tok in ("sdd", "scrapy", "nlpu", "bench", "haproxy")):
                    cols = line.split("\t")
                    active.append(
                        {
                            "kind": "container",
                            "id": cols[0],
                            "elapsed_sec": cols[2] if len(cols) > 2 else "",
                            "command": f"{cols[3] if len(cols) > 3 else cols[0]} ({cols[1] if len(cols) > 1 else ''})",
                        }
                    )
    except (OSError, subprocess.SubprocessError):
        pass

    return active


def _is_ignored(name: str, full_path: str, ignored_patterns: list[str], ignored_paths: set[str]) -> bool:
    if full_path in ignored_paths:
        return True
    return any(fnmatch.fnmatch(name, pat) for pat in ignored_patterns)


def scan_latest_progress(
    storage: TrackerStorage,
    *,
    project_id: str = "nlpu-localization",
    worktrees_root: Path | None = DEFAULT_WORKTREES_ROOT,
    experiments_root: Path | None = DEFAULT_EXPERIMENTS_ROOT,
    analysis_root: Path | None = DEFAULT_ANALYSIS_ROOT,
    repo_root: Path | None = REPO_ROOT,
    pending_candidates_root: Path | None = DEFAULT_PENDING_CANDIDATES_ROOT,
    recent_days: int = 7,
    check_processes: bool = True,
) -> dict[str, Any]:
    """Scan all 5 sources, refresh linked in-tree experiments, and stage unlinked items into Inbox."""
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()
    now_iso = utc_now_iso()
    cutoff_ts = now_ts - recent_days * 86400

    project = storage.load_project(project_id)
    node_ids = {n["id"] for n in project["nodes"]}
    inbox = storage.load_inbox()
    ignored_patterns: list[str] = inbox.get("ignored_patterns") or []
    ignored_paths: set[str] = set(inbox.get("ignored_paths") or [])
    existing_inbox_by_path: dict[str, dict[str, Any]] = {
        str(item.get("source_path")): item for item in (inbox.get("items") or []) if isinstance(item, dict)
    }

    # Map registered artifact paths -> ExperimentCard
    linked_path_to_exps: list[tuple[Path, dict[str, Any]]] = []
    for exp in project["experiments"]:
        for art in exp.get("artifacts") or []:
            raw_p = str(art.get("path") or "").strip()
            if not raw_p:
                continue
            p = Path(raw_p) if Path(raw_p).is_absolute() else ((repo_root or REPO_ROOT) / raw_p)
            try:
                linked_path_to_exps.append((p.resolve(), exp))
            except OSError:
                continue

    def find_matching_exps(candidate_path: Path) -> list[dict[str, Any]]:
        resolved = candidate_path.resolve()
        matched: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for art_path, exp in linked_path_to_exps:
            if resolved == art_path or art_path in resolved.parents or resolved in art_path.parents:
                if exp["id"] not in seen_ids:
                    matched.append(exp)
                    seen_ids.add(exp["id"])
        return matched

    active_procs = scan_active_processes() if check_processes else []
    raw_discoveries: list[dict[str, Any]] = []

    # 1. Scan Git worktrees & autonomous research TSV ledgers
    if worktrees_root and worktrees_root.is_dir():
        for wt_dir in sorted(worktrees_root.iterdir()):
            if not wt_dir.is_dir() or _is_ignored(wt_dir.name, str(wt_dir), ignored_patterns, ignored_paths):
                continue
            tsv_files = list(wt_dir.glob("*/*.tsv"))
            latest_mtime = wt_dir.stat().st_mtime
            for f in tsv_files:
                latest_mtime = max(latest_mtime, f.stat().st_mtime)
            branch = ""
            head_sha = ""
            try:
                b_proc = subprocess.run(
                    ["git", "-C", str(wt_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                h_proc = subprocess.run(
                    ["git", "-C", str(wt_dir), "log", "-1", "--format=%h %s"],
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=False,
                )
                branch = b_proc.stdout.strip()
                head_sha = h_proc.stdout.strip()
            except (OSError, subprocess.SubprocessError):
                pass

            tsv_summaries = {f.name: _parse_tsv_summary(f) for f in sorted(tsv_files)}
            if not tsv_summaries and latest_mtime < cutoff_ts:
                continue

            badge_parts = [_age_badge(latest_mtime, now_ts)]
            summary_lines = []
            if branch:
                summary_lines.append(f"分支 `{branch}` ({head_sha})")
            for fname, tinfo in tsv_summaries.items():
                if tinfo.get("rows"):
                    badge_parts.append(f"{fname}: {tinfo['rows']} 行")
                    summary_lines.append(
                        f"{fname} 共 {tinfo['rows']} 条记录，代表结果 {tinfo.get('latest_tag', '')} "
                        f"[{tinfo.get('metric_summary', '')}]：{tinfo.get('highlight', '')}"
                    )

            prog_md = next(iter(wt_dir.glob("*/program.md")), None)
            prog_title, prog_digest = _extract_markdown_digest(prog_md) if prog_md else (wt_dir.name, "")
            raw_discoveries.append(
                {
                    "source_type": "worktree",
                    "title": f"[Worktree] {prog_title if prog_title != 'program' else wt_dir.name}",
                    "source_path": str(wt_dir.resolve()),
                    "mtime": latest_mtime,
                    "activity_badge": " · ".join(badge_parts),
                    "suggested_evidence_level": "offline_replay" if "autoresearch" in wt_dir.name else "sealed_run",
                    "extracted_summary": "；".join(summary_lines) or prog_digest or f"独立实验工作树 {wt_dir.name}",
                    "extracted_metrics": tsv_summaries,
                    "draft_five_elements": {
                        "problem": prog_digest or f"在独立工作树 {wt_dir.name} ({branch}) 开展专项实验探索。",
                        "experiment": f"工作树路径 {wt_dir}，最新提交：{head_sha or '未记录'}。",
                        "data_analyzed": "见工作树绑定配置与锁定准备脚本（如 prepare_locked.py）。",
                        "results": "；".join(summary_lines) or "详见工作树内日志与 TSV 账本。",
                        "relations_prose": "由一键扫描脚本从活跃 Git worktree 自动捕获。",
                    },
                }
            )

    # 2. Scan /data2/wangzuohit/NLPU-experiments/*
    if experiments_root and experiments_root.is_dir():
        for exp_dir in sorted(experiments_root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
            if not exp_dir.is_dir() or _is_ignored(exp_dir.name, str(exp_dir), ignored_patterns, ignored_paths):
                continue
            mtime = exp_dir.stat().st_mtime
            exec_dir = exp_dir / "execution"
            eval_dir = exp_dir / "host-eval"
            report_md = exp_dir / "REPORT.md"
            for sub in (exec_dir, eval_dir, report_md):
                if sub.exists():
                    mtime = max(mtime, sub.stat().st_mtime)

            matched_existing = find_matching_exps(exp_dir)
            if mtime < cutoff_ts and not matched_existing:
                continue

            runs_count = 0
            lock_files: list[str] = []
            jsonl_lines = 0
            if exec_dir.is_dir():
                runs_subdir = exec_dir / "runs"
                if runs_subdir.is_dir():
                    try:
                        runs_count = sum(1 for _ in runs_subdir.iterdir())
                    except OSError:
                        pass
                lock_files = [lf.name for lf in exec_dir.glob("*.lock")]
                for jf in exec_dir.glob("*.jsonl"):
                    if jf.stat().st_size <= 20 * 1024 * 1024:
                        try:
                            with jf.open("rb") as fh:
                                jsonl_lines = max(jsonl_lines, sum(1 for _ in fh))
                        except OSError:
                            pass

            eval_info = _extract_eval_json_summary(eval_dir)
            rep_title, rep_digest = _extract_markdown_digest(report_md) if report_md.is_file() else (exp_dir.name, "")
            has_live_proc = any(exp_dir.name in p["command"] for p in active_procs)

            badge_bits = [_age_badge(mtime, now_ts)]
            if has_live_proc:
                badge_bits.insert(0, "RUNNING 进程运行中")
            if jsonl_lines:
                badge_bits.append(f"账本 {jsonl_lines} 条")
            elif runs_count:
                badge_bits.append(f"runs {runs_count} 项")
            if eval_info.get("eval_file"):
                badge_bits.append(f"已评测 ({eval_info['eval_file']})")
            if eval_info.get("macro_f1_pct") is not None:
                badge_bits.append(f"Macro F1 {eval_info['macro_f1_pct']}%")

            ev_level = "sealed_run"
            if "offline" in exp_dir.name or "applicability" in exp_dir.name or eval_info.get("live_model_calls_made") == 0:
                ev_level = "offline_replay"
            elif "s-star" in exp_dir.name or "upperbound" in exp_dir.name:
                ev_level = "oracle_upper_bound"
            elif not exec_dir.exists() and not eval_dir.exists():
                ev_level = "prepared_only"

            summary_str = rep_digest or (
                f"实验目录 `{exp_dir.name}`："
                + (f"执行账本 {jsonl_lines or runs_count} 条；" if (jsonl_lines or runs_count) else "")
                + (f"宿主机评估产物 `{eval_info['eval_file']}`" if eval_info.get("eval_file") else "尚无 host-eval 汇总文件")
            )
            raw_discoveries.append(
                {
                    "source_type": "experiment_dir",
                    "title": rep_title if rep_title != exp_dir.name else f"[实验产物] {exp_dir.name}",
                    "source_path": str(exp_dir.resolve()),
                    "mtime": mtime,
                    "activity_badge": " · ".join(badge_bits),
                    "suggested_evidence_level": ev_level,
                    "extracted_summary": summary_str,
                    "extracted_metrics": {
                        "runs_count": runs_count,
                        "jsonl_lines": jsonl_lines,
                        "locks": lock_files,
                        **eval_info,
                    },
                    "draft_five_elements": {
                        "problem": f"针对 `{exp_dir.name}` 阶段的实验验证需求。",
                        "experiment": f"产物目录位于 `{exp_dir}`，证据等级初判为 `{ev_level}`。",
                        "data_analyzed": f"账本记录数：{jsonl_lines or runs_count or '待核查'}。",
                        "results": summary_str,
                        "relations_prose": "待在目标树中补充与前后基线实验的对照边。",
                    },
                }
            )

    # 3. Scan experiment-artifacts/analysis/*
    if analysis_root and analysis_root.is_dir():
        for ana_dir in sorted(analysis_root.iterdir(), key=lambda p: p.stat().st_mtime if p.exists() else 0, reverse=True):
            if not ana_dir.is_dir() or _is_ignored(ana_dir.name, str(ana_dir), ignored_patterns, ignored_paths):
                continue
            mtime = ana_dir.stat().st_mtime
            md_files = sorted(ana_dir.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            csv_files = list(ana_dir.rglob("*.csv"))
            json_files = list(ana_dir.rglob("*.json"))
            for f in md_files[:3]:
                mtime = max(mtime, f.stat().st_mtime)
            if mtime < cutoff_ts and not find_matching_exps(ana_dir):
                continue
            primary_md = md_files[0] if md_files else None
            title, digest = _extract_markdown_digest(primary_md) if primary_md else (ana_dir.name, "")
            raw_discoveries.append(
                {
                    "source_type": "analysis_dir",
                    "title": f"[专题分析] {title if title != (primary_md.stem if primary_md else '') else ana_dir.name}",
                    "source_path": str(ana_dir.resolve()),
                    "mtime": mtime,
                    "activity_badge": f"{_age_badge(mtime, now_ts)} · {len(md_files)} MD / {len(csv_files)} CSV / {len(json_files)} JSON",
                    "suggested_evidence_level": "offline_replay",
                    "extracted_summary": digest or f"离线分析目录 `{ana_dir.name}`（含 {[f.name for f in md_files[:3]]}）",
                    "extracted_metrics": {"md_count": len(md_files), "csv_count": len(csv_files)},
                    "draft_five_elements": {
                        "problem": digest or f"`{ana_dir.name}` 离线机制审计与统计分析。",
                        "experiment": f"包含文档：{', '.join(f.name for f in md_files[:4]) or '无 MD'}；数据表：{', '.join(f.name for f in csv_files[:4]) or '无 CSV'}。",
                        "data_analyzed": "复用已封存实验输出进行宿主机离线统计。",
                        "results": digest or "请点击预览本地报告或使用“一键拆解重写”自动提炼五要素。",
                        "relations_prose": "作为阶段设计的离线归因支撑材料。",
                    },
                }
            )

    # 4. Scan main repo *plan*.md & pending context candidates C-*
    if repo_root and repo_root.is_dir():
        for md_file in sorted(repo_root.glob("v5*.md")):
            mtime = md_file.stat().st_mtime
            title, digest = _extract_markdown_digest(md_file)
            raw_discoveries.append(
                {
                    "source_type": "plan_doc",
                    "title": f"[研究计划/复盘] {title}",
                    "source_path": str(md_file.resolve()),
                    "mtime": mtime,
                    "activity_badge": f"{_age_badge(mtime, now_ts)} · 主仓方案文档",
                    "suggested_evidence_level": "offline_replay",
                    "extracted_summary": digest,
                    "extracted_metrics": {},
                    "draft_five_elements": {
                        "problem": digest,
                        "experiment": f"研究评估与下一步实验设计文档 `{md_file.name}`。",
                        "data_analyzed": "见文档内样本与分母表。",
                        "results": digest,
                        "relations_prose": "承上启下的阶段复核与实验计划。",
                    },
                }
            )

    if pending_candidates_root and pending_candidates_root.is_dir():
        for cand_dir in sorted(pending_candidates_root.glob("C-*")):
            readme = cand_dir / "README.md"
            if not readme.is_file():
                continue
            mtime = readme.stat().st_mtime
            title, digest = _extract_markdown_digest(readme)
            raw_discoveries.append(
                {
                    "source_type": "context_candidate",
                    "title": f"[待审 Context {cand_dir.name}] {title}",
                    "source_path": str(readme.resolve()),
                    "mtime": mtime,
                    "activity_badge": f"{_age_badge(mtime, now_ts)} · context 待审提案",
                    "suggested_evidence_level": "offline_replay",
                    "extracted_summary": digest,
                    "extracted_metrics": {"candidate_id": cand_dir.name},
                    "draft_five_elements": {
                        "problem": digest,
                        "experiment": f"待审知识库候选 `{cand_dir.name}`（尚未并入正式 context/）。",
                        "data_analyzed": "见候选申请页来源表与 SHA-256 证据。",
                        "results": digest,
                        "relations_prose": "连接近期代码/实验进展与 context 知识树。",
                    },
                }
            )

    # Reconcile discoveries against in-tree ExperimentCards vs Inbox
    updated_exp_ids: list[str] = []
    new_inbox_items: list[dict[str, Any]] = []

    for disc in sorted(raw_discoveries, key=lambda d: d["mtime"], reverse=True):
        src_path = Path(disc["source_path"])
        matched_exps = find_matching_exps(src_path)
        iso_mtime = _iso_from_mtime(disc["mtime"])

        if matched_exps:
            for exp in matched_exps:
                prev_meta = exp.get("live_scan_meta") or {}
                exp["live_scan_meta"] = {
                    "last_scanned_at": now_iso,
                    "latest_source_path": disc["source_path"],
                    "latest_mtime": iso_mtime,
                    "activity_badge": disc["activity_badge"],
                    "latest_highlight": disc["extracted_summary"][:240],
                    "has_active_process": "RUNNING" in disc["activity_badge"],
                }
                if "RUNNING" in disc["activity_badge"] and exp.get("status") != "running":
                    exp["live_scan_meta"]["process_running"] = True
                elif prev_meta.get("process_running"):
                    exp["live_scan_meta"]["process_running"] = False
                if exp["id"] not in updated_exp_ids:
                    updated_exp_ids.append(exp["id"])
            continue

        prev_item = existing_inbox_by_path.get(disc["source_path"])
        status = "pending"
        has_newer = False
        if prev_item:
            prev_status = str(prev_item.get("status") or "pending")
            if prev_status == "ignored":
                status = "ignored"
            elif prev_status == "adopted":
                if iso_mtime > str(prev_item.get("last_modified") or ""):
                    status = "pending"
                    has_newer = True
                else:
                    status = "adopted"

        item_id = (prev_item or {}).get("id") or slugify_id("inbox", Path(disc["source_path"]).name)
        new_inbox_items.append(
            {
                "id": item_id,
                "source_type": disc["source_type"],
                "title": disc["title"],
                "source_path": disc["source_path"],
                "detected_at": (prev_item or {}).get("detected_at") or now_iso,
                "last_modified": iso_mtime,
                "activity_badge": disc["activity_badge"] + (" · 有新更新" if has_newer else ""),
                "suggested_node_id": infer_target_node_id(disc["source_path"] + " " + disc["title"], node_ids),
                "suggested_evidence_level": disc["suggested_evidence_level"],
                "extracted_summary": disc["extracted_summary"],
                "extracted_metrics": disc["extracted_metrics"],
                "draft_five_elements": disc["draft_five_elements"],
                "status": status,
            }
        )

    if updated_exp_ids:
        storage.save_project(project, reason="live-scan-sync", strict=False)

    updated_inbox = {
        "last_scanned_at": now_iso,
        "ignored_patterns": ignored_patterns,
        "ignored_paths": sorted(ignored_paths),
        "active_processes": active_procs,
        "items": new_inbox_items,
    }
    storage.save_inbox(updated_inbox)

    pending_items = [i for i in new_inbox_items if i["status"] == "pending"]
    return {
        "scanned_at": now_iso,
        "project_id": project_id,
        "active_process_count": len(active_procs),
        "active_processes": active_procs,
        "updated_in_tree_count": len(updated_exp_ids),
        "updated_experiment_ids": updated_exp_ids,
        "pending_inbox_count": len(pending_items),
        "pending_items": pending_items,
        "total_discovered": len(raw_discoveries),
    }


def _build_experiment_from_inbox_item(
    found: dict[str, Any],
    *,
    project: dict[str, Any],
    node_ids: set[str],
    existing_ids: set[str],
    target_node_id: str | None = None,
    override_title: str | None = None,
    override_code: str | None = None,
) -> dict[str, Any]:
    chosen_node = target_node_id or found.get("suggested_node_id") or ""
    if chosen_node not in node_ids:
        chosen_node = project["nodes"][0]["id"]

    src_name = Path(found["source_path"]).stem
    exp_code = override_code or src_name[:28]
    exp_id = slugify_id("exp", src_name)
    suffix = 2
    base_exp_id = exp_id
    while exp_id in existing_ids:
        exp_id = f"{base_exp_id}-{suffix}"
        suffix += 1
    existing_ids.add(exp_id)

    draft = found.get("draft_five_elements") or {}
    kind_map = {
        "worktree": "worktree",
        "experiment_dir": "experiment_dir",
        "analysis_dir": "experiment_dir",
        "plan_doc": "doc",
        "context_candidate": "doc",
    }
    return {
        "id": exp_id,
        "node_id": chosen_node,
        "order": len([e for e in project["experiments"] if e["node_id"] == chosen_node]),
        "code": exp_code,
        "title": (override_title or found["title"]).strip(),
        "date": str(found.get("last_modified") or utc_now_iso())[:10],
        "status": "running" if "RUNNING" in str(found.get("activity_badge")) else "completed",
        "evidence_level": found.get("suggested_evidence_level") or "offline_replay",
        "models": [],
        "problem": {"raw": draft.get("problem", ""), "plain": ""},
        "experiment": {"raw": draft.get("experiment", ""), "plain": ""},
        "data_analyzed": {"raw": draft.get("data_analyzed", ""), "plain": ""},
        "results": {"raw": draft.get("results", ""), "plain": ""},
        "relations_prose": {"raw": draft.get("relations_prose", ""), "plain": ""},
        "metrics": {
            "dataset_split": "待核对切片分母",
            "denominator_key": "unspecified",
            "positive_macro_f1": (found.get("extracted_metrics") or {}).get("macro_f1_pct"),
        },
        "relations": [],
        "rq_bindings": [],
        "artifacts": [
            {
                "label": Path(found["source_path"]).name,
                "path": found["source_path"],
                "kind": kind_map.get(found.get("source_type", ""), "doc"),
            }
        ],
        "live_scan_meta": {
            "last_scanned_at": utc_now_iso(),
            "latest_source_path": found["source_path"],
            "latest_mtime": found.get("last_modified"),
            "activity_badge": found.get("activity_badge"),
            "latest_highlight": found.get("extracted_summary", "")[:240],
        },
    }


def adopt_inbox_item(
    storage: TrackerStorage,
    *,
    project_id: str,
    inbox_item_id: str,
    target_node_id: str | None = None,
    override_title: str | None = None,
    override_code: str | None = None,
) -> dict[str, Any]:
    """Promote a single pending DiscoveredInboxItem into a formal ExperimentCard on the Goal Tree."""
    inbox = storage.load_inbox()
    project = storage.load_project(project_id)
    node_ids = {n["id"] for n in project["nodes"]}

    found = next((item for item in inbox["items"] if item.get("id") == inbox_item_id), None)
    if not found:
        raise KeyError(f"未找到收件箱条目: {inbox_item_id}")

    existing_ids = {e["id"] for e in project["experiments"]}
    new_exp = _build_experiment_from_inbox_item(
        found,
        project=project,
        node_ids=node_ids,
        existing_ids=existing_ids,
        target_node_id=target_node_id,
        override_title=override_title,
        override_code=override_code,
    )
    project["experiments"].append(new_exp)
    saved_project = storage.save_project(project, reason=f"adopt-{inbox_item_id}")

    found["status"] = "adopted"
    storage.save_inbox(inbox)
    return next(e for e in saved_project["experiments"] if e["id"] == new_exp["id"])


def adopt_inbox_items_batch(
    storage: TrackerStorage,
    *,
    project_id: str,
    items_spec: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Atomically promote multiple (or all pending) DiscoveredInboxItems into the Goal Tree in one save."""
    inbox = storage.load_inbox()
    project = storage.load_project(project_id)
    node_ids = {n["id"] for n in project["nodes"]}
    existing_ids = {e["id"] for e in project["experiments"]}
    inbox_by_id = {str(item.get("id")): item for item in inbox["items"] if item.get("id")}

    if items_spec is None:
        specs = [
            {"inbox_item_id": item["id"], "target_node_id": item.get("suggested_node_id")}
            for item in inbox["items"]
            if item.get("status") == "pending" and item.get("id")
        ]
    else:
        specs = [s for s in items_spec if isinstance(s, dict) and str(s.get("inbox_item_id") or "").strip()]

    created_ids: list[str] = []
    skipped_ids: list[str] = []

    for spec in specs:
        iid = str(spec["inbox_item_id"]).strip()
        found = inbox_by_id.get(iid)
        if not found or found.get("status") == "adopted":
            skipped_ids.append(iid)
            continue
        new_exp = _build_experiment_from_inbox_item(
            found,
            project=project,
            node_ids=node_ids,
            existing_ids=existing_ids,
            target_node_id=spec.get("target_node_id"),
            override_title=spec.get("override_title"),
            override_code=spec.get("override_code"),
        )
        project["experiments"].append(new_exp)
        found["status"] = "adopted"
        created_ids.append(new_exp["id"])

    if not created_ids:
        return {"adopted_count": 0, "experiments": [], "skipped_ids": skipped_ids}

    saved_project = storage.save_project(project, reason=f"adopt-batch-{len(created_ids)}")
    storage.save_inbox(inbox)
    created_set = set(created_ids)
    created_cards = [e for e in saved_project["experiments"] if e["id"] in created_set]
    return {
        "adopted_count": len(created_cards),
        "experiments": created_cards,
        "skipped_ids": skipped_ids,
    }


def ignore_inbox_item(storage: TrackerStorage, *, inbox_item_id: str) -> dict[str, Any]:
    inbox = storage.load_inbox()
    for item in inbox["items"]:
        if item.get("id") == inbox_item_id:
            item["status"] = "ignored"
            if item.get("source_path") and item["source_path"] not in inbox["ignored_paths"]:
                inbox["ignored_paths"].append(item["source_path"])
            storage.save_inbox(inbox)
            return item
    raise KeyError(f"未找到收件箱条目: {inbox_item_id}")


def ignore_inbox_items_batch(storage: TrackerStorage, *, inbox_item_ids: list[str]) -> dict[str, Any]:
    inbox = storage.load_inbox()
    target_set = {str(x).strip() for x in inbox_item_ids if str(x).strip()}
    ignored_count = 0
    for item in inbox["items"]:
        if item.get("id") in target_set and item.get("status") != "ignored":
            item["status"] = "ignored"
            if item.get("source_path") and item["source_path"] not in inbox["ignored_paths"]:
                inbox["ignored_paths"].append(item["source_path"])
            ignored_count += 1
    if ignored_count:
        storage.save_inbox(inbox)
    return {"ignored_count": ignored_count}


def format_scan_report(result: dict[str, Any]) -> str:
    """Format a clean human-readable CLI summary of the scan result."""
    lines = [
        f"=== NLPU 最新实验进展一键扫描简报 ({result['scanned_at']}) ===",
        f"• 活跃实验进程/容器: {result['active_process_count']} 个",
        f"• 已入树实验自动刷新: {result['updated_in_tree_count']} 项",
        f"• 待归档新发现收件箱: {result['pending_inbox_count']} 项",
    ]
    if result["active_processes"]:
        lines.append("\n[正在运行的进程 / 容器]")
        for proc in result["active_processes"]:
            lines.append(f"  - [{proc['kind']}] {proc['id']} ({proc['elapsed_sec']}): {proc['command']}")
    if result["pending_items"]:
        lines.append("\n[待归档新进展收件箱 Top 12]")
        for item in result["pending_items"][:12]:
            lines.append(
                f"  - ({item['source_type']}) {item['title']} | {item['activity_badge']}\n"
                f"    推荐挂载: {item['suggested_node_id']} | 路径: {item['source_path']}\n"
                f"    摘要: {item['extracted_summary'][:140]}"
            )
    return "\n".join(lines)
