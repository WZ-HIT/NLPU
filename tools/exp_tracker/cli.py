"""Command-line interface for human researchers and experiment Agents."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sys
from typing import Sequence

from .rewriter import rewrite_experiment_card
from .scanner import adopt_inbox_items_batch, format_scan_report, scan_latest_progress
from .schema import (
    EVIDENCE_LEVELS,
    EXP_STATUSES,
    GOAL_STATUSES,
    RQ_STATUSES,
    normalize_experiment,
    normalize_node,
    normalize_rq,
    validate_project,
)
from .seed_data import ensure_seeded
from .server import export_project_standalone_html, run_server
from .storage import REPO_ROOT, TrackerStorage


def ensure_workspace_symlink(storage: TrackerStorage) -> None:
    """Maintain a convenient gitignored symlink `exp-tracker-data` in repo root when storing on /data2."""
    link_path = REPO_ROOT / "exp-tracker-data"
    try:
        if link_path.is_symlink() or not link_path.exists():
            if link_path.is_symlink() and link_path.resolve() == storage.root.resolve():
                return
            if link_path.is_symlink():
                link_path.unlink()
            if storage.root.resolve() != link_path.resolve():
                link_path.symlink_to(storage.root)
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.exp_tracker",
        description="NLPU 实验目标树、RQ 追踪、最新进展一键扫描与大白话重写工具",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=None,
        help="实验库 JSON 存储目录（默认 /data2/wangzuohit/NLPU-data/exp-tracker）",
    )
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="启动本地 Google 风格 Web 控制台（默认命令）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)

    p_scan = sub.add_parser("scan", help="一键扫描全域五源最新实验进展（零 API 消耗）")
    p_scan.add_argument("--project", default="nlpu-localization")
    p_scan.add_argument("--recent-days", type=int, default=7)
    p_scan.add_argument("--adopt-all", action="store_true", help="将扫描出的全部待归档新进展按推荐节点一键批量挂入目标树")
    p_scan.add_argument("--json", action="store_true", help="输出机器可读 JSON")

    p_seed = sub.add_parser("seed", help="初始化（或重置）预置的 NLPU 与 Agent Verifier 目标树及词典")
    p_seed.add_argument("--overwrite", action="store_true", help="强制重置为预置里程碑数据（原文件自动快照备份）")

    p_val = sub.add_parser("validate", help="离线校验全部课题树、RQ 与跨实验关系边的引用完整性")

    p_exp_html = sub.add_parser("export-html", help="导出零依赖单文件离线交互 HTML")
    p_exp_html.add_argument("--project", default="nlpu-localization")
    p_exp_html.add_argument("--out", type=Path, required=True)

    p_node = sub.add_parser("add-node", help="供 Agent 或命令行新增/更新分目标节点")
    p_node.add_argument("--project", default="nlpu-localization")
    p_node.add_argument("--id", default="")
    p_node.add_argument("--parent", required=True, help="父节点 ID（如 g5-stage2-fv）")
    p_node.add_argument("--code", required=True, help="节点短编号（如 G5.4）")
    p_node.add_argument("--title", required=True)
    p_node.add_argument("--status", choices=tuple(GOAL_STATUSES.keys()), default="active")
    p_node.add_argument("--hypothesis", default="")
    p_node.add_argument("--headline-metric", default="")
    p_node.add_argument("--summary", default="")

    p_rq = sub.add_parser("add-rq", help="新增或更新节点研究问题 (RQ)")
    p_rq.add_argument("--project", default="nlpu-localization")
    p_rq.add_argument("--node", required=True)
    p_rq.add_argument("--id", default="")
    p_rq.add_argument("--code", required=True)
    p_rq.add_argument("--question", required=True)
    p_rq.add_argument("--criteria", default="")
    p_rq.add_argument("--status", choices=tuple(RQ_STATUSES.keys()), default="unanswered")
    p_rq.add_argument("--conclusion", default="")
    p_rq.add_argument("--decision-impact", default="")

    p_add_exp = sub.add_parser("add-exp", help="供跑完实验的 Agent 一条命令登记结构化实验卡片")
    p_add_exp.add_argument("--project", default="nlpu-localization")
    p_add_exp.add_argument("--id", default="")
    p_add_exp.add_argument("--node", required=True, help="挂载分目标节点 ID")
    p_add_exp.add_argument("--code", required=True, help="实验短代号")
    p_add_exp.add_argument("--title", required=True)
    p_add_exp.add_argument("--date", default=dt.date.today().isoformat())
    p_add_exp.add_argument("--status", choices=tuple(EXP_STATUSES.keys()), default="completed")
    p_add_exp.add_argument("--evidence-level", choices=tuple(EVIDENCE_LEVELS.keys()), default="sealed_run")
    p_add_exp.add_argument("--split", default="待补充数据集切片")
    p_add_exp.add_argument("--denom-key", default="unspecified")
    p_add_exp.add_argument("--f1", type=float, default=None)
    p_add_exp.add_argument("--neg-empty", default="—")
    p_add_exp.add_argument("--neg-fp", type=int, default=None)
    p_add_exp.add_argument("--cost", default="—")
    p_add_exp.add_argument("--sig", default="—")
    p_add_exp.add_argument("--problem", required=True, help="① 遇到了什么问题")
    p_add_exp.add_argument("--experiment", required=True, help="② 进行了什么实验")
    p_add_exp.add_argument("--data", required=True, help="③ 分析了什么数据")
    p_add_exp.add_argument("--results", required=True, help="④ 实验结果怎么样")
    p_add_exp.add_argument("--relations-prose", default="", help="⑤ 和其他实验关系怎么样")
    p_add_exp.add_argument("--relates-to", action="append", default=[], help="关联边格式: target_exp_id:relation_type:note")
    p_add_exp.add_argument("--artifact", action="append", default=[], help="关联产物格式: label=path 或直接传 path")

    p_rw = sub.add_parser("rewrite", help="手动触发单张实验卡的大白话重写（调用一次配置的 API）")
    p_rw.add_argument("--project", default="nlpu-localization")
    p_rw.add_argument("--exp", required=True, help="实验卡 ID")
    p_rw.add_argument("--provider", default=None)
    p_rw.add_argument("--instruction", default="")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    storage = TrackerStorage(args.data_dir)
    ensure_seeded(storage)
    if args.data_dir is None:
        ensure_workspace_symlink(storage)

    cmd = args.command or "serve"

    if cmd == "serve":
        run_server(storage, host=getattr(args, "host", "127.0.0.1"), port=getattr(args, "port", 8765))
        return 0

    if cmd == "seed":
        info = ensure_seeded(storage, overwrite=args.overwrite)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    if cmd == "scan":
        res = scan_latest_progress(
            storage,
            project_id=args.project,
            recent_days=args.recent_days,
        )
        if args.adopt_all and res.get("pending_inbox_count", 0) > 0:
            batch_res = adopt_inbox_items_batch(storage, project_id=args.project, items_spec=None)
            res["batch_adopted"] = batch_res["adopted_count"]
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(format_scan_report(res))
            if res.get("batch_adopted"):
                print(f"\n[一键批量入树] 已将 {res['batch_adopted']} 项待归档新进展全部采纳挂入目标树。")
        return 0

    if cmd == "validate":
        summaries = storage.list_projects()
        any_error = False
        for s in summaries:
            pid = s["project_id"]
            proj = storage.load_project(pid)
            errs = validate_project(proj)
            if errs:
                any_error = True
                print(f"[FAIL] {pid}:")
                for e in errs:
                    print(f"  - {e}")
            else:
                print(f"[PASS] {pid}: {len(proj['nodes'])} nodes, {len(proj['experiments'])} experiments")
        return 1 if any_error else 0

    if cmd == "export-html":
        html = export_project_standalone_html(storage, args.project)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(html, encoding="utf-8")
        print(f"已导出单文件离线 HTML: {args.out} ({len(html)} chars)")
        return 0

    if cmd == "add-node":
        proj = storage.load_project(args.project)
        node_obj = normalize_node(
            {
                "id": args.id,
                "parent_id": args.parent,
                "code": args.code,
                "title": args.title,
                "status": args.status,
                "hypothesis": args.hypothesis,
                "headline_metric": args.headline_metric,
                "summary": {"raw": args.summary, "plain": ""},
            },
            default_order=len(proj["nodes"]),
        )
        idx = next((i for i, n in enumerate(proj["nodes"]) if n["id"] == node_obj["id"]), None)
        if idx is not None:
            proj["nodes"][idx] = node_obj
        else:
            proj["nodes"].append(node_obj)
        storage.save_project(proj, reason=f"cli-node-{node_obj['id']}")
        print(f"已保存节点: {node_obj['id']} ({node_obj['code']} {node_obj['title']})")
        return 0

    if cmd == "add-rq":
        proj = storage.load_project(args.project)
        node = next((n for n in proj["nodes"] if n["id"] == args.node), None)
        if not node:
            print(f"错误: 未找到节点 {args.node}", file=sys.stderr)
            return 1
        rq_obj = normalize_rq(
            {
                "id": args.id,
                "node_id": args.node,
                "code": args.code,
                "question": args.question,
                "criteria": args.criteria,
                "status": args.status,
                "conclusion": args.conclusion,
                "decision_impact": args.decision_impact,
            },
            default_node_id=args.node,
        )
        idx = next((i for i, r in enumerate(node["rqs"]) if r["id"] == rq_obj["id"]), None)
        if idx is not None:
            node["rqs"][idx] = rq_obj
        else:
            node["rqs"].append(rq_obj)
        storage.save_project(proj, reason=f"cli-rq-{rq_obj['id']}")
        print(f"已保存 RQ: {rq_obj['id']} ({rq_obj['code']})")
        return 0

    if cmd == "add-exp":
        proj = storage.load_project(args.project)
        relations = []
        for r_spec in args.relates_to:
            parts = r_spec.split(":", 2)
            relations.append(
                {
                    "target_exp_id": parts[0],
                    "relation_type": parts[1] if len(parts) > 1 else "evolves_from",
                    "note": parts[2] if len(parts) > 2 else "",
                }
            )
        artifacts = []
        for a_spec in args.artifact:
            if "=" in a_spec:
                lbl, pth = a_spec.split("=", 1)
            else:
                pth = a_spec
                lbl = Path(a_spec).name
            artifacts.append({"label": lbl, "path": pth, "kind": "doc"})

        exp_obj = normalize_experiment(
            {
                "id": args.id,
                "node_id": args.node,
                "code": args.code,
                "title": args.title,
                "date": args.date,
                "status": args.status,
                "evidence_level": args.evidence_level,
                "problem": {"raw": args.problem},
                "experiment": {"raw": args.experiment},
                "data_analyzed": {"raw": args.data},
                "results": {"raw": args.results},
                "relations_prose": {"raw": args.relations_prose},
                "metrics": {
                    "dataset_split": args.split,
                    "denominator_key": args.denom_key,
                    "positive_macro_f1": args.f1,
                    "negative_clean_empty": args.neg_empty,
                    "negative_fp_methods": args.neg_fp,
                    "cost_or_wakeups": args.cost,
                    "stat_significance": args.sig,
                },
                "relations": relations,
                "artifacts": artifacts,
            },
            default_order=len(proj["experiments"]),
        )
        idx = next((i for i, e in enumerate(proj["experiments"]) if e["id"] == exp_obj["id"]), None)
        if idx is not None:
            proj["experiments"][idx] = exp_obj
        else:
            proj["experiments"].append(exp_obj)
        storage.save_project(proj, reason=f"cli-exp-{exp_obj['id']}")
        print(f"已保存实验卡: {exp_obj['id']} ({exp_obj['code']} · {exp_obj['title']})")
        return 0

    if cmd == "rewrite":
        updated = rewrite_experiment_card(
            storage,
            project_id=args.project,
            exp_id=args.exp,
            provider_key=args.provider,
            custom_instruction=args.instruction,
        )
        print(f"已完成大白话重写: {updated['id']} ({updated['code']})")
        return 0

    parser.print_help()
    return 1
