"""Manual-trigger plain-language rewrite engine with glossary injection and numeric consistency checks.

Compliance note (AGENTS.md):
This module NEVER runs background or automatic LLM calls. API requests happen strictly
when explicitly invoked by a user action (Web UI '一键重写' button or CLI `rewrite`).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Callable
import urllib.error
import urllib.request

from .schema import FIVE_ELEMENT_KEYS, normalize_dual_text, utc_now_iso
from .storage import TrackerStorage

ANCHOR_NUMBER_RE = re.compile(
    r"(?:p\s*[=<>]\s*0\.\d+)|"
    r"(?:[+-]?\d+\.\d+\s*(?:%|pp|个百分点)?)|"
    r"(?:\b\d+\s*/\s*\d+\b)|"
    r"(?:\$\d+(?:\.\d+)?)",
    re.IGNORECASE,
)


def extract_anchor_numbers(text: str) -> list[str]:
    """Extract key scientific numbers (percentages, ratios, p-values, signed floats, costs) from raw text."""
    seen: list[str] = []
    for match in ANCHOR_NUMBER_RE.finditer(text or ""):
        token = re.sub(r"\s+", "", match.group(0))
        # Ignore trivial version numbers like 5.1, 5.2, 5.3, 2.4 when standalone without % or pp
        if re.fullmatch(r"\d\.\d", token):
            continue
        if token not in seen:
            seen.append(token)
    return seen


def check_numeric_consistency(raw_text: str, plain_text: str) -> list[str]:
    """Verify whether key numeric evidence in `raw_text` survived into `plain_text`."""
    if not raw_text.strip() or not plain_text.strip():
        return []
    compact_plain = re.sub(r"\s+", "", plain_text)
    warnings: list[str] = []
    for token in extract_anchor_numbers(raw_text)[:20]:
        core = token.lstrip("+").rstrip("个百分点").rstrip("pp").rstrip("%")
        if token in compact_plain or (len(core) >= 3 and core in compact_plain):
            continue
        # Check rounded float equivalence (e.g., $7.062752 -> 7.06 or 0.599275 -> 59.93)
        numeric_part = re.search(r"\d+\.\d+", token)
        if numeric_part:
            try:
                val = float(numeric_part.group(0))
                alts = {f"{val:.2f}", f"{val:.1f}", f"{val * 100:.2f}", f"{val * 100:.1f}"}
                if any(alt in compact_plain for alt in alts):
                    continue
            except ValueError:
                pass
        warnings.append(f"原文关键数字 `{token}` 未在重写版中直接检出，请核对是否遗漏或被改写。")
    return warnings


def inspect_providers_status(settings: dict[str, Any]) -> dict[str, Any]:
    """Return non-secret availability diagnostics for each configured LLM provider."""
    active = settings.get("active_provider", "deepseek")
    providers_out: dict[str, Any] = {}
    for key, cfg in (settings.get("providers") or {}).items():
        env_name = str(cfg.get("api_key_env") or "").strip()
        key_file = str(cfg.get("api_key_file") or "").strip()
        source_desc = "未检测到密钥"
        ready = False
        if env_name and os.environ.get(env_name, "").strip():
            ready = True
            source_desc = f"环境变量 ${env_name}"
        elif key_file:
            kp = Path(key_file).expanduser()
            if kp.is_file() and kp.stat().st_size > 5:
                ready = True
                source_desc = f"密钥文件 {kp}"
        providers_out[key] = {
            "label": cfg.get("label", key),
            "base_url": cfg.get("base_url", ""),
            "model": cfg.get("model", ""),
            "api_key_file": key_file,
            "api_key_env": env_name,
            "ready": ready,
            "credential_source": source_desc,
        }
    return {"active_provider": active, "providers": providers_out}


def _resolve_api_key(provider_cfg: dict[str, Any], runtime_api_key: str | None = None) -> str:
    if runtime_api_key and runtime_api_key.strip():
        return runtime_api_key.strip()
    env_name = str(provider_cfg.get("api_key_env") or "").strip()
    if env_name and os.environ.get(env_name, "").strip():
        return os.environ[env_name].strip()
    key_file = str(provider_cfg.get("api_key_file") or "").strip()
    if key_file:
        kp = Path(key_file).expanduser()
        if kp.is_file():
            secret = kp.read_text(encoding="utf-8").strip()
            if secret:
                return secret
    raise RuntimeError(
        f"未找到可用 API 密钥（检查了环境变量 {env_name or '无'} 与文件 {key_file or '无'}）。"
        "请在右上角“模型设置”中切换可用提供商或填入临时密钥。"
    )


def default_llm_transport(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_sec: int = 90,
) -> str:
    """Call an OpenAI-compatible `/chat/completions` endpoint using Python stdlib `urllib`."""
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = endpoint + "/chat/completions"

    payload = {
        "model": model,
        "temperature": 0.2,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "Authorization": f"Bearer {api_key}",
            "User-Agent": "NLPU-ExpTracker/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            raw_body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"模型 API 请求失败 (HTTP {exc.code}): {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"模型 API 网络连接失败: {exc.reason}") from exc

    try:
        parsed = json.loads(raw_body)
        content = parsed["choices"][0]["message"]["content"]
        return str(content).strip()
    except (KeyError, IndexError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"模型返回格式异常: {raw_body[:400]}") from exc


def _extract_json_object(raw_response: str) -> dict[str, Any]:
    cleaned = raw_response.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", cleaned, re.DOTALL)
    if fence:
        cleaned = fence.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Expected JSON object from rewrite model.")
    return parsed


def _build_glossary_block(glossary: list[dict[str, str]], reference_text: str) -> str:
    if not glossary:
        return "（当前词典为空）"
    low = reference_text.lower()
    matched = [g for g in glossary if g["term"].lower() in low]
    # Always include core baseline terms plus matched terms (up to 35 items)
    selected = matched + [g for g in glossary if g not in matched]
    lines = [f"- `{item['term']}`：{item['plain_meaning']}" for item in selected[:35]]
    return "\n".join(lines)


SYSTEM_REWRITE_PROMPT = """你是软件工程与 AI Coding Agent 课题组的资深科研主编，专门把 Agent 写得晦涩难懂、充满内部黑话代号的实验记录，改写成**直白、通透、逻辑严密的大白话中文科研笔记**（风格对标用户的 personal-walkthrough.md）。

必须严格遵守以下铁律：
1. **黑话必翻、代号必解**：首次出现内部代号（如 P0、CTRL、F₁⁺、LORO、Mode-A/B、T10b、Q2、seal 等）时，必须依据提供的【项目黑话词典】直接用大白话点破它到底是什么，绝不让读者猜谜，也严禁脱离词典瞎编代号含义。
2. **硬核证据零丢失、零篡改**：原文中的数据集名称、正负例分母（如 120 正 / 28 负）、百分比指标（如 Macro F1 59.93% → 63.37%）、误报数（FP）、成本金额、统计检验 p 值、具体典型案例（如 pandas#71267），必须 100% 原样保留！绝不四舍五入抹掉小数，也绝不把“离线模拟/白盒上界”吹成“线上真实盲测提升”。
3. **因果链条一眼看懂**：不要堆砌流水账！用自然流畅的中文讲清楚：为什么做（踩了什么坑）→ 到底改了什么机制（控制了什么变量）→ 在哪批题上测的 → 正例涨没涨、负例有没有多误报（代价是什么）→ 证明了什么结论、引出了下一步什么实验。
4. **只输出合法 JSON 对象**，不要在 JSON 外输出寒暄文字。"""


def rewrite_experiment_card(
    storage: TrackerStorage,
    *,
    project_id: str,
    exp_id: str,
    provider_key: str | None = None,
    runtime_api_key: str | None = None,
    custom_instruction: str = "",
    fields: list[str] | None = None,
    transport: Callable[..., str] = default_llm_transport,
) -> dict[str, Any]:
    """Rewrite an ExperimentCard's five elements into plain Chinese while preserving `raw`."""
    project = storage.load_project(project_id)
    exp = next((e for e in project["experiments"] if e["id"] == exp_id), None)
    if not exp:
        raise KeyError(f"未找到实验卡: {exp_id}")
    node = next((n for n in project["nodes"] if n["id"] == exp["node_id"]), None)

    settings = storage.load_settings()
    chosen_key = provider_key or settings.get("active_provider") or "deepseek"
    provider_cfg = (settings.get("providers") or {}).get(chosen_key)
    if not provider_cfg:
        raise ValueError(f"未知模型提供商配置: {chosen_key}")
    api_key = _resolve_api_key(provider_cfg, runtime_api_key)
    model_name = str(provider_cfg["model"])

    target_fields = [k for k, _ in FIVE_ELEMENT_KEYS if not fields or k in fields]
    raw_bundle = {k: (exp.get(k) or {}).get("raw") or (exp.get(k) or {}).get("plain") or "" for k, _ in FIVE_ELEMENT_KEYS}
    combined_raw = "\n".join(raw_bundle.values())
    glossary_block = _build_glossary_block(storage.load_glossary(), combined_raw + " " + exp["title"])

    exp_lookup = {e["id"]: f"{e['code']} ({e['title']})" for e in project["experiments"]}
    rel_lines = [
        f"- {r['relation_type']} -> {exp_lookup.get(r['target_exp_id'], r['target_exp_id'])}: {r.get('note', '')}"
        for r in (exp.get("relations") or [])
    ]

    user_prompt = f"""请将以下实验记录改写为清晰易懂的大白话版本。

【所属分目标】{node['title'] if node else ''}（核心假设：{node['hypothesis'] if node else ''}）
【实验标题】{exp['code']} · {exp['title']}（日期：{exp.get('date', '')}，证据等级：{exp.get('evidence_level', '')}）
【结构化指标参考】{json.dumps(exp.get('metrics', {}), ensure_ascii=False)}
【结构化关联实验】
{chr(10).join(rel_lines) if rel_lines else '（无显式边）'}

【项目黑话与代号词典（请严格按此解码）】
{glossary_block}

【待重写的五要素原始记录】
{json.dumps({k: raw_bundle[k] for k in target_fields}, ensure_ascii=False, indent=2)}

{f"【用户额外重写指令】{custom_instruction.strip()}" if custom_instruction.strip() else ""}

请返回严格 JSON 对象，键名仅包含 {json.dumps(target_fields)}，每个键对应改写后的大白话中文字符串（可使用清晰的短要点或短段落，保留全部核心数字、分母、案例 PR 号与 p 值）："""

    raw_reply = transport(
        base_url=str(provider_cfg["base_url"]),
        api_key=api_key,
        model=model_name,
        system_prompt=SYSTEM_REWRITE_PROMPT,
        user_prompt=user_prompt,
    )
    rewritten_map = _extract_json_object(raw_reply)
    now_iso = utc_now_iso()

    for key in target_fields:
        if key not in rewritten_map or not str(rewritten_map[key]).strip():
            continue
        dual = normalize_dual_text(exp.get(key))
        if not dual["raw"]:
            dual["raw"] = raw_bundle[key]
        plain_str = str(rewritten_map[key]).strip()
        dual["plain"] = plain_str
        dual["rewritten_at"] = now_iso
        dual["rewrite_model"] = f"{chosen_key}:{model_name}"
        dual["numeric_warnings"] = check_numeric_consistency(dual["raw"], plain_str)
        exp[key] = dual

    storage.save_project(project, reason=f"rewrite-{exp_id}")
    return exp


def decompose_and_rewrite_markdown(
    storage: TrackerStorage,
    *,
    project_id: str,
    markdown_text: str,
    source_label: str = "",
    provider_key: str | None = None,
    runtime_api_key: str | None = None,
    custom_instruction: str = "",
    transport: Callable[..., str] = default_llm_transport,
) -> dict[str, Any]:
    """Decompose an obscure long Markdown report into 5 structured elements + plain Chinese."""
    if not markdown_text.strip():
        raise ValueError("待拆解的报告内容不能为空。")
    project = storage.load_project(project_id)
    settings = storage.load_settings()
    chosen_key = provider_key or settings.get("active_provider") or "deepseek"
    provider_cfg = (settings.get("providers") or {}).get(chosen_key)
    if not provider_cfg:
        raise ValueError(f"未知模型提供商配置: {chosen_key}")
    api_key = _resolve_api_key(provider_cfg, runtime_api_key)
    model_name = str(provider_cfg["model"])

    trimmed_md = markdown_text[:24000]
    glossary_block = _build_glossary_block(storage.load_glossary(), trimmed_md)
    node_options = [{"id": n["id"], "title": n["title"]} for n in project["nodes"]]

    user_prompt = f"""请阅读以下 Agent 撰写的实验报告/计划文档，将其拆解为结构化实验卡片，并同步写出大白话通俗版五要素。

【来源标识】{source_label or '用户粘贴文档'}
【可选挂载分目标节点】{json.dumps(node_options, ensure_ascii=False)}
【项目黑话与代号词典】
{glossary_block}

{f"【用户额外要求】{custom_instruction.strip()}" if custom_instruction.strip() else ""}

【原始报告正文】
{trimmed_md}

请严格输出如下 JSON 结构（保留全部真实数字、正负例分母、案例 PR 和 p 值）：
{{
  "code": "简短实验代号，如 v5.4-EmptyGate",
  "title": "直白准确的实验标题",
  "suggested_node_id": "最匹配的节点 id",
  "evidence_level": "sealed_run 或 offline_replay 或 oracle_upper_bound 或 prepared_only",
  "metrics": {{
    "dataset_split": "数据集与正负例分母描述",
    "denominator_key": "如 train-149 / train-197 / blind-93 / dev-33 / scrapy-30",
    "positive_macro_f1": 63.37,
    "negative_clean_empty": "如 17/28",
    "negative_fp_methods": 11,
    "cost_or_wakeups": "唤醒次数与成本描述",
    "stat_significance": "p值与统计检验结论"
  }},
  "raw_excerpt": {{
    "problem": "从原文提炼的问题与背景（保留原文精确术语）",
    "experiment": "从原文提炼的实验设计与对照组",
    "data_analyzed": "从原文提炼的数据集、切片与过滤条件",
    "results": "从原文提炼的关键结果数字与正负例表现",
    "relations_prose": "从原文提炼的与前后版本/基线的关系"
  }},
  "plain": {{
    "problem": "大白话版：遇到了什么真问题/踩了什么坑",
    "experiment": "大白话版：这次到底做了什么实验、解码所有黑话代号",
    "data_analyzed": "大白话版：在哪批题上算的、正例负例各多少",
    "results": "大白话版：结果到底好不好、涨了多少、代价是什么（保留所有核心数字）",
    "relations_prose": "大白话版：它承接了前面哪个实验、又决定了下一步怎么走"
  }}
}}"""

    raw_reply = transport(
        base_url=str(provider_cfg["base_url"]),
        api_key=api_key,
        model=model_name,
        system_prompt=SYSTEM_REWRITE_PROMPT,
        user_prompt=user_prompt,
    )
    parsed = _extract_json_object(raw_reply)
    plain_block = parsed.get("plain") or {}
    combined_plain = "\n".join(str(v) for v in plain_block.values())
    parsed["numeric_warnings"] = check_numeric_consistency(trimmed_md[:6000], combined_plain)
    parsed["rewrite_model"] = f"{chosen_key}:{model_name}"
    parsed["rewritten_at"] = utc_now_iso()
    return parsed


def synthesize_node_summary(
    storage: TrackerStorage,
    *,
    project_id: str,
    node_id: str,
    provider_key: str | None = None,
    runtime_api_key: str | None = None,
    custom_instruction: str = "",
    transport: Callable[..., str] = default_llm_transport,
) -> dict[str, Any]:
    """Synthesize all experiments & RQs under a GoalNode into a plain-language progress summary."""
    project = storage.load_project(project_id)
    node = next((n for n in project["nodes"] if n["id"] == node_id), None)
    if not node:
        raise KeyError(f"未找到目标节点: {node_id}")

    # Collect descendant node IDs as well
    children_by_parent: dict[str | None, list[str]] = {}
    for n in project["nodes"]:
        children_by_parent.setdefault(n["parent_id"], []).append(n["id"])

    subtree_ids: list[str] = []
    stack = [node_id]
    while stack:
        cur = stack.pop(0)
        subtree_ids.append(cur)
        stack.extend(children_by_parent.get(cur, []))

    sub_exps = [e for e in project["experiments"] if e["node_id"] in subtree_ids]
    settings = storage.load_settings()
    chosen_key = provider_key or settings.get("active_provider") or "deepseek"
    provider_cfg = (settings.get("providers") or {}).get(chosen_key)
    if not provider_cfg:
        raise ValueError(f"未知模型提供商配置: {chosen_key}")
    api_key = _resolve_api_key(provider_cfg, runtime_api_key)
    model_name = str(provider_cfg["model"])

    exp_digests = []
    for e in sub_exps[:20]:
        res_txt = (e.get("results") or {}).get("plain") or (e.get("results") or {}).get("raw") or ""
        prob_txt = (e.get("problem") or {}).get("plain") or (e.get("problem") or {}).get("raw") or ""
        exp_digests.append(
            {
                "code": e["code"],
                "title": e["title"],
                "date": e.get("date", ""),
                "evidence_level": e.get("evidence_level", ""),
                "metrics": e.get("metrics", {}),
                "problem": prob_txt[:300],
                "results": res_txt[:400],
            }
        )

    glossary_block = _build_glossary_block(storage.load_glossary(), json.dumps(exp_digests, ensure_ascii=False))
    user_prompt = f"""请基于该分目标（及其子分目标）下的全部实验与研究问题（RQ），生成一份大白话阶段进展总结。

【分目标】{node['code']} · {node['title']}
【核心假设/定位】{node.get('hypothesis', '')}
【本节点原始摘要】{(node.get('summary') or {}).get('raw', '')}
【本节点关联 RQ】{json.dumps(node.get('rqs', []), ensure_ascii=False)}
【下属实验记录（共 {len(sub_exps)} 项）】
{json.dumps(exp_digests, ensure_ascii=False, indent=2)}
【项目黑话词典】
{glossary_block}
{f"【用户额外要求】{custom_instruction.strip()}" if custom_instruction.strip() else ""}

请返回严格 JSON：
{{
  "headline_metric": "一句话核心代表指标徽章（不超过 32 字）",
  "plain_summary": "大白话阶段进展汇总（按 1.核心目标与演进脉络 2.已验证的硬核结论与最佳指标 3.当前暴露的卡点/副作用与下一步方向 三小段组织，保留准确数字）"
}}"""

    raw_reply = transport(
        base_url=str(provider_cfg["base_url"]),
        api_key=api_key,
        model=model_name,
        system_prompt=SYSTEM_REWRITE_PROMPT,
        user_prompt=user_prompt,
    )
    parsed = _extract_json_object(raw_reply)
    dual = normalize_dual_text(node.get("summary"))
    if not dual["raw"] and exp_digests:
        dual["raw"] = f"下属 {len(sub_exps)} 项实验自动汇总源记录。"
    plain_summary = str(parsed.get("plain_summary") or "").strip()
    dual["plain"] = plain_summary
    dual["rewritten_at"] = utc_now_iso()
    dual["rewrite_model"] = f"{chosen_key}:{model_name}"
    dual["numeric_warnings"] = check_numeric_consistency(dual["raw"], plain_summary)
    node["summary"] = dual
    if parsed.get("headline_metric"):
        node["headline_metric"] = str(parsed["headline_metric"]).strip()[:48]

    storage.save_project(project, reason=f"synthesize-{node_id}")
    return node
