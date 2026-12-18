"""Five-arm deterministic prompt constraint renderer for v5.1.5 T9b.2 (`R / L / S / S+Repo / S+Repo+CS`).

Strict architectural invariants:
1. Five arms share IDENTICAL task prompt, sealed P0 draft, tools, and output format:
   - `R`: free review (empty additional static evidence block)
   - `L`: ordered `locations` table ONLY (byte-identical to T6b `locations_sha256`)
   - `S`: `L`'s exact `locations` + base `relations` (packed within reserved base budget)
   - `S+Repo`: `S`'s exact `locations` + `S`'s exact base `relations` + frozen-template Repo structural facts
   - `S+Repo+CS`: `S+Repo`'s exact bytes + frozen-template conditional check questions (`Q1 [F1]. ...`)
2. Unique fact source: T9a.2 verified v2 `t9a-comparisons.jsonl` + `t9a-heuristics.jsonl` + T8 `fact-refs.jsonl`.
   - Minimal necessary refs (`necessary_ref_ids`) are determined strictly from the structured object
     BEFORE formatting or budget packing, and saved separately from `context_ref_ids` and `displayed_ref_ids`.
   - Every necessary ref's exact line span (`line X` or `lines X-Y`, plus cross-file path when applicable)
     MUST be visibly rendered on the owning candidate's side without `[:2]` truncation.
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
import re
from typing import Any

from .location_renderer import (
    UNIFIED_CAUTION_TEXT,
    UNIFIED_SECTION_HEADING,
    canonical_json_str,
    sha256_canonical,
)

from .testing_heuristics import REQUIRED_FACT_TEMPLATES_BY_CLAUSE

CONSTRAINT_RENDERER_VERSION = "v515-constraint-renderer-v3"
FIVE_ARMS: tuple[str, ...] = ("R", "L", "S", "S+Repo", "S+Repo+CS")

DEFAULT_TOTAL_MAX_BYTES = 8_192
DEFAULT_BASE_S_MAX_BYTES = 5_120
DEFAULT_MAX_QUESTIONS = 2
ALLOWED_QUESTION_POLICIES: frozenset[str] = frozenset({
    "q0_rotate_2",
    "q1_rotate_4",
    "q2_public_balanced_2",
    "q3_public_balanced_2_uncapped",
})

REPO_FACTS_SUBHEADING = "### Repository Structural Facts"
CS_QUESTIONS_SUBHEADING = "### Conditional Verification Questions"

# Explicitly disabled templates in Round 1 (verified_origin_pair_rate == 0%)
DISABLED_ROUND1_TEMPLATES: frozenset[str] = frozenset({
    "H_ASSERT_MODE_VERIFIED_ORIGIN",
})

# Frozen v2/v3 English question templates keyed strictly by `clause_id`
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

ALLOWED_F_TEMPLATES: frozenset[str] = frozenset({
    "F_INPUT_STATIC_PARAM",
    "F_INPUT_DYNAMIC_PARAM",
    "F_INPUT_EXPLICIT_LIST",
    "F_INPUT_DYNAMIC_LOOP",
    "F_ASSERT_OPS",
    "F_OWNERSHIP_SHARED",
    "F_OWNERSHIP_MIXED",
    "F_OWNERSHIP_CALLBACK",
    "F_CMP_TWO_STATIC_PARAM",
    "F_CMP_PARAM_VS_DYN",
    "F_CMP_PARAM_VS_UNPARAM",
    "F_CMP_OWNERSHIP",
})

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

_LOCAL_ASSERT_KINDS: frozenset[str] = frozenset({"assertion", "exact_count_assertion"})


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_detail_kv(detail: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(detail or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _fmt_lines(ref: dict[str, Any]) -> str:
    sl = int(ref["start_line"])
    el = int(ref["end_line"])
    return f"line {sl}" if sl == el else f"lines {sl}-{el}"


def _fmt_ref_span_single(ref: dict[str, Any], cand_file_path: str = "") -> str:
    """Format one ref's exact line span, prefixing file_path when cross-file."""
    sp = _fmt_lines(ref)
    rfp = str(ref.get("file_path") or "")
    if cand_file_path and rfp and rfp != cand_file_path:
        return f"{rfp}:{sp}"
    return sp


def _fmt_all_necessary_spans(
    ref_ids: list[str],
    refs_by_id: dict[str, dict[str, Any]],
    cand_file_path: str = "",
) -> str:
    """Format ALL necessary ref spans (deduplicating identical spans, NEVER truncating with `[:2]`)."""
    spans: list[str] = []
    for rid in ref_ids:
        r = refs_by_id.get(rid)
        if r is not None:
            sp = _fmt_ref_span_single(r, cand_file_path=cand_file_path)
            if sp not in spans:
                spans.append(sp)
    return ", ".join(spans) if spans else "line ?"


def _select_static_param_necessary_refs(
    param_rids: list[str],
    max_rows: int | None,
    refs_by_id: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Determine minimal necessary `parametrize_table` ref(s) supporting `max_rows` strictly from structured data."""
    if not param_rids:
        return [], []
    if max_rows is not None:
        target_str = str(int(max_rows))
        for rid in param_rids:
            ref = refs_by_id.get(rid)
            if ref is not None and _parse_detail_kv(str(ref.get("detail") or "")).get("rows") == target_str:
                ctx = [r for r in param_rids if r != rid]
                return [rid], ctx
    return [param_rids[0]], list(param_rids[1:])


def _select_explicit_list_necessary_refs(
    exp_rids: list[str],
    max_len: int | None,
    refs_by_id: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Determine minimal necessary `explicit_input_list` ref supporting `max_len` strictly from structured data."""
    if not exp_rids:
        return [], []
    if max_len is not None:
        target_str = str(int(max_len))
        for rid in exp_rids:
            ref = refs_by_id.get(rid)
            if ref is not None and _parse_detail_kv(str(ref.get("detail") or "")).get("len") == target_str:
                ctx = [r for r in exp_rids if r != rid]
                return [rid], ctx
    return [exp_rids[0]], list(exp_rids[1:])


def _select_case_org_side_refs(
    *,
    org_kind: str,
    max_rows: int | None,
    max_len: int | None,
    side_rids: list[str],
    refs_by_id: dict[str, dict[str, Any]],
) -> tuple[list[str], list[str]]:
    """Determine minimal necessary ref(s) for one side of a case-organization fact/comparison."""
    if not side_rids:
        return [], []
    if org_kind == "static_parametrize":
        p_rids = [r for r in side_rids if (refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
        nec, _ = _select_static_param_necessary_refs(p_rids or side_rids, max_rows, refs_by_id)
        return nec, [r for r in side_rids if r not in nec]
    if org_kind == "dynamic_parametrize":
        p_rids = [r for r in side_rids if (refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
        for rid in p_rids:
            if _parse_detail_kv(str((refs_by_id.get(rid) or {}).get("detail") or "")).get("dynamic") == "True":
                return [rid], [r for r in side_rids if r != rid]
        nec = [p_rids[0]] if p_rids else [side_rids[0]]
        return nec, [r for r in side_rids if r not in nec]
    if org_kind == "explicit_input_list":
        e_rids = [r for r in side_rids if (refs_by_id.get(r) or {}).get("fact_kind") == "explicit_input_list"]
        nec, _ = _select_explicit_list_necessary_refs(e_rids or side_rids, max_len, refs_by_id)
        return nec, [r for r in side_rids if r not in nec]
    if org_kind == "dynamic_input_loop":
        d_rids = [r for r in side_rids if (refs_by_id.get(r) or {}).get("fact_kind") == "dynamic_input_loop"]
        nec = [d_rids[0]] if d_rids else [side_rids[0]]
        return nec, [r for r in side_rids if r not in nec]
    nec = [side_rids[0]]
    return nec, [r for r in side_rids if r not in nec]


def _find_first_verified_pair(
    *,
    kind: str,
    side_test_id: str,
    side_rids: list[str],
    paired_hint: list[dict[str, Any]] | None,
    refs_by_id: dict[str, dict[str, Any]],
) -> tuple[str, str, str] | None:
    """Find first complete `(name, callsite_ref_id, definition_ref_id)` for `side_test_id`."""
    cs_kind = "helper_callsite" if kind == "helper" else "callback_callsite"
    df_kind = "helper_definition" if kind == "helper" else "callback_definition"

    def _pair_matches(name: str, cs_rid: str, df_rid: str) -> bool:
        cs_r = refs_by_id.get(cs_rid)
        df_r = refs_by_id.get(df_rid)
        if cs_r is None or df_r is None:
            return False
        if cs_r.get("fact_kind") != cs_kind or df_r.get("fact_kind") != df_kind:
            return False
        if side_test_id and (str(cs_r.get("test_id") or "") != side_test_id or str(df_r.get("test_id") or "") != side_test_id):
            return False
        cs_det = str(cs_r.get("detail") or "")
        df_det = str(df_r.get("detail") or "")
        if kind == "helper":
            return bool(name) and cs_det == name and df_det == name
        return bool(name) and df_det == name and cs_det.endswith(f"->{name}")

    for item in paired_hint or []:
        ik = str(item.get("kind") or "")
        if ik and ik != kind:
            continue
        name = str(item.get("name") or item.get("helper_name") or item.get("callback_name") or "")
        cs_rid = str(item.get("callsite_ref_id") or "")
        df_rid = str(item.get("definition_ref_id") or "")
        if _pair_matches(name, cs_rid, df_rid):
            return name, cs_rid, df_rid

    # Fallback: scan side_rids directly for a matching (callsite, definition) pair on side_test_id
    cs_by_name: dict[str, str] = {}
    df_by_name: dict[str, str] = {}
    for rid in side_rids:
        ref = refs_by_id.get(rid)
        if ref is None:
            continue
        if side_test_id and str(ref.get("test_id") or "") != side_test_id:
            continue
        fk = str(ref.get("fact_kind") or "")
        det = str(ref.get("detail") or "")
        if fk == cs_kind:
            nm = det if kind == "helper" else (det.split("->", 1)[-1] if "->" in det else "")
            if nm and nm not in cs_by_name:
                cs_by_name[nm] = rid
        elif fk == df_kind:
            if det and det not in df_by_name:
                df_by_name[det] = rid
    for nm, cs_rid in cs_by_name.items():
        if nm in df_by_name:
            return nm, cs_rid, df_by_name[nm]
    return None


def _select_ownership_side_necessary_refs(
    *,
    mode: str,
    side_test_id: str,
    side_rids: list[str],
    paired_hint: list[dict[str, Any]] | None,
    refs_by_id: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], list[str], dict[str, Any]]:
    """Select minimal necessary refs for one side of an ownership fact/comparison strictly from structured data.

    Returns `(complete, necessary_ref_ids, context_ref_ids, parts)`.
    - `local_only`: 1 local assert ref
    - `shared_helper_only`: 1 complete `(helper_callsite, helper_definition)` pair
    - `callback_assisted`: 1 complete `(callback_callsite, callback_definition)` pair
    - `local_and_shared_helper`: 1 local assert ref + 1 complete helper/callback `(callsite, definition)` pair (3 refs!)
    """
    local_rids = [
        r for r in side_rids
        if (refs_by_id.get(r) or {}).get("fact_kind") in _LOCAL_ASSERT_KINDS
        and (not side_test_id or str((refs_by_id.get(r) or {}).get("test_id") or "") == side_test_id)
    ]

    if mode == "local_only":
        if not local_rids:
            return False, [], list(side_rids), {}
        nec = [local_rids[0]]
        return True, nec, [r for r in side_rids if r not in nec], {"local_ref_id": local_rids[0]}

    if mode == "shared_helper_only":
        pair = _find_first_verified_pair(
            kind="helper", side_test_id=side_test_id, side_rids=side_rids, paired_hint=paired_hint, refs_by_id=refs_by_id
        )
        if pair is None:
            return False, [], list(side_rids), {}
        nm, cs_rid, df_rid = pair
        nec = list(dict.fromkeys([cs_rid, df_rid]))
        return True, nec, [r for r in side_rids if r not in nec], {"pair_kind": "helper", "pair_name": nm, "callsite_ref_id": cs_rid, "definition_ref_id": df_rid}

    if mode == "callback_assisted":
        pair = _find_first_verified_pair(
            kind="callback", side_test_id=side_test_id, side_rids=side_rids, paired_hint=paired_hint, refs_by_id=refs_by_id
        )
        if pair is None:
            return False, [], list(side_rids), {}
        nm, cs_rid, df_rid = pair
        nec = list(dict.fromkeys([cs_rid, df_rid]))
        return True, nec, [r for r in side_rids if r not in nec], {"pair_kind": "callback", "pair_name": nm, "callsite_ref_id": cs_rid, "definition_ref_id": df_rid}

    if mode == "local_and_shared_helper":
        if not local_rids:
            return False, [], list(side_rids), {}
        pair = _find_first_verified_pair(
            kind="helper", side_test_id=side_test_id, side_rids=side_rids, paired_hint=paired_hint, refs_by_id=refs_by_id
        )
        pkind = "helper"
        if pair is None:
            pair = _find_first_verified_pair(
                kind="callback", side_test_id=side_test_id, side_rids=side_rids, paired_hint=paired_hint, refs_by_id=refs_by_id
            )
            pkind = "callback"
        if pair is None:
            return False, [], list(side_rids), {}
        nm, cs_rid, df_rid = pair
        nec = list(dict.fromkeys([local_rids[0], cs_rid, df_rid]))
        return True, nec, [r for r in side_rids if r not in nec], {
            "local_ref_id": local_rids[0],
            "pair_kind": pkind,
            "pair_name": nm,
            "callsite_ref_id": cs_rid,
            "definition_ref_id": df_rid,
        }

    return False, [], list(side_rids), {}


def _fmt_ownership_side(parts: dict[str, Any], refs_by_id: dict[str, dict[str, Any]], cand_file_path: str = "") -> str:
    """Format ALL minimal necessary refs for one ownership side (NO truncation; cross-file path preserved)."""
    segs: list[str] = []
    if parts.get("local_ref_id") and parts["local_ref_id"] in refs_by_id:
        segs.append(f"local {_fmt_ref_span_single(refs_by_id[parts['local_ref_id']], cand_file_path=cand_file_path)}")
    if parts.get("callsite_ref_id") and parts["callsite_ref_id"] in refs_by_id:
        segs.append(f"call {_fmt_ref_span_single(refs_by_id[parts['callsite_ref_id']], cand_file_path=cand_file_path)}")
    if parts.get("definition_ref_id") and parts["definition_ref_id"] in refs_by_id:
        segs.append(f"def {_fmt_ref_span_single(refs_by_id[parts['definition_ref_id']], cand_file_path=cand_file_path)}")
    return ", ".join(segs) if segs else "line ?"


def _build_repo_fact_entries(
    *,
    comparison_bundle: dict[str, Any],
    fact_refs_by_id: dict[str, dict[str, Any]],
    locations: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Build deterministic frozen-template Repo fact entries (`F1`, `F2`, ...) from v2 `comparison_bundle`.

    Determines `necessary_ref_ids` strictly from the structured object BEFORE formatting,
    storing `necessary_ref_ids`, `context_ref_ids`, and `displayed_ref_ids` separately.
    """
    entries: list[dict[str, Any]] = []
    fact_id_to_fnum: dict[str, int] = {}
    cand_path_by_idx: dict[int, str] = {}
    for i, loc in enumerate(locations or [], start=1):
        cand_path_by_idx[i] = str(loc.get("path") or "")

    def _push(
        *,
        source_fact_id: str,
        template_id: str,
        candidate_indices: list[int],
        necessary_ref_ids: list[str],
        context_ref_ids: list[str],
        displayed_ref_ids: list[str],
        body: str,
    ) -> int:
        f_num = len(entries) + 1
        line = f"F{f_num}. {body}"
        nec_clean = list(dict.fromkeys(necessary_ref_ids))
        disp_clean = list(dict.fromkeys(displayed_ref_ids))
        ctx_clean = [r for r in dict.fromkeys(context_ref_ids) if r not in nec_clean]
        entries.append({
            "f_num": f_num,
            "f_label": f"F{f_num}",
            "source_fact_id": source_fact_id,
            "template_id": template_id,
            "candidate_indices": list(candidate_indices),
            "necessary_ref_ids": nec_clean,
            "context_ref_ids": ctx_clean,
            "displayed_ref_ids": disp_clean,
            "ref_ids": nec_clean,
            "rendered_line": line,
        })
        if source_fact_id not in fact_id_to_fnum:
            fact_id_to_fnum[source_fact_id] = f_num
        return f_num

    # 1. Single-candidate structural facts (input organization, local assertions, ownership)
    for sf in comparison_bundle.get("single_candidate_facts") or []:
        c = int(sf["candidate"])
        fid = str(sf["fact_id"])
        tid = str(sf.get("test_id") or "")
        all_rids = list(sf.get("ref_ids") or [])
        org = str(sf.get("input_org_kind") or "no_detected_table_or_loop")
        cpath = cand_path_by_idx.get(c, "")

        # Input organization fact (minimal necessary ref supports reported row/item count!)
        param_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
        exp_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "explicit_input_list"]
        dyn_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "dynamic_input_loop"]

        if org == "static_parametrize" and param_rids:
            d_cnt = int(sf.get("parametrize_decorator_count") or len(param_rids))
            rows = int(sf["parametrize_max_rows_known"])
            nec_p, ctx_p = _select_static_param_necessary_refs(param_rids, rows, fact_refs_by_id)
            span = _fmt_all_necessary_spans(nec_p, fact_refs_by_id, cand_file_path=cpath)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_STATIC_PARAM",
                candidate_indices=[c],
                necessary_ref_ids=nec_p,
                context_ref_ids=ctx_p,
                displayed_ref_ids=nec_p,
                body=f"Candidate {c} has {d_cnt} static parameter table(s) with up to {rows} row(s). [L{c}, {span}]",
            )
        elif org == "dynamic_parametrize" and param_rids:
            nec_p, ctx_p = _select_case_org_side_refs(
                org_kind="dynamic_parametrize", max_rows=None, max_len=None, side_rids=param_rids, refs_by_id=fact_refs_by_id
            )
            span = _fmt_all_necessary_spans(nec_p, fact_refs_by_id, cand_file_path=cpath)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_DYNAMIC_PARAM",
                candidate_indices=[c],
                necessary_ref_ids=nec_p,
                context_ref_ids=ctx_p,
                displayed_ref_ids=nec_p,
                body=f"Candidate {c} uses a dynamic parameter table (row count unknown). [L{c}, {span}]",
            )
        elif org == "explicit_input_list" and exp_rids:
            cnt = int(sf.get("explicit_list_count") or len(exp_rids))
            mlen = int(sf["explicit_list_max_len"])
            nec_e, ctx_e = _select_explicit_list_necessary_refs(exp_rids, mlen, fact_refs_by_id)
            span = _fmt_all_necessary_spans(nec_e, fact_refs_by_id, cand_file_path=cpath)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_EXPLICIT_LIST",
                candidate_indices=[c],
                necessary_ref_ids=nec_e,
                context_ref_ids=ctx_e,
                displayed_ref_ids=nec_e,
                body=f"Candidate {c} iterates over {cnt} explicit input list(s) with up to {mlen} item(s). [L{c}, {span}]",
            )
        elif org == "dynamic_input_loop" and dyn_rids:
            nec_d = [dyn_rids[0]]
            ctx_d = list(dyn_rids[1:])
            span = _fmt_all_necessary_spans(nec_d, fact_refs_by_id, cand_file_path=cpath)
            _push(
                source_fact_id=fid,
                template_id="F_INPUT_DYNAMIC_LOOP",
                candidate_indices=[c],
                necessary_ref_ids=nec_d,
                context_ref_ids=ctx_d,
                displayed_ref_ids=nec_d,
                body=f"Candidate {c} iterates over a dynamic input loop (length unknown). [L{c}, {span}]",
            )

        # Single-method assertion ops
        assert_rids = [
            r for r in all_rids
            if (fact_refs_by_id.get(r) or {}).get("fact_kind") in _LOCAL_ASSERT_KINDS
        ]
        if sf.get("has_local_assertion") and assert_rids:
            kinds_str = ", ".join(sorted(sf.get("assert_kinds") or []))
            acnt = int(sf.get("assertion_count") or len(assert_rids))
            nec_a = assert_rids[:1]
            ctx_a = assert_rids[1:]
            span = _fmt_all_necessary_spans(nec_a, fact_refs_by_id, cand_file_path=cpath)
            _push(
                source_fact_id=fid,
                template_id="F_ASSERT_OPS",
                candidate_indices=[c],
                necessary_ref_ids=nec_a,
                context_ref_ids=ctx_a,
                displayed_ref_ids=nec_a,
                body=f"Candidate {c} has {acnt} local assertion(s) ({kinds_str}). [L{c}, {span}]",
            )

        # Shared helper / callback ownership (one F line per verified asserting helper/callback; cross-file path preserved!)
        own = str(sf.get("ownership_mode") or "unresolved_or_none")
        assert_helpers = [h for h in (sf.get("shared_helpers") or []) if h.get("helper_has_assertion")]
        assert_cbs = [cb for cb in (sf.get("callback_paths") or []) if cb.get("callback_has_assertion")]
        if own == "shared_helper_only" and assert_helpers:
            for h_item in assert_helpers:
                cs_rid, df_rid = str(h_item["callsite_ref_id"]), str(h_item["definition_ref_id"])
                if cs_rid not in fact_refs_by_id or df_rid not in fact_refs_by_id:
                    continue
                cs_s = _fmt_ref_span_single(fact_refs_by_id[cs_rid], cand_file_path=cpath)
                df_s = _fmt_ref_span_single(fact_refs_by_id[df_rid], cand_file_path=cpath)
                nec = [cs_rid, df_rid]
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_SHARED",
                    candidate_indices=[c],
                    necessary_ref_ids=nec,
                    context_ref_ids=[r for r in all_rids if r not in nec],
                    displayed_ref_ids=nec,
                    body=f"Candidate {c} delegates assertions to shared helper {h_item['helper_name']}. [L{c}, call {cs_s}, def {df_s}]",
                )
        elif own == "local_and_shared_helper" and assert_rids and (assert_helpers or assert_cbs):
            loc_rid = assert_rids[0]
            loc_s = _fmt_ref_span_single(fact_refs_by_id[loc_rid], cand_file_path=cpath)
            for h_item in assert_helpers:
                cs_rid, df_rid = str(h_item["callsite_ref_id"]), str(h_item["definition_ref_id"])
                if cs_rid not in fact_refs_by_id or df_rid not in fact_refs_by_id:
                    continue
                cs_s = _fmt_ref_span_single(fact_refs_by_id[cs_rid], cand_file_path=cpath)
                df_s = _fmt_ref_span_single(fact_refs_by_id[df_rid], cand_file_path=cpath)
                nec = [loc_rid, cs_rid, df_rid]
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_MIXED",
                    candidate_indices=[c],
                    necessary_ref_ids=nec,
                    context_ref_ids=[r for r in all_rids if r not in nec],
                    displayed_ref_ids=nec,
                    body=f"Candidate {c} combines local assertions ({loc_s}) with shared helper {h_item['helper_name']} (call {cs_s}, def {df_s}). [L{c}]",
                )
        elif own == "callback_assisted" and assert_cbs:
            for cb_item in assert_cbs:
                cs_rid, df_rid = str(cb_item["callsite_ref_id"]), str(cb_item["definition_ref_id"])
                if cs_rid not in fact_refs_by_id or df_rid not in fact_refs_by_id:
                    continue
                cs_s = _fmt_ref_span_single(fact_refs_by_id[cs_rid], cand_file_path=cpath)
                df_s = _fmt_ref_span_single(fact_refs_by_id[df_rid], cand_file_path=cpath)
                nec = [cs_rid, df_rid]
                _push(
                    source_fact_id=fid,
                    template_id="F_OWNERSHIP_CALLBACK",
                    candidate_indices=[c],
                    necessary_ref_ids=nec,
                    context_ref_ids=[r for r in all_rids if r not in nec],
                    displayed_ref_ids=nec,
                    body=f"Candidate {c} verifies assertions via callback {cb_item['callback_name']}. [L{c}, call {cs_s}, def {df_s}]",
                )

    # 2. Structural pairwise differences (strictly NO same-behavior or same-object claims!)
    disp = list(comparison_bundle.get("displayed_candidate_ids") or [])
    for cmp_obj in comparison_bundle.get("pairwise_comparisons") or []:
        ckind = str(cmp_obj.get("comparison_kind") or "")
        if ckind in ("assertion_mode_verified_origin_diff", "exact_count_verified_origin_diff"):
            continue
        fid = str(cmp_obj["fact_id"])
        ca, cb = int(cmp_obj["cand_a"]), int(cmp_obj["cand_b"])
        rids = list(cmp_obj.get("ref_ids") or [])
        tid_a = disp[ca - 1] if len(disp) >= ca else ""
        tid_b = disp[cb - 1] if len(disp) >= cb else ""
        path_a = cand_path_by_idx.get(ca, "")
        path_b = cand_path_by_idx.get(cb, "")
        rids_a = [r for r in rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_a] if tid_a else rids[:1]
        rids_b = [r for r in rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_b] if tid_b else rids[1:2]

        if ckind == "case_organization_diff":
            rel = str(cmp_obj.get("case_org_relation") or "")
            ia = str(cmp_obj.get("cand_a_input_org_kind") or "")
            ib = str(cmp_obj.get("cand_b_input_org_kind") or "")
            ra = cmp_obj.get("cand_a_parametrize_max_rows")
            rb = cmp_obj.get("cand_b_parametrize_max_rows")
            ea = cmp_obj.get("cand_a_explicit_list_max_len")
            eb = cmp_obj.get("cand_b_explicit_list_max_len")

            nec_a, ctx_a = _select_case_org_side_refs(
                org_kind=ia, max_rows=ra, max_len=ea, side_rids=rids_a, refs_by_id=fact_refs_by_id
            )
            nec_b, ctx_b = _select_case_org_side_refs(
                org_kind=ib, max_rows=rb, max_len=eb, side_rids=rids_b, refs_by_id=fact_refs_by_id
            )
            if not nec_a or not nec_b:
                continue
            la = _fmt_all_necessary_spans(nec_a, fact_refs_by_id, cand_file_path=path_a)
            lb = _fmt_all_necessary_spans(nec_b, fact_refs_by_id, cand_file_path=path_b)
            nec_both = list(dict.fromkeys([*nec_a, *nec_b]))
            ctx_both = [r for r in [*ctx_a, *ctx_b] if r not in nec_both]

            if rel == "both_static_parametrize_diff_rows":
                _push(
                    source_fact_id=fid,
                    template_id="F_CMP_TWO_STATIC_PARAM",
                    candidate_indices=[ca, cb],
                    necessary_ref_ids=nec_both,
                    context_ref_ids=ctx_both,
                    displayed_ref_ids=nec_both,
                    body=f"Candidate {ca} ({ra} rows) and Candidate {cb} ({rb} rows) have static parameter tables of different sizes. [L{ca} {la}; L{cb} {lb}]",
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
                    necessary_ref_ids=nec_both,
                    context_ref_ids=ctx_both,
                    displayed_ref_ids=nec_both,
                    body=f"Candidate {s_c} has a static parameter table ({s_r} rows) while Candidate {o_c} uses {_INPUT_ORG_LABEL.get(o_k, o_k)}. [L{s_c} {s_l}; L{o_c} {o_l}]",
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
                    necessary_ref_ids=nec_both,
                    context_ref_ids=ctx_both,
                    displayed_ref_ids=nec_both,
                    body=f"Candidate {s_c} has a static parameter table ({s_r} rows) while Candidate {o_c} has no detected local parameter table or loop. [L{s_c} {s_l}; L{o_c} {o_l}]",
                )
        elif ckind == "check_ownership_diff":
            mode_a = str(cmp_obj.get("cand_a_ownership_mode") or "")
            mode_b = str(cmp_obj.get("cand_b_ownership_mode") or "")
            ok_a, nec_a, ctx_a, parts_a = _select_ownership_side_necessary_refs(
                mode=mode_a,
                side_test_id=tid_a,
                side_rids=rids_a,
                paired_hint=list(cmp_obj.get("cand_a_paired_refs") or []),
                refs_by_id=fact_refs_by_id,
            )
            ok_b, nec_b, ctx_b, parts_b = _select_ownership_side_necessary_refs(
                mode=mode_b,
                side_test_id=tid_b,
                side_rids=rids_b,
                paired_hint=list(cmp_obj.get("cand_b_paired_refs") or []),
                refs_by_id=fact_refs_by_id,
            )
            if not (ok_a and ok_b):
                # Incomplete ownership pair on either side -> omit cleanly!
                continue
            la = _fmt_ownership_side(parts_a, fact_refs_by_id, cand_file_path=path_a)
            lb = _fmt_ownership_side(parts_b, fact_refs_by_id, cand_file_path=path_b)
            nec_both = list(dict.fromkeys([*nec_a, *nec_b]))
            ctx_both = [r for r in [*ctx_a, *ctx_b] if r not in nec_both]
            ma = _OWNERSHIP_LABEL.get(mode_a, "other")
            mb = _OWNERSHIP_LABEL.get(mode_b, "other")
            _push(
                source_fact_id=fid,
                template_id="F_CMP_OWNERSHIP",
                candidate_indices=[ca, cb],
                necessary_ref_ids=nec_both,
                context_ref_ids=ctx_both,
                displayed_ref_ids=nec_both,
                body=f"Candidate {ca} uses {ma} assertions while Candidate {cb} uses {mb} assertions. [L{ca} {la}; L{cb} {lb}]",
            )

    return entries, fact_id_to_fnum


def _determine_directive_necessary_refs(
    *,
    directive: dict[str, Any],
    sf_by_id: dict[str, dict[str, Any]],
    cmp_by_id: dict[str, dict[str, Any]],
    displayed_candidate_ids: list[str],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], list[str], str | None]:
    """Determine minimal necessary refs for a CS directive strictly from its structured source fact BEFORE rendering."""
    cl_id = str(directive.get("clause_id") or "")
    fids = list(directive.get("fact_ids") or [])
    raw_refs = list(directive.get("ref_ids") or [])
    raw_ctx = list(directive.get("context_ref_ids") or [])
    if not fids:
        return False, [], raw_ctx, "missing_source_fact_id"

    fid = fids[0]
    if fid in sf_by_id:
        sf = sf_by_id[fid]
        tid = str(sf.get("test_id") or "")
        all_rids = list(sf.get("ref_ids") or [])
        if cl_id == "CLAUSE_CHECK_STATIC_PARAM_TABLE_COVERAGE":
            p_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "parametrize_table"]
            nec, ctx = _select_static_param_necessary_refs(p_rids, sf.get("parametrize_max_rows_known"), fact_refs_by_id)
            if not nec:
                return False, [], [*ctx, *raw_ctx], "missing_static_param_ref"
            return True, nec, list(dict.fromkeys([*ctx, *raw_ctx])), None
        if cl_id == "CLAUSE_CHECK_EXPLICIT_LIST_COVERAGE":
            e_rids = [r for r in all_rids if (fact_refs_by_id.get(r) or {}).get("fact_kind") == "explicit_input_list"]
            nec, ctx = _select_explicit_list_necessary_refs(e_rids, sf.get("explicit_list_max_len"), fact_refs_by_id)
            if not nec:
                return False, [], [*ctx, *raw_ctx], "missing_explicit_list_ref"
            return True, nec, list(dict.fromkeys([*ctx, *raw_ctx])), None
        if cl_id == "CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP":
            mode = str(sf.get("ownership_mode") or "")
            hint: list[dict[str, Any]] = []
            for h in sf.get("shared_helpers") or []:
                if h.get("helper_has_assertion"):
                    hint.append({"kind": "helper", "name": h["helper_name"], "callsite_ref_id": h["callsite_ref_id"], "definition_ref_id": h["definition_ref_id"]})
            for cb in sf.get("callback_paths") or []:
                if cb.get("callback_has_assertion"):
                    hint.append({"kind": "callback", "name": cb["callback_name"], "callsite_ref_id": cb["callsite_ref_id"], "definition_ref_id": cb["definition_ref_id"]})
            ok, nec, ctx, _ = _select_ownership_side_necessary_refs(
                mode=mode, side_test_id=tid, side_rids=all_rids, paired_hint=hint, refs_by_id=fact_refs_by_id
            )
            if not ok:
                return False, [], list(dict.fromkeys([*ctx, *raw_ctx])), "incomplete_single_ownership_pair"
            return True, nec, list(dict.fromkeys([*ctx, *raw_ctx])), None

    if fid in cmp_by_id:
        cmp_obj = cmp_by_id[fid]
        ca, cb = int(cmp_obj["cand_a"]), int(cmp_obj["cand_b"])
        tid_a = displayed_candidate_ids[ca - 1] if len(displayed_candidate_ids) >= ca else ""
        tid_b = displayed_candidate_ids[cb - 1] if len(displayed_candidate_ids) >= cb else ""
        c_rids = list(cmp_obj.get("ref_ids") or [])
        rids_a = [r for r in c_rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_a] if tid_a else c_rids[:1]
        rids_b = [r for r in c_rids if (fact_refs_by_id.get(r) or {}).get("test_id") == tid_b] if tid_b else c_rids[1:2]
        if cl_id in (
            "CLAUSE_COMPARE_TWO_STATIC_PARAMETRIZE_TABLES",
            "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_DYNAMIC_OR_LOOP",
            "CLAUSE_COMPARE_STATIC_PARAMETRIZE_VS_UNPARAMETRIZED_BODY",
        ):
            nec_a, ctx_a = _select_case_org_side_refs(
                org_kind=str(cmp_obj.get("cand_a_input_org_kind") or ""),
                max_rows=cmp_obj.get("cand_a_parametrize_max_rows"),
                max_len=cmp_obj.get("cand_a_explicit_list_max_len"),
                side_rids=rids_a,
                refs_by_id=fact_refs_by_id,
            )
            nec_b, ctx_b = _select_case_org_side_refs(
                org_kind=str(cmp_obj.get("cand_b_input_org_kind") or ""),
                max_rows=cmp_obj.get("cand_b_parametrize_max_rows"),
                max_len=cmp_obj.get("cand_b_explicit_list_max_len"),
                side_rids=rids_b,
                refs_by_id=fact_refs_by_id,
            )
            if not (nec_a and nec_b):
                return False, [], list(dict.fromkeys([*ctx_a, *ctx_b, *raw_ctx])), "incomplete_case_org_pair_refs"
            nec = list(dict.fromkeys([*nec_a, *nec_b]))
            return True, nec, list(dict.fromkeys([*ctx_a, *ctx_b, *raw_ctx])), None
        if cl_id == "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK":
            ok_a, nec_a, ctx_a, _ = _select_ownership_side_necessary_refs(
                mode=str(cmp_obj.get("cand_a_ownership_mode") or ""),
                side_test_id=tid_a,
                side_rids=rids_a,
                paired_hint=list(cmp_obj.get("cand_a_paired_refs") or []),
                refs_by_id=fact_refs_by_id,
            )
            ok_b, nec_b, ctx_b, _ = _select_ownership_side_necessary_refs(
                mode=str(cmp_obj.get("cand_b_ownership_mode") or ""),
                side_test_id=tid_b,
                side_rids=rids_b,
                paired_hint=list(cmp_obj.get("cand_b_paired_refs") or []),
                refs_by_id=fact_refs_by_id,
            )
            if not (ok_a and ok_b):
                return False, [], list(dict.fromkeys([*ctx_a, *ctx_b, *raw_ctx])), "incomplete_pairwise_ownership_pair"
            nec = list(dict.fromkeys([*nec_a, *nec_b]))
            return True, nec, list(dict.fromkeys([*ctx_a, *ctx_b, *raw_ctx])), None

    if raw_refs:
        return True, list(dict.fromkeys(raw_refs)), raw_ctx, None
    return False, [], raw_ctx, "unresolved_directive_necessary_refs"


_F_LINE_RE = re.compile(r"^(F\d+)\.\s+(.*)$")
_Q_LINE_RE = re.compile(r"^(Q\d+)\s+\[([^\]]+)\]\.\s+(.*)$")
_BRACKET_RE = re.compile(r"\[([^\]]+)\]\s*$")


def _extract_candidate_side_segments(f_line_text: str, candidate_indices: list[int]) -> dict[int, str]:
    """Parse candidate-side visible text segments directly from a rendered UTF-8 F line."""
    if len(candidate_indices) == 1:
        return {int(candidate_indices[0]): f_line_text}

    segs: dict[int, str] = {}
    m = _BRACKET_RE.search(f_line_text)
    if not m:
        return segs
    inside = m.group(1)
    # Pairwise bracket format: `L{ca} <side_a>; L{cb} <side_b>`
    for part in inside.split(";"):
        part_s = part.strip()
        lm = re.match(r"^L(\d+)\b(.*)$", part_s)
        if lm:
            c_idx = int(lm.group(1))
            segs[c_idx] = (segs.get(c_idx, "") + " " + part_s).strip()
    return segs


def audit_visible_spans_from_utf8_bytes(
    *,
    s_repo_cs_bytes: bytes,
    displayed_candidate_ids: list[str],
    locations: list[dict[str, Any]],
    rendered_repo_facts: list[dict[str, Any]],
    rendered_cs_questions: list[dict[str, Any]],
    fact_refs_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Independently parse final UTF-8 bytes and verify visible necessary line spans & same-side ownership pairs.

    Catches tampering of final rendered text even when metadata `ref_ids` arrays are untouched.
    """
    text = s_repo_cs_bytes.decode("utf-8")
    parsed_f_lines: dict[str, str] = {}
    parsed_q_lines: dict[str, tuple[list[str], str]] = {}

    section = "base"
    for raw_ln in text.splitlines():
        ln = raw_ln.strip()
        if ln == REPO_FACTS_SUBHEADING:
            section = "repo"
            continue
        if ln == CS_QUESTIONS_SUBHEADING:
            section = "cs"
            continue
        if section == "repo":
            mf = _F_LINE_RE.match(ln)
            if mf:
                parsed_f_lines[mf.group(1)] = ln
        elif section == "cs":
            mq = _Q_LINE_RE.match(ln)
            if mq:
                fls = [x.strip() for x in mq.group(2).split(",") if x.strip()]
                parsed_q_lines[mq.group(1)] = (fls, mq.group(3))

    tid_to_cidx = {cid: i for i, cid in enumerate(displayed_candidate_ids, start=1)}
    cpath_by_idx = {i: str(loc.get("path") or "") for i, loc in enumerate(locations, start=1)}
    f_meta_by_label = {str(e["f_label"]): e for e in rendered_repo_facts}

    missing_necessary_span_errors = 0
    wrong_side_pairing_errors = 0
    oob_candidate_errors = 0
    cross_file_path_missing_errors = 0
    error_messages: list[str] = []
    per_question_audit: list[dict[str, Any]] = []

    for q in rendered_cs_questions:
        ql = str(q.get("q_label") or "")
        cl_id = str(q.get("clause_id") or "")
        q_cands = [int(x) for x in (q.get("candidate_indices") or [])]
        q_nec_refs = list(q.get("necessary_ref_ids") or q.get("ref_ids") or [])

        q_missing_refs: list[str] = []
        q_wrong_side_cands: list[int] = []
        q_oob_cands: list[int] = []
        q_missing_paths: list[str] = []

        for c in q_cands:
            if not (1 <= c <= len(displayed_candidate_ids)):
                q_oob_cands.append(c)
                oob_candidate_errors += 1
                error_messages.append(f"visible_audit_oob_candidate:{ql}:c={c}")

        parsed_entry = parsed_q_lines.get(ql)
        if parsed_entry is None:
            missing_necessary_span_errors += max(1, len(q_nec_refs))
            error_messages.append(f"visible_audit_missing_q_line_in_utf8:{ql}")
            q_missing_refs = list(q_nec_refs)
            per_question_audit.append({
                "q_label": ql,
                "clause_id": cl_id,
                "f_labels": ",".join(q.get("f_labels") or []),
                "necessary_ref_count": len(q_nec_refs),
                "missing_necessary_ref_ids": "|".join(q_missing_refs),
                "wrong_side_candidate_indices": "|".join(str(x) for x in q_wrong_side_cands),
                "oob_candidate_indices": "|".join(str(x) for x in q_oob_cands),
                "passed": False,
            })
            continue

        parsed_f_labels, _ = parsed_entry
        # Build union of candidate-side visible text across all referenced F lines parsed from UTF-8 bytes
        cand_visible_text: dict[int, list[str]] = {}
        for fl in parsed_f_labels:
            ftxt = parsed_f_lines.get(fl)
            fmeta = f_meta_by_label.get(fl)
            if not ftxt or fmeta is None:
                continue
            fcands = [int(x) for x in (fmeta.get("candidate_indices") or [])]
            segs = _extract_candidate_side_segments(ftxt, fcands)
            for c_idx, seg in segs.items():
                cand_visible_text.setdefault(c_idx, []).append(seg)

        # 1. Check every necessary ref's exact span appears on THAT candidate's side in UTF-8 bytes!
        visible_refs_by_cand: dict[int, list[dict[str, Any]]] = {}
        for rid in q_nec_refs:
            ref = fact_refs_by_id.get(rid)
            if ref is None:
                q_missing_refs.append(rid)
                missing_necessary_span_errors += 1
                error_messages.append(f"visible_audit_unknown_ref:{ql}:{rid}")
                continue
            owner_c = tid_to_cidx.get(str(ref.get("test_id") or ""))
            if owner_c is None or owner_c not in q_cands:
                q_oob_cands.append(owner_c or 0)
                oob_candidate_errors += 1
                error_messages.append(f"visible_audit_ref_owner_not_in_q_cands:{ql}:{rid}")
                continue
            expected_span = _fmt_lines(ref)
            side_blob = " || ".join(cand_visible_text.get(owner_c) or [])
            # Word-boundary match so `line 1` does not match `line 10` or `lines 10-12`!
            span_ok = bool(re.search(rf"(?<!\d){re.escape(expected_span)}(?!\d)", side_blob))
            if not span_ok:
                q_missing_refs.append(rid)
                missing_necessary_span_errors += 1
                error_messages.append(f"visible_audit_missing_span:{ql}:L{owner_c}:{rid}:{expected_span}")
                continue
            # Cross-file definition path check
            cpath = cpath_by_idx.get(owner_c, "")
            rfp = str(ref.get("file_path") or "")
            if cpath and rfp and rfp != cpath and f"{rfp}:{expected_span}" not in side_blob:
                q_missing_paths.append(rid)
                cross_file_path_missing_errors += 1
                error_messages.append(f"visible_audit_missing_cross_file_path:{ql}:L{owner_c}:{rid}:{rfp}")
            visible_refs_by_cand.setdefault(owner_c, []).append(ref)

        # 2. For ownership clauses, verify same-candidate same-name visible pairing of (callsite, definition)!
        if cl_id in ("CLAUSE_VERIFY_SHARED_HELPER_OR_CALLBACK_OWNERSHIP", "CLAUSE_COMPARE_LOCAL_VS_SHARED_CHECK"):
            for c_idx in q_cands:
                c_nec_objs = [
                    fact_refs_by_id[r] for r in q_nec_refs
                    if r in fact_refs_by_id and tid_to_cidx.get(str(fact_refs_by_id[r].get("test_id") or "")) == c_idx
                ]
                needs_helper = any(r.get("fact_kind") in ("helper_callsite", "helper_definition") for r in c_nec_objs)
                needs_cb = any(r.get("fact_kind") in ("callback_callsite", "callback_definition") for r in c_nec_objs)
                if not (needs_helper or needs_cb):
                    continue
                vis = visible_refs_by_cand.get(c_idx) or []
                h_cs = {str(r.get("detail") or "") for r in vis if r.get("fact_kind") == "helper_callsite"}
                h_df = {str(r.get("detail") or "") for r in vis if r.get("fact_kind") == "helper_definition"}
                cb_cs = {str(r.get("detail") or "").split("->", 1)[-1] for r in vis if r.get("fact_kind") == "callback_callsite" and "->" in str(r.get("detail") or "")}
                cb_df = {str(r.get("detail") or "") for r in vis if r.get("fact_kind") == "callback_definition"}
                if not ((h_cs & h_df) or (cb_cs & cb_df)):
                    q_wrong_side_cands.append(c_idx)
                    wrong_side_pairing_errors += 1
                    error_messages.append(f"visible_audit_incomplete_or_wrong_side_pair:{ql}:L{c_idx}")

        q_passed = not (q_missing_refs or q_wrong_side_cands or q_oob_cands or q_missing_paths)
        per_question_audit.append({
            "q_label": ql,
            "clause_id": cl_id,
            "f_labels": ",".join(parsed_f_labels),
            "necessary_ref_count": len(q_nec_refs),
            "missing_necessary_ref_ids": "|".join(q_missing_refs),
            "wrong_side_candidate_indices": "|".join(str(x) for x in q_wrong_side_cands),
            "oob_candidate_indices": "|".join(str(x) for x in q_oob_cands),
            "passed": q_passed,
        })

    return {
        "missing_necessary_span_errors": missing_necessary_span_errors,
        "wrong_side_pairing_errors": wrong_side_pairing_errors,
        "oob_candidate_errors": oob_candidate_errors,
        "cross_file_path_missing_errors": cross_file_path_missing_errors,
        "error_messages": error_messages,
        "per_question_audit": per_question_audit,
        "passed": (
            missing_necessary_span_errors == 0
            and wrong_side_pairing_errors == 0
            and oob_candidate_errors == 0
            and cross_file_path_missing_errors == 0
        ),
    }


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
    omitted_cs_by_count_cap: int = 0
    omitted_cs_by_budget: int = 0
    question_policy: str = "q0_rotate_2"
    omitted_question_reasons: list[dict[str, Any]] = field(default_factory=list)
    visible_span_audit: dict[str, Any] = field(default_factory=dict)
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
    question_policy: str = "q0_rotate_2",
    public_cand_scores: dict[int, float] | None = None,
    p0_candidate_indices: set[int] | None = None,
) -> FiveArmRenderResult:
    """Render deterministic `R / L / S / S+Repo / S+Repo+CS` evidence blocks with exact byte-prefix sharing."""
    audit_errors: list[str] = []
    omitted_question_reasons: list[dict[str, Any]] = []
    loc_sha = sha256_canonical(locations)
    disp_ids = list(comparison_bundle.get("displayed_candidate_ids") or [])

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
            omitted_cs_by_count_cap=0,
            omitted_cs_by_budget=0,
            question_policy=question_policy,
            omitted_question_reasons=[],
            visible_span_audit={"passed": True, "missing_necessary_span_errors": 0, "wrong_side_pairing_errors": 0, "oob_candidate_errors": 0, "cross_file_path_missing_errors": 0, "per_question_audit": []},
            audit_errors=audit_errors,
        )

    # 2. L: exact ordered locations payload
    l_payload = {"locations": locations}
    l_json = canonical_json_str(l_payload)
    l_text = _format_base_block(l_json)
    if len(l_text.encode("utf-8")) > total_max_bytes:
        audit_errors.append(f"L_exceeds_total_max_bytes:{len(l_text.encode('utf-8'))}>{total_max_bytes}")

    # 3. S: L's exact locations + base relations packed cleanly within `base_s_max_bytes`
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
        repo_fb = "audit_blocked"
        cs_fb = "audit_blocked"
    else:
        repo_entries, _ = _build_repo_fact_entries(
            comparison_bundle=comparison_bundle,
            fact_refs_by_id=fact_refs_by_id,
            locations=locations,
        )
        repo_fb = None
        cs_fb = None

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

    # 5. S+Repo+CS: T9b.2 strict necessary-ref determination BEFORE formatting + multi-F fallback
    sf_by_id = {str(sf["fact_id"]): sf for sf in (comparison_bundle.get("single_candidate_facts") or [])}
    cmp_by_id = {str(c["fact_id"]): c for c in (comparison_bundle.get("pairwise_comparisons") or [])}

    available_questions: list[dict[str, Any]] = []
    if not audit_errors and not heuristics_bundle.get("blocked_by_audit_errors"):
        for d in heuristics_bundle.get("directives") or []:
            did = str(d.get("directive_id") or "")
            tpl_id = str(d.get("template_id") or "")
            cl_id = str(d.get("clause_id") or "")
            req_cands = [int(x) for x in (d.get("candidate_indices") or [])]

            if tpl_id in DISABLED_ROUND1_TEMPLATES:
                audit_errors.append(f"disabled_round1_template_encountered:{tpl_id}")
                continue
            q_text = FROZEN_QUESTION_TEXT_BY_CLAUSE.get(cl_id)
            if not q_text:
                audit_errors.append(f"unknown_clause_id:{cl_id}")
                continue

            req_templates = set(d.get("required_fact_templates") or REQUIRED_FACT_TEMPLATES_BY_CLAUSE.get(cl_id) or ())
            req_fids = set(d.get("fact_ids") or [])
            if not req_templates or not req_fids:
                omitted_question_reasons.append({"directive_id": did, "clause_id": cl_id, "candidate_indices": req_cands, "reason": "missing_required_templates_or_fids"})
                continue

            # Determine minimal necessary refs strictly from structured source object BEFORE checking displayed F lines!
            ok_nec, q_nec_refs, q_ctx_refs, nec_err = _determine_directive_necessary_refs(
                directive=d,
                sf_by_id=sf_by_id,
                cmp_by_id=cmp_by_id,
                displayed_candidate_ids=disp_ids,
                fact_refs_by_id=fact_refs_by_id,
            )
            if not ok_nec or not q_nec_refs:
                omitted_question_reasons.append({"directive_id": did, "clause_id": cl_id, "candidate_indices": req_cands, "reason": nec_err or "incomplete_necessary_refs"})
                continue

            # Match ALL rendered F lines matching (source_fact_id, candidate_indices, required_fact_templates)
            matched_f_entries = [
                e for e in rendered_repo
                if e["source_fact_id"] in req_fids
                and e["candidate_indices"] == req_cands
                and e["template_id"] in req_templates
            ]
            if not matched_f_entries:
                omitted_question_reasons.append({"directive_id": did, "clause_id": cl_id, "candidate_indices": req_cands, "reason": "missing_required_f_line"})
                continue

            # Verify that the union of matched F lines' VISIBLY DISPLAYED ref_ids covers 100% of `q_nec_refs`!
            displayed_union: list[str] = []
            for e in matched_f_entries:
                for r in e.get("displayed_ref_ids") or e.get("ref_ids") or []:
                    if r not in displayed_union:
                        displayed_union.append(r)
            if not set(q_nec_refs).issubset(set(displayed_union)):
                omitted_question_reasons.append({"directive_id": did, "clause_id": cl_id, "candidate_indices": req_cands, "reason": "necessary_ref_not_visibly_displayed_in_f_lines"})
                continue

            f_nums = [int(e["f_num"]) for e in matched_f_entries]
            f_refs_str = ", ".join(f"F{n}" for n in f_nums)
            available_questions.append({
                "directive_id": did,
                "template_id": tpl_id,
                "clause_id": cl_id,
                "required_fact_templates": sorted(req_templates),
                "candidate_indices": req_cands,
                "fact_ids": list(d["fact_ids"]),
                "f_labels": [f"F{n}" for n in f_nums],
                "f_templates": [str(e["template_id"]) for e in matched_f_entries],
                "necessary_ref_ids": q_nec_refs,
                "context_ref_ids": [r for r in q_ctx_refs if r not in q_nec_refs],
                "displayed_ref_ids": [r for r in displayed_union if r in set(q_nec_refs) or r in set(q_ctx_refs)],
                "ref_ids": q_nec_refs,
                "body": f"[{f_refs_str}]. {q_text}",
            })

    # Select up to `max_questions` distinct questions according to `question_policy` (strictly public signals!)
    rendered_cs: list[dict[str, Any]] = []
    omitted_cs = 0
    omitted_cs_by_count_cap = 0
    omitted_cs_by_budget = 0
    cs_header = f"\n\n{CS_QUESTIONS_SUBHEADING}\n"
    cur_cs_block = ""
    used_clauses: set[str] = set()
    used_cands: set[int] = set()
    p0_set_idx = set(p0_candidate_indices or ())
    cand_scores = dict(public_cand_scores or {})

    remaining = list(available_questions)
    ordered_q: list[dict[str, Any]] = []

    if question_policy in ("q2_public_balanced_2", "q3_public_balanced_2_uncapped"):
        covered_in_p0 = False
        covered_out_p0 = False
        while remaining:
            best_i = 0
            best_key: tuple[Any, ...] | None = None
            for i, q in enumerate(remaining):
                qc = list(q["candidate_indices"])
                has_new_cand = 1 if any(c not in used_cands for c in qc) else 0
                has_in_p0 = any(c in p0_set_idx for c in qc)
                has_out_p0 = any(c not in p0_set_idx for c in qc)
                # Balance P0-inside (FP check) and P0-outside (FN check) when both exist!
                if p0_set_idx:
                    if not ordered_q:
                        p0_balance = 1 if (has_in_p0 and has_out_p0) else 0
                    elif covered_in_p0 and not covered_out_p0:
                        p0_balance = 1 if has_out_p0 else 0
                    elif covered_out_p0 and not covered_in_p0:
                        p0_balance = 1 if has_in_p0 else 0
                    else:
                        p0_balance = 0
                else:
                    p0_balance = 0
                new_clause = 1 if q["clause_id"] not in used_clauses else 0
                pub_rel = max((float(cand_scores.get(c, 1.0 / max(1, c))) for c in qc), default=0.0)
                evid_rich = len(qc) * 10 + len(q.get("necessary_ref_ids") or [])
                min_c = min(qc) if qc else 999
                # Higher is better -> negate for min-comparison or use max-comparison
                key = (has_new_cand, p0_balance, new_clause, round(pub_rel, 6), evid_rich, -min_c, -i)
                if best_key is None or key > best_key:
                    best_key = key
                    best_i = i
            pick = remaining.pop(best_i)
            ordered_q.append(pick)
            used_clauses.add(pick["clause_id"])
            used_cands.update(pick["candidate_indices"])
            if any(c in p0_set_idx for c in pick["candidate_indices"]):
                covered_in_p0 = True
            if any(c not in p0_set_idx for c in pick["candidate_indices"]):
                covered_out_p0 = True
    else:
        # Frozen Q0 / Q1 rotation: distinct clause_id, then uncovered candidate, then original order
        while remaining:
            best_i = 0
            best_key_r = (1, 1, 0)
            for i, q in enumerate(remaining):
                c_seen = 1 if q["clause_id"] in used_clauses else 0
                cand_seen = 1 if all(c in used_cands for c in q["candidate_indices"]) else 0
                key_r = (c_seen, cand_seen, i)
                if key_r < best_key_r:
                    best_key_r = key_r
                    best_i = i
            pick = remaining.pop(best_i)
            ordered_q.append(pick)
            used_clauses.add(pick["clause_id"])
            used_cands.update(pick["candidate_indices"])

    for q in ordered_q:
        if len(rendered_cs) >= max_questions:
            omitted_cs += 1
            omitted_cs_by_count_cap += 1
            omitted_question_reasons.append({"directive_id": q["directive_id"], "clause_id": q["clause_id"], "candidate_indices": q["candidate_indices"], "reason": "max_questions_cap"})
            continue
        q_num = len(rendered_cs) + 1
        q_line = f"Q{q_num} {q['body']}"
        cand_block = cs_header + "\n".join([*(x["rendered_line"] for x in rendered_cs), q_line])
        if len((s_repo_text + cand_block).encode("utf-8")) <= total_max_bytes:
            rendered_cs.append({**q, "q_num": q_num, "q_label": f"Q{q_num}", "rendered_line": q_line})
            cur_cs_block = cand_block
        else:
            omitted_cs += 1
            omitted_cs_by_budget += 1
            omitted_question_reasons.append({"directive_id": q["directive_id"], "clause_id": q["clause_id"], "candidate_indices": q["candidate_indices"], "reason": "budget_exceeded"})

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

    # Independent UTF-8 byte-level visible-span verification on final rendered bytes!
    vis_audit = audit_visible_spans_from_utf8_bytes(
        s_repo_cs_bytes=s_repo_cs_text.encode("utf-8"),
        displayed_candidate_ids=disp_ids,
        locations=locations,
        rendered_repo_facts=rendered_repo,
        rendered_cs_questions=rendered_cs,
        fact_refs_by_id=fact_refs_by_id,
    )
    if not vis_audit["passed"]:
        audit_errors.extend(vis_audit["error_messages"])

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
        omitted_cs_by_count_cap=omitted_cs_by_count_cap,
        omitted_cs_by_budget=omitted_cs_by_budget,
        question_policy=question_policy,
        omitted_question_reasons=omitted_question_reasons,
        visible_span_audit=vis_audit,
        audit_errors=audit_errors,
    )
