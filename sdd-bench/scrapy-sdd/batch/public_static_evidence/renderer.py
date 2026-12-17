"""Equal-source L/S paired evidence renderer and selective trigger evaluator for v5.1.

Guarantees experimental fairness for `S - L` (P1 contract):
1. Candidate ranking is finalized before rendering and never reordered by format.
2. `S` reserves relation bytes first; complete candidate groups (`<= max_groups`) are
   selected to fit within `max_bytes` (default 8,192 UTF-8 bytes).
3. `L` receives the EXACT same candidate IDs, exact same order, and exact same final
   post-truncation raw source blocks (fenced with 4 backticks, verified by
   `rendered_source_blocks_sha256` where `l_rendered_source_sha256 == s_rendered_source_sha256`).
4. Every fact emitted in `S` is checked against the final actually-rendered line ranges
   so `S` never cites a line that was clipped out by the byte budget; any clipped facts
   are omitted symmetrically and logged in `unrendered_fact_refs`.
5. `trigger_decision` is aligned strictly with `displayed_candidate_ids` (zero hidden triggers
   between pilot and deployable system), while pre-display trigger diagnostics are retained.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
from pathlib import Path
import re
from typing import Any

from .analyzers import CandidateEvidenceGroup, StaticFact, TaskEvidenceBundle
from .source_index import RepoSourceIndex

DEFAULT_MAX_GROUPS = 4
DEFAULT_MAX_BYTES = 8_192

_HEADER_RE = re.compile(r"^\[([^:\]]+):(\d+)-(\d+)\]$")
_LINE_RE = re.compile(r"^\s+(\d+)\s+\|")


@dataclass
class RenderedEvidencePair:
    task_id: str
    displayed_candidate_ids: list[str]
    omitted_candidate_count: int
    truncation_reason: str | None
    shared_source_spans: list[dict[str, Any]]
    shared_source_sha256: str
    rendered_line_ranges: list[dict[str, Any]]
    rendered_source_blocks_sha256: str
    l_rendered_source_sha256: str
    s_rendered_source_sha256: str
    unrendered_fact_refs: list[dict[str, Any]]
    l_text: str
    s_text: str
    l_bytes: int
    s_bytes: int
    trigger_decision: dict[str, Any]
    pre_display_trigger: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _format_numbered_snippet(
    repo_root: Path,
    rel_path: str,
    start_line: int,
    end_line: int,
    *,
    max_lines: int = 24,
) -> tuple[str, dict[str, Any]] | None:
    fpath = repo_root / rel_path
    if not fpath.is_file():
        return None
    raw = fpath.read_bytes()
    fsha = hashlib.sha256(raw).hexdigest()
    lines = raw.decode("utf-8", errors="replace").splitlines()
    if not lines or start_line < 1 or start_line > len(lines):
        return None
    s_ln = max(1, start_line)
    e_ln = min(len(lines), end_line, s_ln + max_lines - 1)
    body = "\n".join(f"  {ln:4d} | {lines[ln - 1]}" for ln in range(s_ln, e_ln + 1))
    if end_line > e_ln:
        body += f"\n  ...  | (truncated {end_line - e_ln} lines)"
    header = f"[{rel_path}:{s_ln}-{e_ln}]"
    span_rec = {
        "path": rel_path,
        "start_line": s_ln,
        "end_line": e_ln,
        "file_sha256": fsha,
    }
    return f"{header}\n{body}", span_rec


def _collect_group_raw_snippets(
    index: RepoSourceIndex,
    grp: CandidateEvidenceGroup,
    global_seen_aux_ranges: list[tuple[str, int, int]] | None = None,
    include_sibling_raw: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    """Collect the test definition snippet PLUS auxiliary helper/conftest/alias snippets (deduplicated across document)."""
    seen_ranges: list[tuple[str, int, int]] = []
    blocks: list[str] = []
    span_records: list[dict[str, Any]] = []

    def add_range(rel: str, s_ln: int, e_ln: int, max_ln: int, is_aux: bool = False) -> None:
        for pr, ps, pe in seen_ranges:
            if pr == rel and ps <= s_ln and e_ln <= pe:
                return
        if is_aux and global_seen_aux_ranges is not None:
            for pr, ps, pe in global_seen_aux_ranges:
                if pr == rel and ps <= s_ln and e_ln <= pe:
                    blocks.append(f"[{rel}:{ps}-{pe}] (共享关联定义见上文)")
                    return
        res = _format_numbered_snippet(index.repo_root, rel, s_ln, e_ln, max_lines=max_ln)
        if res is not None:
            txt, sp = res
            seen_ranges.append((rel, sp["start_line"], sp["end_line"]))
            if is_aux and global_seen_aux_ranges is not None:
                global_seen_aux_ranges.append((rel, sp["start_line"], sp["end_line"]))
            blocks.append(txt)
            span_records.append(sp)

    # 1. Primary test definition
    add_range(grp.rel_path, grp.decorator_start_line, grp.end_lineno, max_ln=10, is_aux=False)

    # 2. Cross-file / helper / mark-alias / fixture spans used by S's facts (deduplicated across groups)
    for f in grp.facts:
        for sp in f.source_spans:
            role = sp.get("role", "")
            if role in {"mark_alias", "fixture_guard", "helper_definition", "assertion_helper"}:
                add_range(sp["path"], sp["start_line"], sp["end_line"], max_ln=6, is_aux=True)

    # 3. Contrastive sibling short excerpt (raw lines on top group; location header on subsequent groups, identically for L & S)
    if grp.contrastive_sibling:
        sib_id = grp.contrastive_sibling["sibling_test_id"]
        sib_meta = index.tests_by_id.get(sib_id)
        if sib_meta:
            if include_sibling_raw:
                add_range(sib_meta["rel_path"], sib_meta["decorator_start_line"], sib_meta["end_lineno"], max_ln=5, is_aux=True)
            else:
                blocks.append(f"[对比兄弟位置 {sib_meta['rel_path']}:{sib_meta['decorator_start_line']}-{sib_meta['end_lineno']} :: {sib_meta['qual_name']}]")

    return "\n".join(blocks), span_records


def _extract_rendered_lines_map(raw_src_txt: str, global_rendered: dict[str, set[int]]) -> list[dict[str, Any]]:
    """Parse exact rendered (path, line) numbers from post-truncation `raw_src_txt`."""
    cur_path: str | None = None
    per_path: dict[str, list[int]] = {}
    for line in raw_src_txt.splitlines():
        hm = _HEADER_RE.match(line.strip())
        if hm:
            cur_path = hm.group(1)
            continue
        if cur_path is not None:
            lm = _LINE_RE.match(line)
            if lm:
                ln = int(lm.group(1))
                per_path.setdefault(cur_path, []).append(ln)
                global_rendered.setdefault(cur_path, set()).add(ln)
    ranges: list[dict[str, Any]] = []
    for p, lns in per_path.items():
        if lns:
            ranges.append({"path": p, "start_line": min(lns), "end_line": max(lns), "line_count": len(lns)})
    return ranges


def _fact_is_visible(f: StaticFact, rendered_lines_by_path: dict[str, set[int]]) -> bool:
    """Return True if at least the primary referenced line of `f` appears in rendered source blocks."""
    if not f.source_spans:
        return False
    sp0 = f.source_spans[0]
    visible_set = rendered_lines_by_path.get(sp0["path"])
    if not visible_set:
        return False
    s_ln, e_ln = int(sp0["start_line"]), int(sp0["end_line"])
    return any(s_ln <= ln <= e_ln for ln in visible_set)


def _render_fact_lines(
    grp: CandidateEvidenceGroup,
    *,
    rendered_lines_by_path: dict[str, set[int]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Render concise structured static relations; omit any fact whose primary source span was clipped."""
    lines: list[str] = []
    unrendered: list[dict[str, Any]] = []
    call_facts_shown = 0
    call_facts_total = sum(1 for f in grp.facts if f.category == "01_CALL_ARGS")
    guard_facts_shown = 0
    boundary_facts_shown = 0

    for f in grp.facts:
        if rendered_lines_by_path is not None and not _fact_is_visible(f, rendered_lines_by_path):
            sp0 = f.source_spans[0] if f.source_spans else {}
            unrendered.append({
                "test_id": grp.test_id,
                "fact_id": f.fact_id,
                "category": f.category,
                "clipped_span": f"{sp0.get('path')}:{sp0.get('start_line')}-{sp0.get('end_line')}",
            })
            continue

        rel = f.relation
        amb_note = f" [解析状态: {f.resolution}; 备选: {', '.join(f.alternatives[:2])}]" if f.resolution != "resolved" and f.alternatives else (
            f" [解析状态: {f.resolution}]" if f.resolution != "resolved" else ""
        )
        if f.category == "01_CALL_ARGS":
            if call_facts_shown >= 2:
                continue
            call_facts_shown += 1
            if "helper_forwarding" in rel:
                lines.append(
                    f"调用转发    L{rel['call_line']} `{rel['callee']}` -> helper `{rel['helper_forwarding']}` "
                    f"传参 {rel.get('helper_internal_kwargs')}{amb_note}"
                )
            else:
                pb = ", ".join(f"{k}={v}" for k, v in list((rel.get("param_bindings") or {}).items())[:4]) or "无显式形参绑定"
                om = ", ".join(f"{k}={v}" for k, v in list((rel.get("omitted_defaults") or {}).items())[:3])
                om_txt = f"；省略默认: {om}" if om else ""
                fl_txt = "；实参含浮点科学计数法字面量" if rel.get("has_float_for_integral_literal") else ""
                sk_txt = ""
                for sk in rel.get("star_kwargs") or []:
                    if sk.get("nested_calls"):
                        sk_txt += f"；`**{sk['expr']}` 嵌套: {', '.join(sk['nested_calls'][:2])}"
                extra_c = f" (另有 {call_facts_total - 2} 处调用)" if call_facts_shown == 2 and call_facts_total > 2 else ""
                lines.append(f"调用绑定    L{rel['call_line']} `{rel['callee']}`: {pb}{om_txt}{fl_txt}{sk_txt}{amb_note}{extra_c}")
        elif f.category == "03_BOUNDARY_INPUT":
            if boundary_facts_shown >= 2:
                continue
            boundary_facts_shown += 1
            sat = "; ".join((rel.get("satisfying_inputs") or [])[:2])
            nsat = "; ".join((rel.get("non_satisfying_inputs") or [])[:2])
            flow = " -> ".join((rel.get("dataflow_to_calls") or [])[:3])
            nsat_txt = f"（不满足行: {nsat}）" if nsat else ""
            lines.append(f"输入特征    `{rel['variable']}` 满足 {rel['predicate']}: {sat}{nsat_txt}；流向: {flow}{amb_note}")
        elif f.category == "04_BYPASS_ENV_GUARD":
            if guard_facts_shown >= 2:
                continue
            guard_facts_shown += 1
            if "fixture_definition" in rel:
                guards = "; ".join(
                    f"L{g['lineno']} 当 `{g['condition']}` 时 {g['guard_kind']}"
                    for g in (rel.get("fixture_guards") or [])[:2]
                )
                alias_part = f"{rel.get('decorator', '')} -> {rel.get('mark_alias', '')} -> " if rel.get("mark_alias") else ""
                req_fx = f" (依赖: {', '.join(rel['requested_fixtures'][:3])})" if rel.get("requested_fixtures") else ""
                lines.append(f"跳过/守卫   {alias_part}{rel['fixture_definition']}{req_fx}: {guards}{amb_note}")
            else:
                lines.append(f"跳过/守卫   {rel.get('guard_source') or rel.get('decorator')}: `{rel.get('guard_condition')}`{amb_note}")
        elif f.category == "02_RESULT_ASSERTION":
            dims = ", ".join(rel.get("observed_dimensions") or [])
            sample_a = []
            for a in (rel.get("assertions") or [])[:2]:
                if "callback_name" in a:
                    sample_a.append(
                        f"L{a['lineno']} 回调 `{a['callback_name']}` ({a['callback_passed_to']}) 断言 {a.get('callback_assertions') or '无输出断言'}"
                    )
                elif "expanded_helper" in a:
                    sample_a.append(f"L{a['lineno']} `{a['expr'][:70]}` [helper {a['expanded_helper']}]")
                elif "covered_calls" in a:
                    sample_a.append(f"L{a['lineno']} `{a['expr'][:70]}` 覆盖 {a['covered_calls'][:3]}")
                else:
                    up = f" ({', '.join(a['upstream_calls'][:2])})" if a.get("upstream_calls") else ""
                    sample_a.append(f"L{a['lineno']} `{a['expr'][:70]}`{up}")
            lines.append(f"观察结果    [{dims}] " + "；".join(sample_a))

    if grp.mock_interception_warning:
        lines.append(f"拦截提示    {grp.mock_interception_warning}（真实实现变化未必传入被截断路径）")
    if grp.contrastive_sibling:
        cs = grp.contrastive_sibling
        lines.append(f"对比兄弟    `{cs['sibling_test_id']}` (L{cs['lines']}): {cs['difference']}")
    if not lines:
        lines.append("静态摘要    该候选在当前 8 KiB 预算窗口内仅保留主定义源码片段，请直接核查源码。")
    lines.append("待核查      该用例的输入、守卫及断言是否因本次需求发生契约变化？修改应落在此方法还是共享定义？")
    return "\n".join(lines), unrendered


def evaluate_v51_trigger(
    bundle: TaskEvidenceBundle,
    canonical_p0: list[str],
    *,
    allowed_candidate_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Evaluate selective Stage-2 trigger rules per Plan Section 6.3.

    When `allowed_candidate_ids` is passed (rendered `displayed_candidate_ids`),
    only actually visible candidates can trigger Stage 2, eliminating hidden triggers.
    """
    p0_set = set(canonical_p0)
    reasons: list[dict[str, Any]] = []

    def is_visible_cand(cid: str) -> bool:
        return allowed_candidate_ids is None or cid in allowed_candidate_ids

    def is_coupled_strong_group(g: CandidateEvidenceGroup) -> bool:
        if g.mock_interception_warning:
            return False
        cats = set(g.matched_categories)
        if len(cats) >= 2:
            return True
        if "03_BOUNDARY_INPUT" in cats and any(
            f.relation.get("actually_flows_to_call") for f in g.facts if f.category == "03_BOUNDARY_INPUT"
        ):
            return True
        return False

    if len(p0_set) == 0:
        strong_empty = [
            g.test_id for g in bundle.groups[:6]
            if is_visible_cand(g.test_id) and g.facts and (is_coupled_strong_group(g) or g.score >= 8.0)
        ]
        if strong_empty:
            reasons.append({
                "code": "T1_EMPTY_P0_WITH_CONCRETE_EVIDENCE",
                "candidates": strong_empty[:4],
            })
    else:
        unchosen_coupled = [
            g.test_id for g in bundle.groups[:6]
            if is_visible_cand(g.test_id) and g.test_id not in p0_set and is_coupled_strong_group(g) and g.score >= 9.5
        ]
        if unchosen_coupled:
            reasons.append({
                "code": "T2_NONEMPTY_P0_UNCOVERED_COUPLED_CANDIDATE",
                "candidates": unchosen_coupled[:4],
            })

        by_id = {g.test_id: g for g in bundle.groups}
        intercepted_p0 = [
            cid for cid in canonical_p0
            if is_visible_cand(cid) and cid in by_id and by_id[cid].mock_interception_warning is not None
        ]
        if intercepted_p0:
            reasons.append({
                "code": "T3_SELECTED_P0_MOCK_INTERCEPTION_COUNTEREVIDENCE",
                "candidates": intercepted_p0[:4],
            })

    return {
        "should_trigger": len(reasons) > 0,
        "reasons": reasons,
    }


def render_equal_source_ls_pair(
    *,
    index: RepoSourceIndex,
    bundle: TaskEvidenceBundle,
    canonical_p0: list[str] | None = None,
    max_groups: int = DEFAULT_MAX_GROUPS,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> RenderedEvidencePair:
    """Render matched `L` (candidates + raw source) and `S` (exact same candidates + raw source + relations)."""
    p0_list = list(canonical_p0 or [])
    pre_display_trigger = evaluate_v51_trigger(bundle, p0_list, allowed_candidate_ids=None)

    clue_summary_parts: list[str] = []
    for s in (bundle.clues.get("explicit_symbols") or [])[:4]:
        clue_summary_parts.append(s["symbol"])
    for g in (bundle.clues.get("backends_and_guards") or [])[:2]:
        clue_summary_parts.append(g["guard"])
    for bp in (bundle.clues.get("boundary_predicates") or [])[:2]:
        clue_summary_parts.append(bp["description"])
    clue_line = " · ".join(dict.fromkeys(clue_summary_parts)) or "公开任务静态线索检索"

    s_header = f"# 静态候选与程序关系证据\n任务条件    {clue_line}\n"
    l_header = f"# 静态候选与关联源码片段\n任务线索    {clue_line}\n"

    selected_groups: list[CandidateEvidenceGroup] = []
    s_blocks: list[str] = [s_header]
    l_blocks: list[str] = [l_header]
    l_raw_blocks: list[str] = []
    s_raw_blocks: list[str] = []
    shared_spans: list[dict[str, Any]] = []
    rendered_ranges_all: list[dict[str, Any]] = []
    all_unrendered_refs: list[dict[str, Any]] = []
    s_used = len(s_header.encode("utf-8"))
    trunc_reason: str | None = None

    ordered_groups = list(bundle.groups)
    global_seen_aux: list[tuple[str, int, int]] = []
    global_rendered_lines: dict[str, set[int]] = {}

    for grp in ordered_groups:
        if len(selected_groups) >= max_groups:
            trunc_reason = "max_groups_cap_reached"
            break
        trial_aux = list(global_seen_aux)
        raw_src_txt, spans = _collect_group_raw_snippets(
            index,
            grp,
            global_seen_aux_ranges=trial_aux,
            include_sibling_raw=(len(selected_groups) == 0),
        )
        if not raw_src_txt:
            continue

        # Pre-render unfiltered relation text to size per-group budget, then re-verify against final clipped lines!
        cand_header = f"\n## 候选 `{grp.test_id}` (定义行 {grp.decorator_start_line}-{grp.end_lineno})\n"
        rel_txt_est, _ = _render_fact_lines(grp)
        per_group_cap = max(1600, (max_bytes - len(s_header.encode("utf-8")) - 140) // max(1, max_groups))
        overhead_bytes = len(cand_header.encode("utf-8")) + len(rel_txt_est.encode("utf-8")) + 80
        max_raw_bytes = max(500, per_group_cap - overhead_bytes)
        if len(raw_src_txt.encode("utf-8")) > max_raw_bytes:
            kept_lines: list[str] = []
            used_b = 0
            for rln in raw_src_txt.splitlines():
                lb = len((rln + "\n").encode("utf-8"))
                if used_b + lb > max_raw_bytes - 36:
                    kept_lines.append("  ...  | (snippet capped for 4-group 8KiB budget)")
                    break
                kept_lines.append(rln)
                used_b += lb
            raw_src_txt = "\n".join(kept_lines)

        # Compute exact post-truncation rendered line map and re-render relations strictly against visible lines
        trial_rendered = {k: set(v) for k, v in global_rendered_lines.items()}
        grp_ranges = _extract_rendered_lines_map(raw_src_txt, trial_rendered)
        rel_txt, clipped_refs = _render_fact_lines(grp, rendered_lines_by_path=trial_rendered)

        l_entry = f"{cand_header}### 关联源码\n````python\n{raw_src_txt}\n````\n"
        s_entry = f"{cand_header}### 静态提取关系\n````text\n{rel_txt}\n````\n### 关联源码\n````python\n{raw_src_txt}\n````\n"

        s_entry_bytes = len(s_entry.encode("utf-8"))
        if s_used + s_entry_bytes > max_bytes:
            if len(selected_groups) == 0:
                budget_for_raw = max(600, max_bytes - s_used - len(cand_header.encode("utf-8")) - len(rel_txt.encode("utf-8")) - 130)
                trimmed_raw = raw_src_txt.encode("utf-8")[:budget_for_raw].decode("utf-8", errors="ignore")
                trial_rendered = {k: set(v) for k, v in global_rendered_lines.items()}
                grp_ranges = _extract_rendered_lines_map(trimmed_raw, trial_rendered)
                rel_txt, clipped_refs = _render_fact_lines(grp, rendered_lines_by_path=trial_rendered)
                l_entry = f"{cand_header}### 关联源码\n````python\n{trimmed_raw}\n````\n"
                s_entry = f"{cand_header}### 静态提取关系\n````text\n{rel_txt}\n````\n### 关联源码\n````python\n{trimmed_raw}\n````\n"
                s_entry_bytes = len(s_entry.encode("utf-8"))
                if s_used + s_entry_bytes <= max_bytes:
                    selected_groups.append(grp)
                    global_seen_aux = trial_aux
                    global_rendered_lines = trial_rendered
                    s_blocks.append(s_entry)
                    l_blocks.append(l_entry)
                    l_raw_blocks.append(trimmed_raw)
                    s_raw_blocks.append(trimmed_raw)
                    shared_spans.extend(spans)
                    rendered_ranges_all.extend(grp_ranges)
                    all_unrendered_refs.extend(clipped_refs)
                    s_used += s_entry_bytes
                trunc_reason = "single_group_trimmed_to_byte_cap"
            else:
                trunc_reason = "max_bytes_8192_cap_reached"
            break

        selected_groups.append(grp)
        global_seen_aux = trial_aux
        global_rendered_lines = trial_rendered
        s_blocks.append(s_entry)
        l_blocks.append(l_entry)
        l_raw_blocks.append(raw_src_txt)
        s_raw_blocks.append(raw_src_txt)
        shared_spans.extend(spans)
        rendered_ranges_all.extend(grp_ranges)
        all_unrendered_refs.extend(clipped_refs)
        s_used += s_entry_bytes

    omitted = max(0, len(ordered_groups) - len(selected_groups))
    footer = f"\n(静态候选池共 {len(ordered_groups)} 个深度检查方法，当前完整展示 {len(selected_groups)} 个，省略 {omitted} 个)\n"
    if s_used + len(footer.encode("utf-8")) <= max_bytes:
        s_blocks.append(footer)
        l_blocks.append(footer)

    s_final = "".join(s_blocks)
    l_final = "".join(l_blocks)
    shared_sha = hashlib.sha256(
        "\n".join(f"{sp['path']}:{sp['start_line']}-{sp['end_line']}:{sp['file_sha256']}" for sp in shared_spans).encode("utf-8")
    ).hexdigest()
    l_rendered_sha = hashlib.sha256("\n---\n".join(l_raw_blocks).encode("utf-8")).hexdigest()
    s_rendered_sha = hashlib.sha256("\n---\n".join(s_raw_blocks).encode("utf-8")).hexdigest()

    displayed_ids = [g.test_id for g in selected_groups]
    aligned_trigger = evaluate_v51_trigger(bundle, p0_list, allowed_candidate_ids=set(displayed_ids))

    return RenderedEvidencePair(
        task_id=bundle.task_id,
        displayed_candidate_ids=displayed_ids,
        omitted_candidate_count=omitted,
        truncation_reason=trunc_reason,
        shared_source_spans=shared_spans,
        shared_source_sha256=shared_sha,
        rendered_line_ranges=rendered_ranges_all,
        rendered_source_blocks_sha256=s_rendered_sha,
        l_rendered_source_sha256=l_rendered_sha,
        s_rendered_source_sha256=s_rendered_sha,
        unrendered_fact_refs=all_unrendered_refs,
        l_text=l_final,
        s_text=s_final,
        l_bytes=len(l_final.encode("utf-8")),
        s_bytes=len(s_final.encode("utf-8")),
        trigger_decision=aligned_trigger,
        pre_display_trigger=pre_display_trigger,
    )
