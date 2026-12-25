"""Data models, validation, and normalization for the Experiment Goal-Tree Tracker."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any

GOAL_STATUSES: dict[str, str] = {
    "active": "推进中",
    "validated": "有效主线",
    "mixed": "部分有效·有代价",
    "falsified": "已证伪/搁置",
    "infra": "数据集与基建",
}

EXP_STATUSES: dict[str, str] = {
    "completed": "已完成评估",
    "running": "正在运行/活跃",
    "finding_warning": "暴露关键问题",
    "falsified": "负结果/已搁置",
    "prepared": "材料就绪未跑模型",
}

EVIDENCE_LEVELS: dict[str, str] = {
    "sealed_run": "线上封存实跑 (Sealed)",
    "offline_replay": "离线轨迹重放/模拟 (Offline Replay)",
    "oracle_upper_bound": "白盒因果上界 (Oracle / S*)",
    "prepared_only": "仅数据/材料就绪 (Prepared-Only)",
}

RQ_STATUSES: dict[str, str] = {
    "unanswered": "待验证",
    "partial": "部分解答",
    "answered": "已解答",
    "revised": "结论已修正",
}

RQ_STANCES: dict[str, str] = {
    "supports": "正向支撑",
    "partially_supports": "有条件支撑",
    "challenges": "暴露反例/挑战",
    "inconclusive": "尚无显著差异",
}

RELATION_TYPES: dict[str, str] = {
    "evolves_from": "演进/启发自",
    "compares_baseline": "同口径基线对照",
    "reuses_data": "复用数据/封存轨迹",
    "fixes_or_refutes": "修正/推翻结论",
    "ablates": "单因素消融对照",
}

FIVE_ELEMENT_KEYS: tuple[tuple[str, str], ...] = (
    ("problem", "遇到了什么问题"),
    ("experiment", "进行了什么实验"),
    ("data_analyzed", "分析了什么数据"),
    ("results", "实验结果怎么样"),
    ("relations_prose", "和其他实验关系怎么样"),
)

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def slugify_id(prefix: str, text: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", text.strip()).strip("-").lower()
    if not cleaned:
        cleaned = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d%H%M%S")
    candidate = f"{prefix}-{cleaned}" if prefix else cleaned
    return candidate[:96]


def normalize_dual_text(value: Any) -> dict[str, Any]:
    """Normalize string or dict into `{raw, plain, rewritten_at, rewrite_model, numeric_warnings}`."""
    if isinstance(value, str):
        return {
            "raw": value.strip(),
            "plain": "",
            "rewritten_at": None,
            "rewrite_model": None,
            "numeric_warnings": [],
        }
    if not isinstance(value, dict):
        return {
            "raw": "",
            "plain": "",
            "rewritten_at": None,
            "rewrite_model": None,
            "numeric_warnings": [],
        }
    raw = str(value.get("raw") or "").strip()
    plain = str(value.get("plain") or "").strip()
    if not raw and plain:
        # Preserve original provenance when user enters only plain text initially.
        raw = plain
    warnings = value.get("numeric_warnings")
    if not isinstance(warnings, list):
        warnings = []
    return {
        "raw": raw,
        "plain": plain,
        "rewritten_at": value.get("rewritten_at"),
        "rewrite_model": value.get("rewrite_model"),
        "numeric_warnings": [str(w) for w in warnings if str(w).strip()],
    }


def normalize_rq(raw_rq: dict[str, Any], default_node_id: str = "") -> dict[str, Any]:
    rq_id = str(raw_rq.get("id") or "").strip() or slugify_id("rq", str(raw_rq.get("code") or raw_rq.get("question") or "item"))
    status = str(raw_rq.get("status") or "unanswered").strip()
    if status not in RQ_STATUSES:
        status = "unanswered"
    return {
        "id": rq_id,
        "node_id": str(raw_rq.get("node_id") or default_node_id).strip(),
        "code": str(raw_rq.get("code") or rq_id).strip(),
        "question": str(raw_rq.get("question") or "").strip(),
        "criteria": str(raw_rq.get("criteria") or "").strip(),
        "status": status,
        "conclusion": str(raw_rq.get("conclusion") or "").strip(),
        "decision_impact": str(raw_rq.get("decision_impact") or "").strip(),
    }


def normalize_node(raw_node: dict[str, Any], default_order: int = 0) -> dict[str, Any]:
    node_id = str(raw_node.get("id") or "").strip()
    if not node_id:
        node_id = slugify_id("node", str(raw_node.get("title") or f"n{default_order}"))
    status = str(raw_node.get("status") or "active").strip()
    if status not in GOAL_STATUSES:
        status = "active"
    parent_id = raw_node.get("parent_id")
    parent_str = str(parent_id).strip() if parent_id not in (None, "") else None
    rqs = [
        normalize_rq(item, default_node_id=node_id)
        for item in (raw_node.get("rqs") or [])
        if isinstance(item, dict)
    ]
    tags = [str(t).strip() for t in (raw_node.get("tags") or []) if str(t).strip()]
    return {
        "id": node_id,
        "parent_id": parent_str,
        "order": int(raw_node.get("order", default_order)),
        "code": str(raw_node.get("code") or "").strip(),
        "title": str(raw_node.get("title") or node_id).strip(),
        "status": status,
        "hypothesis": str(raw_node.get("hypothesis") or "").strip(),
        "headline_metric": str(raw_node.get("headline_metric") or "").strip(),
        "summary": normalize_dual_text(raw_node.get("summary")),
        "rqs": rqs,
        "tags": tags,
    }


def _opt_float(val: Any) -> float | None:
    if val in (None, "", "—", "-"):
        return None
    try:
        return round(float(val), 4)
    except (TypeError, ValueError):
        return None


def _opt_int(val: Any) -> int | None:
    if val in (None, "", "—", "-"):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def normalize_metrics(raw_metrics: Any) -> dict[str, Any]:
    if not isinstance(raw_metrics, dict):
        raw_metrics = {}
    extra_raw = raw_metrics.get("extra")
    extra = {str(k): str(v) for k, v in extra_raw.items()} if isinstance(extra_raw, dict) else {}
    return {
        "dataset_split": str(raw_metrics.get("dataset_split") or "未标注切片").strip(),
        "denominator_key": str(raw_metrics.get("denominator_key") or "unspecified").strip(),
        "positive_macro_f1": _opt_float(raw_metrics.get("positive_macro_f1")),
        "positive_micro_f1": _opt_float(raw_metrics.get("positive_micro_f1")),
        "positive_precision": _opt_float(raw_metrics.get("positive_precision")),
        "positive_recall": _opt_float(raw_metrics.get("positive_recall")),
        "negative_clean_empty": str(raw_metrics.get("negative_clean_empty") or "—").strip(),
        "negative_fp_methods": _opt_int(raw_metrics.get("negative_fp_methods")),
        "empty_pred_rate": str(raw_metrics.get("empty_pred_rate") or "—").strip(),
        "sealed_completion": str(raw_metrics.get("sealed_completion") or "—").strip(),
        "cost_or_wakeups": str(raw_metrics.get("cost_or_wakeups") or "—").strip(),
        "stat_significance": str(raw_metrics.get("stat_significance") or "—").strip(),
        "extra": extra,
    }


def normalize_experiment(raw_exp: dict[str, Any], default_order: int = 0) -> dict[str, Any]:
    exp_id = str(raw_exp.get("id") or "").strip()
    if not exp_id:
        exp_id = slugify_id("exp", str(raw_exp.get("code") or raw_exp.get("title") or f"e{default_order}"))
    status = str(raw_exp.get("status") or "completed").strip()
    if status not in EXP_STATUSES:
        status = "completed"
    ev_level = str(raw_exp.get("evidence_level") or "sealed_run").strip()
    if ev_level not in EVIDENCE_LEVELS:
        ev_level = "sealed_run"

    relations: list[dict[str, str]] = []
    for rel in raw_exp.get("relations") or []:
        if not isinstance(rel, dict) or not str(rel.get("target_exp_id") or "").strip():
            continue
        rtype = str(rel.get("relation_type") or "evolves_from").strip()
        if rtype not in RELATION_TYPES:
            rtype = "evolves_from"
        relations.append(
            {
                "target_exp_id": str(rel["target_exp_id"]).strip(),
                "relation_type": rtype,
                "note": str(rel.get("note") or "").strip(),
            }
        )

    rq_bindings: list[dict[str, str]] = []
    for b in raw_exp.get("rq_bindings") or []:
        if not isinstance(b, dict) or not str(b.get("rq_id") or "").strip():
            continue
        stance = str(b.get("stance") or "supports").strip()
        if stance not in RQ_STANCES:
            stance = "supports"
        rq_bindings.append(
            {
                "rq_id": str(b["rq_id"]).strip(),
                "stance": stance,
                "evidence": str(b.get("evidence") or "").strip(),
            }
        )

    artifacts: list[dict[str, str]] = []
    for art in raw_exp.get("artifacts") or []:
        if not isinstance(art, dict) or not str(art.get("path") or "").strip():
            continue
        artifacts.append(
            {
                "label": str(art.get("label") or art["path"]).strip(),
                "path": str(art["path"]).strip(),
                "kind": str(art.get("kind") or "doc").strip(),
            }
        )

    card: dict[str, Any] = {
        "id": exp_id,
        "node_id": str(raw_exp.get("node_id") or "").strip(),
        "order": int(raw_exp.get("order", default_order)),
        "code": str(raw_exp.get("code") or exp_id).strip(),
        "title": str(raw_exp.get("title") or exp_id).strip(),
        "date": str(raw_exp.get("date") or "").strip(),
        "status": status,
        "evidence_level": ev_level,
        "models": [str(m).strip() for m in (raw_exp.get("models") or []) if str(m).strip()],
        "metrics": normalize_metrics(raw_exp.get("metrics")),
        "relations": relations,
        "rq_bindings": rq_bindings,
        "artifacts": artifacts,
        "live_scan_meta": raw_exp.get("live_scan_meta") if isinstance(raw_exp.get("live_scan_meta"), dict) else {},
    }
    for key, _ in FIVE_ELEMENT_KEYS:
        card[key] = normalize_dual_text(raw_exp.get(key))
    return card


def normalize_project(raw_project: dict[str, Any]) -> dict[str, Any]:
    project_id = str(raw_project.get("project_id") or "").strip()
    if not project_id or not SAFE_ID_RE.match(project_id):
        raise ValueError(f"Invalid project_id: {project_id!r}")
    nodes = [
        normalize_node(item, idx)
        for idx, item in enumerate(raw_project.get("nodes") or [])
        if isinstance(item, dict)
    ]
    experiments = [
        normalize_experiment(item, idx)
        for idx, item in enumerate(raw_project.get("experiments") or [])
        if isinstance(item, dict)
    ]
    return {
        "schema_version": "nlpu-exp-tracker-v1",
        "project_id": project_id,
        "title": str(raw_project.get("title") or project_id).strip(),
        "subtitle": str(raw_project.get("subtitle") or "").strip(),
        "updated_at": str(raw_project.get("updated_at") or utc_now_iso()),
        "nodes": nodes,
        "experiments": experiments,
    }


def validate_project(project: dict[str, Any]) -> list[str]:
    """Return a list of structural errors (empty list means valid)."""
    errors: list[str] = []
    nodes = project.get("nodes") or []
    experiments = project.get("experiments") or []
    if not nodes:
        errors.append("Project must contain at least one root GoalNode.")
        return errors

    node_ids: set[str] = set()
    rq_ids: set[str] = set()
    roots = 0
    parent_map: dict[str, str | None] = {}

    for node in nodes:
        nid = node.get("id", "")
        if not nid:
            errors.append("Encountered GoalNode with empty id.")
            continue
        if nid in node_ids:
            errors.append(f"Duplicate GoalNode id: {nid}")
        node_ids.add(nid)
        pid = node.get("parent_id")
        parent_map[nid] = pid
        if pid is None:
            roots += 1
        for rq in node.get("rqs") or []:
            rid = rq.get("id", "")
            if rid in rq_ids:
                errors.append(f"Duplicate RQ id: {rid}")
            rq_ids.add(rid)

    if roots == 0:
        errors.append("Project has no root GoalNode (parent_id=None).")

    for nid, pid in parent_map.items():
        if pid is not None and pid not in node_ids:
            errors.append(f"GoalNode {nid!r} references missing parent_id {pid!r}.")
        # Cycle check
        seen = {nid}
        cur = pid
        while cur is not None:
            if cur in seen:
                errors.append(f"Cycle detected in GoalNode hierarchy involving {nid!r}.")
                break
            seen.add(cur)
            cur = parent_map.get(cur)

    exp_ids: set[str] = set()
    for exp in experiments:
        eid = exp.get("id", "")
        if not eid:
            errors.append("Encountered ExperimentCard with empty id.")
            continue
        if eid in exp_ids:
            errors.append(f"Duplicate ExperimentCard id: {eid}")
        exp_ids.add(eid)
        if exp.get("node_id") not in node_ids:
            errors.append(f"ExperimentCard {eid!r} references missing node_id {exp.get('node_id')!r}.")
        for binding in exp.get("rq_bindings") or []:
            if binding.get("rq_id") not in rq_ids:
                errors.append(f"ExperimentCard {eid!r} binds unknown rq_id {binding.get('rq_id')!r}.")

    for exp in experiments:
        eid = exp.get("id", "")
        for rel in exp.get("relations") or []:
            target = rel.get("target_exp_id")
            if target == eid:
                errors.append(f"ExperimentCard {eid!r} has self-relation.")
            elif target not in exp_ids:
                errors.append(f"ExperimentCard {eid!r} relates to missing target_exp_id {target!r}.")

    return errors
