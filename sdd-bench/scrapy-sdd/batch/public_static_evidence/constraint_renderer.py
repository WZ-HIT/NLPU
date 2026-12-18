"""Five-arm deterministic prompt constraint renderer for v5.1.5 T9b (`R / L / S / S+Repo / S+Repo+CS`).

Strict architectural invariants:
1. Five arms share IDENTICAL task prompt, sealed P0 draft, tools, and output format:
   - `R`: free review (empty additional static evidence block)
   - `L`: ordered `locations` table ONLY (byte-identical to T6b `locations_sha256`)
   - `S`: `L`'s exact `locations` + base `relations` (packed within reserved base budget)
   - `S+Repo`: `S`'s exact `locations` + `S`'s exact base `relations` + frozen-template Repo structural facts
   - `S+Repo+CS`: `S+Repo`'s exact bytes + frozen-template conditional check questions (`Q1 [F1]. ...`)
2. Unique fact source: T9a.2 verified v2 `t9a-comparisons.jsonl` + `t9a-heuristics.jsonl` + T8 `fact-refs.jsonl`.
   - Round-1 facts cover ONLY: input organization, single-method assertion ops, local vs shared helper/callback
     ownership, and structural differences (NEVER claiming same behavior or same object!).
   - `H_ASSERT_MODE_VERIFIED_ORIGIN` templates are explicitly DISABLED in Round 1.
3. Zero source snippets, zero free-text prose, zero benchmark repository hardcoding, zero gold labels.
4. Strict UTF-8 byte budget (`DEFAULT_TOTAL_MAX_BYTES = 8192`):
   - Layered append reserves `DEFAULT_BASE_S_MAX_BYTES = 5120` for `L + base relations`, leaving
     `3072` bytes for Repo facts + CS questions so `S`, `S+Repo`, `S+Repo+CS` share exact byte prefixes.
   - If a comparison's required facts cannot fit, omits the entire comparison AND any dependent question.
   - If no Repo facts (or no CS questions) fit, reuses exact previous layer's bytes (`no_delta_reuse = True`).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from typing import Any

from .location_renderer import (
    UNIFIED_CAUTION_TEXT,
    UNIFIED_SECTION_HEADING,
    canonical_json_str,
    sha256_canonical,
)

from .testing_heuristics import REQUIRED_FACT_TEMPLATES_BY_CLAUSE

CONSTRAINT_RENDERER_VERSION = "v515-constraint-renderer-v2"
FIVE_ARMS: tuple[str, ...] = ("R", "L", "S", "S+Repo", "S+Repo+CS")

DEFAULT_TOTAL_MAX_BYTES = 8_192
DEFAULT_BASE_S_MAX_BYTES = 5_120
DEFAULT_MAX_QUESTIONS = 2

REPO_FACTS_SUBHEADING = "### Repository Structural Facts"
CS_QUESTIONS_SUBHEADING = "### Conditional Verification Questions"

# Explicitly disabled templates in Round 1 (verified_origin_pair_rate == 0%)
DISABLED_ROUND1_TEMPLATES: frozenset[str] = frozenset({
    "H_ASSERT_MODE_VERIFIED_ORIGIN",
})

# Frozen v2 English question templates keyed strictly by T9b.1 v3 `clause_id`
# - Splits static parameter table vs explicit input list (never calls lists/loops "this table" or assumes expected-output columns!)
# - Retains explicit "no change needed" option on every question!
FROZEN_QUESTION_TEXT_BY_CLAUSE: dict[str, str] = {
    "CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE": (
        "Does the requested case fit this static parameter table's input dimensions, "
        "require a separate test, or require no change to this test?"
    ),
    "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE": (
        "Does the requested case fit this explicit input list, "
        "require a separate test, or require no change to this test?"
    ),
    "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES": (
        "Do both static parameter tables cover distinct aspects of the requested change, "
        "does only one apply, or is no change needed?"
    ),
    "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP": (
        "Check whether the requested case applies to the static parameter table, "
        "the dynamic or loop-based test, both, or neither."
    ),
    "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_UNPARAMETRIZED_BODY": (
        "Check whether the requested change applies to the static parameter table, "
        "the unparameterized test, both, or neither."
    ),
    "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP": (
        "Inspect the shared helper or callback definition to verify whether the requested "
        "change alters its checked behavior or requires no change."
    ),
    "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK": (
        "Inspect both the local assertion and the shared helper or callback definition "
        "to determine which test's checked behavior is affected, or whether neither needs updating."
    ),
}

_INPUT_ORG_LABEL: dict[str, str] = {
    "static_parametrize": "a static parameter table",
    "dynamic_parametrize": "a dynamic parameter table",
    "explicit_input_list": "an explicit input list",
    "dynamic_input_loop": "a dynamic input loop",
    "no_detected_table_or_loop": "no detected local parameter table or loop",
}

_OWNERSHIP_LABEL: dict[str, str] = {
    "local_only": "local",
    "shared_helper_only": "shared-helper",
    "local_and_shared_helper": "mixed local and shared-helper",
    "callback_assisted": "callback-assisted",
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fmt_lines(ref: dict[str, Any]) -> str:
    sl = int(ref["start_line"])
    el = int(ref["end_line"])
    return f"line {sl}" if sl == el else f"lines {sl}-{el}"


def _fmt_ref_span(ref_ids: list[str], refs_by_id: dict[str, dict[str, Any]]) -> str:
    spans: list[str] = []
    for rid in ref_ids:
        r = refs_by_id.get(rid)
        if r is not None:
            sp = _fmt_lines(r)
            if sp not in spans:
                spans.append(sp)
    return ", ".join(spans[:2]) if spans else "line ?"


def _build_repo_fact_entries(
    *,
    comparison_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Build deterministic frozen-template Repo fact entries (`F1`, `F2`, ...) from v2 `comparison_bundle`.

    Returns `(fact_entries, fact_id_to_f_num)`.
    Each entry is strictly structured so T9d can independently re-render its exact bytes.
    """
    entries: list[dict[str, Any]] = []
    fact_id_to_fnum: dict[str, int] = {}

    def _push(
        *,
        source_fact_id: str,
        template_id: str,
        candidate_indices: list[int],
        ref_ids: list[str],
        body: str,
    ) -> int:
        f_num = len(entries) + 1
        line = f"F{f_num}. {body}"
        entries.append({
            "f_num": f_num,
            "f_label": f"F{f_num}",
            "source_fact_id": source_fact_id,
            "template_id": template_id,
            "candidate_indices": list(candidate_indices),
            "ref_ids": list(dict.fromkeys(ref_ids)),
            "rendered_line": line,
        })
        if source_fact_id not in fact_id_to_fnum:
            fact_id_to_fnum[source_fact_id] = f_num
        return f_num

    # 1. Single-candidate structural facts (input organization, local assertions, ownership)
    for sf in comparison_bundle.get("single_candidate_facts") or []:
        c = int(sf["candidate"])
        fid = str(sf["fact_id"])
        all_rids = list(sf.get("ref_ids") or [])
        org = str(sf.get("input_org_kind") or "no_detected_table_or_loop")

        # Input organization fact (when present)
        param_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
        exp_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "explicit_input_list"]
        dyn_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "dynamic_input_loop"]

        if org == "static_parametrize" and param_rids:
            d_cnt = int(sf.get("parametrize_decorator_count") or len(param_rids))
            rows = int(sf["parametrize_max_rows_known"])
            span = _fmt_ref_span(param_rids, fact_refs_by_id)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_STATIC_PARAM",
                candidate_indices=[c],
                ref_ids=param_rids,
                body=f"Candidate {c} has {d_cnt} static parameter table(s) with up to {rows} row(s). [L{c}, {span}]",
            )
        elif org == "dynamic_parametrize" and param_rids:
            span = _fmt_ref_span(param_rids, fact_refs_by_id)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_DYNAMIC_PARAM",
                candidate_indices=[c],
                ref_ids=param_rids,
                body=f"Candidate {c} uses a dynamic parameter table (row count unknown). [L{c}, {span}]",
            )
        elif org == "explicit_input_list" and exp_rids:
            cnt = int(sf.get("explicit_list_count") or len(exp_rids))
            mlen = int(sf["explicit_list_max_len"])
            span = _fmt_ref_span(exp_rids, fact_refs_by_id)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_EXPLICIT_LIST",
                candidate_indices=[c],
                ref_ids=exp_rids,
                body=f"Candidate {c} iterates over {cnt} explicit input list(s) with up to {mlen} item(s). [L{c}, {span}]",
            )
        elif org == "dynamic_input_loop" and dyn_rids:
            span = _fmt_ref_span(dyn_rids, fact_refs_by_id)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_DYNAMIC_LOOP",
                candidate_indices=[c],
                ref_ids=dyn_rids,
                body=f"Candidate {c} iterates over a dynamic input loop (length unknown). [L{c}, {span}]",
            )

        # Single-method assertion ops
        assert_rids = [
            r for r in all_rids
            if (fact_refs_by_id.get(r) or {}).get("fact_kind") in ("assertion", "exact_count_assertion")
        ]
        if sf.get("has_local_assertion") and assert_rids:
            kinds_str = ", ".join(sorted(sf.get("assert_kinds") or []))
            acnt = int(sf.get("assertion_count") or len(assert_rids))
            span = _fmt_ref_span(assert_rids, fact_refs_by_id)
            _push(
                source_fact_id=fid,
                template_id="F_ASSERT_OPS",
                candidate_indices=[c],
                ref_ids=assert_rids[:2],
                body=f"Candidate {c} has {acnt} local assertion(s) ({kinds_str}). [L{c}, {span}]",
            )

        # Shared helper / callback ownership (emit one F line per asserting helper/callback so 1-to-many refs are complete!)
        own = str(sf.get("ownership_mode") or "unresolved_or_none")
        assert_helpers = [h for h in (sf.get("shared_helpers") or []) if h.get("helper_has_assertion")]
        assert_cbs = [cb for cb in (sf.get("callback_paths") or []) if cb.get("callback_has_assertion")]
        if own == "shared_helper_only" and assert_helpers:
            for h_item in assert_helpers:
                cs_s = _fmt_ref_span([h_item["callsite_ref_id"]], fact_refs_by_id)
                df_s = _fmt_ref_span([h_item["definition_ref_id"]], fact_refs_by_id)
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_SHARED",
                    candidate_indices=[c],
                    ref_ids=[h_item["callsite_ref_id"], h_item["definition_ref_id"]],
                    body=f"Candidate {c} delegates assertions to shared helper {h_item['helper_name']}. [L{c}, call {cs_s}, def {df_s}]",
                )
        elif own == "local_and_shared_helper" and assert_rids and (assert_helpers or assert_cbs):
            for h_item in assert_helpers:
                cs_s = _fmt_ref_span([h_item["callsite_ref_id"]], fact_refs_by_id)
                df_s = _fmt_ref_span([h_item["definition_ref_id"]], fact_refs_by_id)
                loc_s = _fmt_ref_span(assert_rids[:1], fact_refs_by_id)
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_MIXED",
                    candidate_indices=[c],
                    ref_ids=[assert_rids[0], h_item["callsite_ref_id"], h_item["definition_ref_id"]],
                    body=f"Candidate {c} combines local assertions ({loc_s}) with shared helper {h_item['helper_name']} (call {cs_s}, def {df_s}). [L{c}]",
                )
        elif own == "callback_assisted" and assert_cbs:
            for cb_item in assert_cbs:
                cs_s = _fmt_ref_span([cb_item["callsite_ref_id"]], fact_refs_by_id)
                df_s = _fmt_ref_span([cb_item["definition_ref_id"]], fact_refs_by_id)
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_CALLBACK",
                    candidate_indices=[c],
                    ref_ids=[cb_item["callsite_ref_id"], cb_item["definition_ref_id"]],
                    body=f"Candidate {c} verifies assertions via callback {cb_item['callback_name']}. [L{c}, call {cs_s}, def {df_s}]",
                )

    # 2. Structural pairwise differences (strictly NO same-behavior or same-object claims!)
    for cmp_obj in comparison_bundle.get("pairwise_comparisons") or []:
        ckind = str(cmp_obj.get("comparison_kind") or "")
        if ckind in ("assertion_mode_verified_origin_diff", "exact_count_verified_origin_diff"):
            # Explicitly disabled in Round 1
            continue
        fid = str(cmp_obj["fact_id"])
        ca, cb = int(cmp_obj["cand_a"]), int(cmp_obj["cand_b"])
        rids = list(cmp_obj.get("ref_ids") or [])
        tid_a = ""
        tid_b = ""
        disp = list(comparison_bundle.get("displayed_candidate_ids") or [])
        if len(disp) >= max(ca, cb):
            tid_a, tid_b = disp[ca - 1], disp[cb - 1]
        rids_a = [r for r in rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_a] if tid_a else rids[:1]
        rids_b = [r for r in rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_b] if tid_b else rids[1:2]
        la = _fmt_ref_span(rids_a, fact_refs_by_id)
        lb = _fmt_ref_span(rids_b, fact_refs_by_id)

        if ckind == "case_organization_diff":
            rel = str(cmp_obj.get("case_org_relation") or "")
            ia = str(cmp_obj.get("cand_a_input_org_kind") or "")
            ib = str(cmp_obj.get("cand_b_input_org_kind") or "")
            ra = cmp_obj.get("cand_a_parametrize_max_rows")
            rb = cmp_obj.get("cand_b_parametrize_max_rows")
            if rel == "both_static_parametrize_diff_rows":
                _push(
                    source_fact_id=fid,
                    template_id="F_CMP_TWO_STATIC_PARAM",
                    candidate_indices=[ca, cb],
                    ref_ids=rids,
                    body=f"Candidate {ca} ({ra} rows) and Candidate {cb} ({rb} rows) have static parameter tables of different sizes. [L{ca} {la}, L{cb} {lb}]",
                )
            elif rel == "static_parametrize_vs_dynamic_or_loop":
                if ia == "static_parametrize":
                    s_c, s_r, s_l, o_c, o_k, o_l = ca, ra, la, cb, ib, lb
                else:
                    s_c, s_r, s_l, o_c, o_k, o_l = cb, rb, lb, ca, ia, la
                _push(
                    source_fact_id=fid,
                    template_id="F_CMP_PARAM_VS_DYN",
                    candidate_indices=[ca, cb],
                    ref_ids=rids,
                    body=f"Candidate {s_c} has a static parameter table ({s_r} rows) while Candidate {o_c} uses {_INPUT_ORG_LABEL.get(o_k, o_k)}. [L{s_c} {s_l}, L{o_c} {o_l}]",
                )
            elif rel == "static_parametrize_vs_unparametrized_body":
                if ia == "static_parametrize":
                    s_c, s_r, s_l, o_c, o_l = ca, ra, la, cb, lb
                else:
                    s_c, s_r, s_l, o_c, o_l = cb, rb, lb, ca, la
                _push(
                    source_fact_id=fid,
                    template_id="F_CMP_PARAM_VS_UNPARAM",
                    candidate_indices=[ca, cb],
                    ref_ids=rids,
                    body=f"Candidate {s_c} has a static parameter table ({s_r} rows) while Candidate {o_c} has no detected local parameter table or loop. [L{s_c} {s_l}, L{o_c} {o_l}]",
                )
        elif ckind == "check_ownership_diff":
            ma = _OWNERSHIP_LABEL.get(str(cmp_obj.get("cand_a_ownership_mode") or ""), "other")
            mb = _OWNERSHIP_LABEL.get(str(cmp_obj.get("cand_b_ownership_mode") or ""), "other")
            _push(
                source_fact_id=fid,
                template_id="F_CMP_OWNERSHIP",
                candidate_indices=[ca, cb],
                ref_ids=rids,
                body=f"Candidate {ca} uses {ma} assertions while Candidate {cb} uses {mb} assertions. [L{ca} {la}, L{cb} {lb}]",
            )

    return entries, fact_id_to_fnum


def _format_base_block(json_str: str) -> str:
    return f"{UNIFIED_SECTION_HEADING}\n\n{UNIFIED_CAUTION_TEXT}\n\n```json\n{json_str}\n```"


@dataclass
class FiveArmRenderResult:
    model: str
    task_id: str
    ranker: str
    k: int
    max_bytes: int
    base_s_max_bytes: int
    locations_sha256: str
    base_relations_sha256: str
    arm_texts: dict[str, str]
    arm_bytes: dict[str, int]
    arm_sha256: dict[str, str]
    section_offsets: dict[str, dict[str, tuple[int, int]]]
    rendered_repo_facts: list[dict[str, Any]]
    rendered_cs_questions: list[dict[str, Any]]
    available_cs_questions_count: int
    omitted_repo_facts_count: int
    omitted_cs_questions_count: int
    repo_fallback_reason: str | None
    cs_fallback_reason: str | None
    audit_errors: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def render_five_arm_evidence_blocks(
    *,
    model: str,
    task_id: str,
    ranker: str,
    k: int,
    locations: list[dict[str, Any]],
    base_relations: list[dict[str, Any]],
    comparison_bundle: dict[str, Any],
    heuristics_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
    total_max_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
    base_s_max_bytes: int = DEFAULT_BASE_S_MAX_BYTES,
    max_questions: int = DEFAULT_MAX_QUESTIONS,
) -> FiveArmRenderResult:
    """Render deterministic `R / L / S / S+Repo / S+Repo+CS` evidence blocks with exact byte-prefix sharing."""
    audit_errors: list[str] = []
    loc_sha = sha256_canonical(locations)

    # 1. R: always empty additional evidence block
    r_text = ""

    # If locations is empty, all 5 arms share empty block
    if not locations:
        empty_sha = _sha256_text("")
        return FiveArmRenderResult(
            model=model,
            task_id=task_id,
            ranker=ranker,
            k=k,
            max_bytes=total_max_bytes,
            base_s_max_bytes=base_s_max_bytes,
            locations_sha256=loc_sha,
            base_relations_sha256=sha256_canonical([]),
            arm_texts={a: "" for a in FIVE_ARMS},
            arm_bytes={a: 0 for a in FIVE_ARMS},
            arm_sha256={a: empty_sha for a in FIVE_ARMS},
            section_offsets={a: {} for a in FIVE_ARMS},
            rendered_repo_facts=[],
            rendered_cs_questions=[],
            available_cs_questions_count=0,
            omitted_repo_facts_count=0,
            omitted_cs_questions_count=0,
            repo_fallback_reason="empty_locations",
            cs_fallback_reason="empty_locations",
            audit_errors=audit_errors,
        )

    # 2. L: exact ordered locations payload
    l_payload = {"locations": locations}
    l_json = canonical_json_str(l_payload)
    l_text = _format_base_block(l_json)
    if len(l_text.encode("utf-8")) > total_max_bytes:
        audit_errors.append(f"L_exceeds_total_max_bytes:{len(l_text.encode('utf-8'))}>{total_max_bytes}")

    # 3. S: L's exact locations + base relations packed cleanly within `base_s_max_bytes` (reserving headroom for Repo+CS!)
    kept_rels: list[dict[str, Any]] = []
    for rel in base_relations:
        cand_rels = [*kept_rels, rel]
        cand_text = _format_base_block(canonical_json_str({"locations": locations, "relations": cand_rels}))
        if len(cand_text.encode("utf-8")) <= base_s_max_bytes:
            kept_rels = cand_rels
    s_payload = {"locations": locations, "relations": kept_rels} if kept_rels else {"locations": locations}
    s_json = canonical_json_str(s_payload)
    s_text = _format_base_block(s_json)
    base_rel_sha = sha256_canonical(kept_rels)

    # 4. S+Repo: append frozen-template Repo structural facts strictly within `total_max_bytes`
    if heuristics_bundle.get("blocked_by_audit_errors") or comparison_bundle.get("audit_errors"):
        audit_errors.append("upstream_t9a2_audit_errors_blocked_enhancement")
        repo_entries: list[dict[str, Any]] = []
        fid_to_fnum: dict[str, int] = {}
        repo_fb = "audit_blocked"
        cs_fb = "audit_blocked"
    else:
        repo_entries, fid_to_fnum = _build_repo_fact_entries(
            comparison_bundle=comparison_bundle,
            fact_refs_by_id=fact_refs_by_id,
        )
        repo_fb = None
        cs_fb = None

    # Reserve ~512 bytes for CS questions when packing Repo facts so CS is not starved!
    cs_reserve = 512 if (not heuristics_bundle.get("fallback_to_previous_layer") and not audit_errors) else 0
    repo_budget_cap = max(len(s_text.encode("utf-8")), total_max_bytes - cs_reserve)

    rendered_repo: list[dict[str, Any]] = []
    omitted_repo = 0
    repo_header = f"\n\n{REPO_FACTS_SUBHEADING}\n"
    cur_repo_block = ""

    for entry in repo_entries:
        cand_block = (repo_header + "\n".join([*(e["rendered_line"] for e in rendered_repo), entry["rendered_line"]]))
        if len((s_text + cand_block).encode("utf-8")) <= repo_budget_cap:
            rendered_repo.append(entry)
            cur_repo_block = cand_block
        else:
            omitted_repo += 1

    if rendered_repo:
        s_repo_text = s_text + cur_repo_block
    else:
        s_repo_text = s_text
        if repo_fb is None:
            repo_fb = "budget_fallback" if repo_entries else "natural_fallback"

    # 5. S+Repo+CS: T9b.1 strict 1-to-many F-line matching by (candidate_indices, source_fact_id, required_fact_templates, ref_ids)!
    available_questions: list[dict[str, Any]] = []
    if not audit_errors and not heuristics_bundle.get("blocked_by_audit_errors"):
        for d in heuristics_bundle.get("directives") or []:
            tpl_id = str(d.get("template_id") or "")
            cl_id = str(d.get("clause_id") or "")
            if tpl_id in DISABLED_ROUND1_TEMPLATES:
                audit_errors.append(f"disabled_round1_template_encountered:{tpl_id}")
                continue
            q_text = FROZEN_QUESTION_TEXT_BY_CLAUSE.get(cl_id)
            if not q_text:
                audit_errors.append(f"unknown_clause_id:{cl_id}")
                continue

            req_templates = set(d.get("required_fact_templates") or REQUIRED_FACT_TEMPLATES_BY_CLAUSE.get(cl_id) or ())
            req_fids = set(d.get("fact_ids") or [])
            req_cands = list(d.get("candidate_indices") or [])
            req_refs = list(d.get("ref_ids") or [])
            req_refs_set = set(req_refs)
            if not req_templates or not req_fids or not req_refs_set:
                continue

            # Find ALL rendered F lines matching (source_fact_id, candidate_indices, required_fact_templates)
            matched_f_entries = [
                e for e in rendered_repo
                if e["source_fact_id"] in req_fids
                and e["candidate_indices"] == req_cands
                and e["template_id"] in req_templates
            ]
            if not matched_f_entries:
                # Required F line type was omitted by budget or not produced -> omit question cleanly!
                continue

            # Verify that the union of matched F lines' ref_ids covers 100% of minimal necessary `req_refs`!
            covered_refs: set[str] = set()
            for e in matched_f_entries:
                covered_refs.update(e.get("ref_ids") or [])
            if not req_refs_set.issubset(covered_refs):
                # Necessary ref missing from rendered F lines -> omit question cleanly (NEVER drop refs to pass!)
                continue

            # For helper/callback ownership questions, verify paired callsite+definition refs exist in matched F lines
            if cl_id in ("CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP", "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK"):
                f_ref_objs = [fact_refs_by_id[r] for r in covered_refs if r in fact_refs_by_id]
                h_cs = {str(r.get("detail") or "") for r in f_ref_objs if r.get("fact_kind") == "helper_callsite"}
                h_df = {str(r.get("detail") or "") for r in f_ref_objs if r.get("fact_kind") == "helper_definition"}
                cb_cs = {str(r.get("detail") or "").split("->", 1)[-1] for r in f_ref_objs if r.get("fact_kind") == "callback_callsite" and "->" in str(r.get("detail") or "")}
                cb_df = {str(r.get("detail") or "") for r in f_ref_objs if r.get("fact_kind") == "callback_definition"}
                if not ((h_cs & h_df) or (cb_cs & cb_df)):
                    continue

            f_nums = [int(e["f_num"]) for e in matched_f_entries]
            f_refs_str = ", ".join(f"F{n}" for n in f_nums)
            available_questions.append({
                "directive_id": str(d["directive_id"]),
                "template_id": tpl_id,
                "clause_id": cl_id,
                "required_fact_templates": sorted(req_templates),
                "candidate_indices": req_cands,
                "fact_ids": list(d["fact_ids"]),
                "f_labels": [f"F{n}" for n in f_nums],
                "f_templates": [str(e["template_id"]) for e in matched_f_entries],
                "ref_ids": req_refs,
                "context_ref_ids": list(d.get("context_ref_ids") or []),
                "body": f"[{f_refs_str}]. {q_text}",
            })

    # Select up to `max_questions` distinct questions with candidate rotation & clause diversity
    rendered_cs: list[dict[str, Any]] = []
    omitted_cs = 0
    cs_header = f"\n\n{CS_QUESTIONS_SUBHEADING}\n"
    cur_cs_block = ""
    used_clauses: set[str] = set()
    used_cands: set[int] = set()

    # Order: prioritize distinct clause_ids and uncovered candidate indices first
    remaining = list(available_questions)
    ordered_q: list[dict[str, Any]] = []
    while remaining:
        best_i = 0
        best_key = (1, 1, 0)
        for i, q in enumerate(remaining):
            c_seen = 1 if q["clause_id"] in used_clauses else 0
            cand_seen = 1 if all(c in used_cands for c in q["candidate_indices"]) else 0
            key = (c_seen, cand_seen, i)
            if key < best_key:
                best_key = key
                best_i = i
        pick = remaining.pop(best_i)
        ordered_q.append(pick)
        used_clauses.add(pick["clause_id"])
        used_cands.update(pick["candidate_indices"])

    for q in ordered_q:
        if len(rendered_cs) >= max_questions:
            omitted_cs += 1
            continue
        q_num = len(rendered_cs) + 1
        q_line = f"Q{q_num} {q['body']}"
        cand_block = cs_header + "\n".join([*(x["rendered_line"] for x in rendered_cs), q_line])
        if len((s_repo_text + cand_block).encode("utf-8")) <= total_max_bytes:
            rendered_cs.append({**q, "q_num": q_num, "q_label": f"Q{q_num}", "rendered_line": q_line})
            cur_cs_block = cand_block
        else:
            omitted_cs += 1

    if rendered_cs:
        s_repo_cs_text = s_repo_text + cur_cs_block
    else:
        s_repo_cs_text = s_repo_text
        if cs_fb is None:
            cs_fb = "budget_fallback" if available_questions else "natural_fallback"

    arm_texts = {
        "R": r_text,
        "L": l_text,
        "S": s_text,
        "S+Repo": s_repo_text,
        "S+Repo+CS": s_repo_cs_text,
    }
    arm_bytes = {a: len(t.encode("utf-8")) for a, t in arm_texts.items()}
    arm_sha = {a: _sha256_text(t) for a, t in arm_texts.items()}

    # Compute exact UTF-8 byte offsets of every section for T9d independent re-render audit!
    def _byte_span(full: str, sub: str) -> tuple[int, int]:
        if not sub:
            return (0, 0)
        b_full = full.encode("utf-8")
        b_sub = sub.encode("utf-8")
        pos = b_full.find(b_sub)
        return (pos, pos + len(b_sub)) if pos >= 0 else (-1, -1)

    offsets: dict[str, dict[str, tuple[int, int]]] = {
        "R": {},
        "L": {"base_json": _byte_span(l_text, l_json)},
        "S": {"base_json": _byte_span(s_text, s_json)},
        "S+Repo": {
            "base_json": _byte_span(s_repo_text, s_json),
            "repo_facts": _byte_span(s_repo_text, cur_repo_block),
        },
        "S+Repo+CS": {
            "base_json": _byte_span(s_repo_cs_text, s_json),
            "repo_facts": _byte_span(s_repo_cs_text, cur_repo_block),
            "cs_questions": _byte_span(s_repo_cs_text, cur_cs_block),
        },
    }

    for a, b_len in arm_bytes.items():
        if b_len > total_max_bytes:
            audit_errors.append(f"arm_{a}_exceeds_total_max_bytes:{b_len}>{total_max_bytes}")
    if not s_repo_text.startswith(s_text):
        audit_errors.append("S+Repo_prefix_mismatch_with_S")
    if not s_repo_cs_text.startswith(s_repo_text):
        audit_errors.append("S+Repo+CS_prefix_mismatch_with_S+Repo")

    return FiveArmRenderResult(
        model=model,
        task_id=task_id,
        ranker=ranker,
        k=k,
        max_bytes=total_max_bytes,
        base_s_max_bytes=base_s_max_bytes,
        locations_sha256=loc_sha,
        base_relations_sha256=base_rel_sha,
        arm_texts=arm_texts,
        arm_bytes=arm_bytes,
        arm_sha256=arm_sha,
        section_offsets=offsets,
        rendered_repo_facts=rendered_repo,
        rendered_cs_questions=rendered_cs,
        available_cs_questions_count=len(available_questions),
        omitted_repo_facts_count=omitted_repo,
        omitted_cs_questions_count=omitted_cs,
        repo_fallback_reason=repo_fb,
        cs_fallback_reason=cs_fb,
        audit_errors=audit_errors,
    )
