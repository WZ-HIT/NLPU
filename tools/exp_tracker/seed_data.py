"""Seed loader for the Experiment Goal-Tree Tracker.

To prevent unpublished host-evaluation conclusions and private `context/` research notes
from being committed into the public/org code repositories, full historical backfill data
is stored under `/data2/wangzuohit/NLPU-data/exp-tracker/seed-bundle.json`. When running
in a clean environment or temporary test directory without the `/data2` seed bundle,
a minimal schema-valid starter tree is created.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .storage import DEFAULT_DATA_DIR, TrackerStorage

FALLBACK_GLOSSARY: list[dict[str, str]] = [
    {"term": "P0 / Native", "category": "基线与阶段", "plain_meaning": "第一阶段直接产出的冻结初稿预测结果，作为后续复查阶段的比较基准。"},
    {"term": "SDD", "category": "方法框架", "plain_meaning": "Specification-Driven Development（规格驱动开发），先形成结构化规格与核查清单再产出定位结果。"},
    {"term": "TI (Test Intention)", "category": "测试表示", "plain_meaning": "面向既有测试函数的离线静态语法与语义摘要索引。"},
    {"term": "DETECT_SEALED", "category": "评测口径", "plain_meaning": "隔离环境内正式完成交付并生成校验哈希封存的运行终态。"},
    {"term": "LORO", "category": "统计协议", "plain_meaning": "Leave-One-Repository-Out（留一仓库交叉验证），用于检验跨仓库泛化性。"},
]


def build_fallback_starter_project() -> dict[str, Any]:
    """Minimal schema-valid project skeleton when `/data2` seed bundle is unavailable."""
    return {
        "project_id": "nlpu-localization",
        "title": "实验目标树与分目标进展追踪",
        "subtitle": "树状目标分解 · RQ 解答矩阵 · 五要素双版本记录",
        "nodes": [
            {
                "id": "root-nlpu",
                "parent_id": None,
                "order": 0,
                "code": "G0",
                "title": "总研究目标：开发任务驱动的测试方法级定位",
                "status": "active",
                "hypothesis": "围绕总目标拆解分目标与研究问题（RQ），结构化追踪各阶段实验设计、数据集、结果指标与跨实验演进关系。",
                "headline_metric": "点击节点查看或录入分目标实验进展",
                "summary": {
                    "raw": "初始研究目标根节点。",
                    "plain": "这是总目标根节点，可通过 Web 界面、CLI 或一键扫描脚本归档下属分目标与实验记录。",
                },
                "rqs": [
                    {
                        "id": "rq-root-1",
                        "code": "RQ1",
                        "question": "核心基线与候选增强方案在相同评测分母下的净收益与代价是什么？",
                        "criteria": "同任务范围与预算下对齐正例定位指标、负例误报与运行开销。",
                        "status": "partial",
                        "conclusion": "按分目标实验卡片持续汇总更新。",
                        "decision_impact": "指导下一阶段实验优先级。",
                    }
                ],
                "tags": ["总目标"],
            },
            {
                "id": "g1-benchmark",
                "parent_id": "root-nlpu",
                "order": 1,
                "code": "G1",
                "title": "数据基准与防泄漏评测协议",
                "status": "infra",
                "hypothesis": "固定任务输入边界、容器隔离规则与方法级计分口径。",
                "headline_metric": "基准与隔离基建",
                "summary": {"raw": "数据集与评测协议分目标。", "plain": "管理样本切分、沙箱隔离与计分标准。"},
                "rqs": [
                    {
                        "id": "rq-g1-starter",
                        "code": "G1-RQ1",
                        "question": "如何确保评测样本切分与运行沙箱不发生隐藏标签或异版源码泄漏？",
                        "criteria": "容器隔离自检与方法级身份封存校验全部通过。",
                        "status": "answered",
                        "conclusion": "统一采用只读工作区与封存哈希校验。",
                        "decision_impact": "作为后续所有实验组的共同准入条件。",
                    }
                ],
                "tags": ["基建"],
            },
            {
                "id": "g5-3-v53-v54",
                "parent_id": "root-nlpu",
                "order": 2,
                "code": "G2",
                "title": "核心定位方法与选择性验证演进",
                "status": "active",
                "hypothesis": "探索检索、规格路由与按需复查策略的有效边界。",
                "headline_metric": "主线实验分支",
                "summary": {"raw": "方法迭代与消融对照分目标。", "plain": "挂载主线方法迭代、对照消融与离线复盘实验。"},
                "rqs": [
                    {
                        "id": "rq-g2-starter",
                        "code": "G2-RQ1",
                        "question": "按需选择性复查能否在不损伤正确初稿和负例的前提下提升整体准确率？",
                        "criteria": "同时报告正例宏 F1、负例正确留空率与运行成本。",
                        "status": "partial",
                        "conclusion": "按分目标下属实验持续评估更新。",
                        "decision_impact": "决定线上默认路由与门控阈值。",
                    }
                ],
                "tags": ["主线探索"],
            },
        ],
        "experiments": [
            {
                "id": "exp-starter-baseline",
                "node_id": "g1-benchmark",
                "order": 1,
                "code": "Baseline-Init",
                "title": "初始基线示例记录",
                "date": "2026-10-26",
                "status": "completed",
                "evidence_level": "prepared_only",
                "models": [],
                "problem": {"raw": "建立统一的方法级测试定位评测入口。", "plain": "统一评测标准，确保后续实验可在同一标尺下对比。"},
                "experiment": {"raw": "初始化评测协议与基线目录。", "plain": "完成评测协议与目录结构初始化。"},
                "data_analyzed": {"raw": "基准任务集。", "plain": "标准基准切片。"},
                "results": {"raw": "基线协议验收通过。", "plain": "验收通过，可供后续实验关联对照。"},
                "relations_prose": {"raw": "后续实验的基础参照节点。", "plain": "作为后续所有改进实验的起点参照。"},
                "metrics": {
                    "dataset_split": "基准切片",
                    "denominator_key": "baseline-split",
                    "sealed_completion": "PASS",
                },
                "relations": [],
                "rq_bindings": [
                    {"rq_id": "rq-root-1", "stance": "supports", "evidence": "提供统一计分与对照基线。"}
                ],
                "artifacts": [],
            }
        ],
    }


def _load_local_seed_bundle(storage: TrackerStorage, *, allow_global_bundle: bool) -> dict[str, Any] | None:
    candidates = [storage.root / "seed-bundle.json"]
    if allow_global_bundle:
        candidates.append(DEFAULT_DATA_DIR / "seed-bundle.json")
    for bundle_path in candidates:
        if bundle_path.is_file():
            try:
                parsed = json.loads(bundle_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("projects"), list):
                    return parsed
            except (OSError, json.JSONDecodeError):
                continue
    return None


def ensure_seeded(
    storage: TrackerStorage,
    *,
    overwrite: bool = False,
    allow_global_bundle: bool = True,
) -> dict[str, Any]:
    """Initialize glossary and project trees from local `/data2` bundle (or minimal starter fallback)."""
    storage.ensure_dirs()
    bundle = _load_local_seed_bundle(storage, allow_global_bundle=allow_global_bundle)
    glossary_terms = (bundle or {}).get("glossary") or FALLBACK_GLOSSARY
    projects_to_seed = (bundle or {}).get("projects") or [build_fallback_starter_project()]

    created_projects: list[str] = []
    if overwrite or not storage.glossary_path.is_file():
        storage.save_glossary(glossary_terms, reason="seed-init")

    for proj in projects_to_seed:
        pid = proj["project_id"]
        if overwrite or not storage.project_path(pid).is_file():
            storage.save_project(proj, reason="seed-init")
            created_projects.append(pid)

    if overwrite or not storage.settings_path.is_file():
        storage.save_settings(storage.load_settings())

    return {
        "data_dir": str(storage.root),
        "used_local_bundle": bundle is not None,
        "seeded_projects": created_projects,
        "total_projects": len(storage.list_projects()),
    }
