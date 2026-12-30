"""Mainline Stage-2 Upgrade Suite (`v5.3-RoutedInfo`): Unified Single-Pool Top-N + 3 Validated Stage-2 Rules.

Integrates `master @ a3a1c89e`'s unified single-pool Top-N ranker (`w6_unified_single_pool_l2_v1` +
`BaseProdImplicitSpec` enrichment + `tier1` conjunctive TP shield) with the three empirically
validated rules from `autoresearch_info` (`585` paired container runs + `18`-round Arbor HTR):

1. **Rule 1 — Pre-Wake Coherence Lock & Draft Deletion Lock (`allow_remove = False`)**:
   - Skips redundant Stage-2 wakes (`LOCK_P0`) on non-bloated (`1 <= |P0| <= 9`) zero-review-hook
     direct-call drafts when the unified Top-N pool reveals no uncovered target call gap.
   - On woken non-bloated (`1 <= |P0| <= 9`) drafts where every `P0` method has direct target call
     binding and zero omitted-default pass-through risk (`not b_has_omitted_default`), locks `P0`
     against deletion (`allow_remove = False`), frees all 8 Top-N slots exclusively for addition
     candidates (`rev_ids = []`), and enforces `verified_remove = []` at the host arbiter.
2. **Rule 2 — Contract-Routed Minimal-Sufficient Code Evidence Cards (`<= 8,192 B` T9d Budget)**:
   - Mounts the standing default task specification (`experiment-inputs/task.md` + pre-task
     Expected Behavioral Delta Specification `Delta S`).
   - Routes woken tasks deterministically without blind card concatenation:
     * `S+ConflictE4` (Behavioral/Assertion Conflict or Signature/Mock Migration): Unified `W6@8`
       `L + S` JSON with `05_PREP_FIXTURE_SCOPE (E4)` (`conftest.py` fixtures, `setUp`, `mock.patch`
       spans) + C3 MRO test-class inheritance & fixture bindings + compact focal signature / implicit
       raise-warn contract (`0` full legacy bodies).
     * `S+ExtHost` (Backward-Compatible Parameter / Input-Partition Extension): DietCode-packed
       `L + S` JSON + `D1` `<120 B` focal production signatures/defaults + `D2` `@parametrize` /
       multi-case input-partition host ledger + `D3` `render_suite_convention_card` (`[C1..C8]`
       `HOST/MICRO/SINGLE`, `0%` slot truncation) & body-stripped same-file test outline.
3. **Rule 3 — Post-Submission Static Necessity & Extension-Host Verification (`T12c-v2.1 + ExtHost`)**:
   - Sets `enable_extension_host_allowance = True` alongside `enable_t12c_v2_w6_contract = True`
     and per-item `allow_remove`, admitting verified Unified Top-8 indirect `01_CALL_ARGS`/fixture
     rescues and `@parametrize` `in_place_case_or_param_extension` hosts while blocking uncoupled
     same-file neighbor hallucinations.

Strictly offline (`0` LLM calls, `¥0.00` spend, `dev_labels_accessed = False` during `Dev-63`
material build, `0` `Test-173` exposure). All generated plans pass `preflight_v52_single_arm_run`.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import random
import re
import sys
from typing import Any, Sequence
import warnings

from .model_profiles import resolve_model_profile
from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import (
    ALLOWED_TRAIN_DATASETS,
    REMINDER_TOKENS_S2,
    ROLLOUT_LIMIT_TOKENS_S2,
    TIMEOUT_SECONDS_S2,
    _get_git_head_sha,
)
from .v51_ranker import L2LogisticModel
from .v52_loro_eval import _set_prf
from .v52_single_arm_runner import (
    ALLOWED_DEV_OOS_DATASETS,
    RATES_PER_1M,
    execute_v52_single_arm,
    load_cached_source_index_payload,
    preflight_v52_single_arm_run,
)
from .v52_state_features import DEFAULT_SOURCE_INDEX_CACHE, DEFAULT_STAGE1_ROOT
from .v52_structured_contract import (
    ADDITION_VERIFIER_VERSION,
    ANALYZER_VERSION,
    V52_CONTRACT_VERSION,
    V52_EVIDENCE_MODE,
    V52_PLAN_SCHEMA,
    V52_SINGLE_ARM,
    apply_v52_structured_delta,
    load_sanitized_v52_gate_decisions,
    render_v52_selective_prompt_with_offsets,
    verify_assembled_v52_single_arm_prompt,
)
from .v52_w6_ranker import (
    UNIFIED_W6_POLICY_NAME,
    _rank_band,
    featurize_unified_single_pool_row,
    fit_unified_single_pool_policy,
    is_pure_tp_conjunction,
    select_unified_topn_for_width,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    DEFAULT_CONTRACT_CARD_MAX_BYTES,
    DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
    DEFAULT_TOTAL_MAX_BYTES,
    audit_contract_card_hygiene,
    audit_suite_convention_card_hygiene,
    build_or_load_source_index,
    compute_implicit_enriched_eqrrf_ranks,
    enrich_task_clues_with_implicit_spec,
    ensure_bundle_covers_candidates,
    extract_base_prod_implicit_spec,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_convention_context,
    extract_task_evidence,
    extract_unified_task_evidence_and_features,
    inspect_test_file_suite_topology,
    render_implicit_production_contract_card,
    render_location_pair,
    render_suite_convention_card,
    validate_location_relation_payload,
)

MODELS: tuple[str, str] = ("deepseek-flash", "glm-5-3-flash")
OUTER_REPOS_7: tuple[str, ...] = (
    "ansible/ansible",
    "django/django",
    "matplotlib/matplotlib",
    "pandas-dev/pandas",
    "psf/requests",
    "scikit-learn/scikit-learn",
    "scrapy/scrapy",
)

DEFAULT_OUTPUT_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v53-routed-info-stage2-20261229-v1")
TRAIN_GATE_CSV = Path(
    "/data2/wangzuohit/NLPU-experiments/v52-t13c-optionA-20261222-v1/materials/sanitized-v52-optionA-gate.csv"
)
DEV_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v5-dev-suite-20261215-v1")
HIST_DEV63_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-phase3-dev63-20261222-v1")
DEV_GATE_CSV = HIST_DEV63_ROOT / "public-static/sanitized-v52-eval-gate.csv"
DEV_SOURCE_INDEX_CACHE = HIST_DEV63_ROOT / "source-index-cache"
CACHED_CONTRACTS_DIR = Path(
    "/data2/wangzuohit/NLPU-experiments/autoresearch-v55-coverage-cache-v1/contracts"
)
LEGACY_SEALED_W6_TRAIN_JSONL = Path(
    "/data2/wangzuohit/NLPU-experiments/autoresearch-tn3-cache-v1/deliverables-tn3n-v1/sealed-topn-lists.jsonl"
)
HOST_TRAIN_LABELS_JSON = Path(
    "/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json"
)

FORBIDDEN_ORACLE_SUBSTRINGS: tuple[str, ...] = (
    "gold_testcases",
    "HOST-ten-repo-labels",
    "TRUE_FN",
    "DECOY_NEGATIVE",
    "is_gold",
    "missed_gold",
)

# Empirically measured mean & worst-case CNY per container run across 585 Docker runs
MEASURED_MEAN_CNY_PER_RUN: dict[str, float] = {
    "deepseek-flash": 0.0594,
    "glm-5-3-flash": 0.1419,
}
WORST_CASE_RESERVE_CNY_PER_RUN: dict[str, float] = {
    "deepseek-flash": 0.45,
    "glm-5-3-flash": 0.75,
}


# ============================================================================
# 1. Default Pre-Task Behavioral Delta Contract Loader & Motive Classifier
# ============================================================================


def load_cached_delta_contracts(contracts_dir: Path = CACHED_CONTRACTS_DIR) -> dict[str, dict[str, Any]]:
    """Load pre-task normalized behavioral delta contracts (`Delta S`) when available on disk."""
    out: dict[str, dict[str, Any]] = {}
    if not contracts_dir.is_dir():
        return out
    for fp in sorted(contracts_dir.glob("*.json")):
        try:
            doc = json.loads(fp.read_text(encoding="utf-8"))
        except Exception:
            continue
        tid = str(doc.get("task_id") or fp.stem)
        if tid:
            out[tid] = doc
    return out


def render_default_delta_contract_block(
    *,
    contract_doc: dict[str, Any] | None,
    spec: Any,
) -> str:
    """Render compact `<= 900 B` Pre-Task Expected Behavioral Delta Specification (`Delta S`)."""
    clauses = list((contract_doc or {}).get("normalized_clauses") or [])
    lines = [
        "## Pre-Task Expected Behavioral Delta Specification",
        "- **Modification Obligation**: Edit an existing test when its current assertion/call/mock breaks "
        "under the task change (`FV-Conflict`), OR when it is the canonical parameterized/table/behavior "
        "host whose covered input partitions omit the newly supported case (`FV-Extension`).",
    ]
    if clauses:
        for cl in clauses[:3]:
            cid = str(cl.get("clause_id") or "C")
            summ = re.sub(r"\s+", " ", str(cl.get("summary") or "").strip())[:200]
            ta = cl.get("target_anchor") or {}
            sym = str(ta.get("symbol") or "").strip()
            fp = str(ta.get("file_path") or "").strip()
            anc = f" [`{sym}` in `{fp}`]" if (sym and fp) else (f" [`{sym}`]" if sym else "")
            if summ:
                lines.append(f"- **{cid}**{anc}: {summ}")
    elif spec is not None:
        anchors = [str(a.get("token") or "") for a in (getattr(spec, "repo_grounded_anchors", None) or [])[:3] if a.get("token")]
        if anchors:
            lines.append(f"- **Grounded Production Anchors**: `{', '.join(anchors)}`")
    txt = "\n".join(lines)
    if len(txt.encode("utf-8")) > 920:
        txt = txt.encode("utf-8")[:900].decode("utf-8", errors="ignore").rsplit("\n", 1)[0]
    return txt


def classify_routed_info_profile(
    *,
    contract_doc: dict[str, Any] | None,
    clues: Any,
    spec: Any,
    displayed_candidate_ids: Sequence[str],
    index: Any,
) -> str:
    """Route a woken task to `S+ConflictE4` or `S+ExtHost` using purely pre-task signals (`0` repo/title regex)."""
    if spec is not None and bool(getattr(spec, "net_new_api_veto", False)):
        return "S+ConflictE4"

    # Count multi-case / @parametrize hosts among displayed unified Top-8 candidates
    multi_case_host_cnt = 0
    seen_files: dict[str, dict[str, Any]] = {}
    for cid in displayed_candidate_ids[:8]:
        t_rec = index.tests_by_id.get(cid)
        if not t_rec:
            continue
        rp = str(t_rec["rel_path"])
        if rp not in seen_files:
            seen_files[rp] = inspect_test_file_suite_topology(index, rp)
        topo = seen_files[rp]
        t_topo = (topo.get("tests") or {}).get(cid) if topo.get("ok") else None
        if t_topo and bool(t_topo.get("is_multi_case_host")):
            multi_case_host_cnt += 1

    clauses = list((contract_doc or {}).get("normalized_clauses") or [])
    ext_clauses = 0
    conf_clauses = 0
    for cl in clauses:
        kind = str(cl.get("clause_kind") or cl.get("motive") or cl.get("kind") or "").lower()
        if any(k in kind for k in ("extension", "partition", "additive", "new_case", "param")):
            ext_clauses += 1
        elif any(k in kind for k in ("conflict", "exception", "raise", "breaking", "migration")):
            conf_clauses += 1

    has_kw_or_boundary = bool(
        (getattr(clues, "explicit_kwargs", None) or [])
        or (getattr(clues, "boundary_predicates", None) or [])
    )
    has_exc_clue = bool(getattr(clues, "exceptions_and_warnings", None) or [])

    if ext_clauses > conf_clauses and multi_case_host_cnt >= 1:
        return "S+ExtHost"
    if multi_case_host_cnt >= 2 and (has_kw_or_boundary or (ext_clauses >= 1 and not has_exc_clue)):
        return "S+ExtHost"
    return "S+ConflictE4"


# ============================================================================
# 2. Rule 1: Pre-Wake Coherence Lock & Addition-Only Slot Liberation
# ============================================================================


def decide_routed_info_gate_and_slots(
    *,
    option_a_triggered: bool,
    canonical_p0: Sequence[str],
    rows_by_id: dict[str, dict[str, Any]],
    unified_state: dict[str, Any],
    n_budget: int = 8,
) -> dict[str, Any]:
    """Apply Rule 1 (`Option-A` wake + `n8` `allow_remove = False` zero-review shield & full-8 addition slots)."""
    p0_list = list(canonical_p0)
    p0_rows = [rows_by_id[c] for c in p0_list if c in rows_by_id]
    n_p0 = len(p0_list)
    non_bloated = 1 <= n_p0 <= 9 and len(p0_rows) == n_p0

    all_p0_direct_no_omitted = non_bloated and all(
        bool(r.get("ep_symbol_call")) and (not bool(r.get("b_has_omitted_default")))
        for r in p0_rows
    )
    singleton_direct_assert = (
        n_p0 == 1
        and len(p0_rows) == 1
        and bool(p0_rows[0].get("ep_symbol_call"))
        and bool(p0_rows[0].get("a_local_assertion", True))
    )
    all_p0_pure_tp_conj = non_bloated and all(is_pure_tp_conjunction(r) for r in p0_rows)
    zero_review_shield = bool(all_p0_direct_no_omitted or singleton_direct_assert or all_p0_pure_tp_conj)

    taus = unified_state.get("tau_bands_by_n", {}).get(n_budget, (0.0, 0.0, 0.0))

    # Rule 1 (`n8` validated 3-cell shield): Draft Deletion Lock (`allow_remove = False`)
    # Dedicate all 8 Unified Top-N slots to addition candidates and block P0 deletion!
    if zero_review_shield:
        add_pool = [(mid, info) for mid, info in rows_by_id.items() if info.get("in_unified_d") and not info.get("in_p0")]
        add_model = unified_state["add_model"]
        add_probs = (
            add_model.predict_proba([featurize_unified_single_pool_row(info) for _, info in add_pool])
            if add_pool
            else []
        )
        add_scored = sorted(
            [
                (-p, int(info.get("raw_deep_rank") or 999), int(info.get("unified_pool_rank") or 999), mid)
                for (mid, info), p in zip(add_pool, add_probs)
            ]
        )
        raw_top = [(mid, -neg_sc) for neg_sc, _, _, mid in add_scored[:n_budget]]
        chosen_add = [
            mid
            for idx_i, (mid, sc) in enumerate(raw_top)
            if idx_i < 1 or sc >= float(taus[_rank_band(idx_i)])
        ]
        return {
            "wake": bool(option_a_triggered),
            "lock_reason": (None if option_a_triggered else "option_a_not_triggered"),
            "allow_remove": False,
            "add_ids": chosen_add,
            "rev_ids": [],
            "displayed_ids": list(chosen_add),
        }

    # Standard unified Top-N allocation (`add_ids + rev_ids`) protected by tier1/tier2 conjunctive TP shield
    add_ids, rev_ids = select_unified_topn_for_width(
        unified_state,
        {"candidates": rows_by_id},
        n_budget=n_budget,
    )
    ordered = list(dict.fromkeys([*add_ids, *rev_ids]))
    return {
        "wake": bool(option_a_triggered),
        "lock_reason": (None if option_a_triggered else "option_a_not_triggered"),
        "allow_remove": True,
        "add_ids": add_ids,
        "rev_ids": rev_ids,
        "displayed_ids": ordered,
    }

    # Standard unified Top-N allocation (`add_ids + rev_ids`) protected by tier1/tier2 conjunctive TP shield
    add_ids, rev_ids = select_unified_topn_for_width(
        unified_state,
        {"candidates": rows_by_id},
        n_budget=n_budget,
    )
    ordered = list(dict.fromkeys([*add_ids, *rev_ids]))
    return {
        "wake": True,
        "lock_reason": None,
        "allow_remove": True,
        "add_ids": add_ids,
        "rev_ids": rev_ids,
        "displayed_ids": ordered,
    }


# ============================================================================
# 3. Rule 2: Contract-Routed Minimal-Sufficient Evidence Renderer (`<= 8,192 B`)
# ============================================================================


def _extract_focal_signatures_d1(ws: Path, idx: Any, target_symbols: Sequence[str], max_items: int = 3) -> list[str]:
    """Extract `<120 B` focal production signatures & default parameters (strictly omitting legacy bodies)."""
    headers: list[str] = []
    prod_map = getattr(idx, "prod_by_leaf_lower", {}) or {}
    seen: set[str] = set()
    for sym in target_symbols:
        leaf = sym.rsplit(".", 1)[-1].strip().lower()
        if len(leaf) < 3 or leaf in seen or leaf.startswith("test_"):
            continue
        for ent in (prod_map.get(leaf) or [])[:2]:
            rel_p = str(ent.get("rel_path") or "")
            lno = int(ent.get("lineno") or 1)
            fp = ws / rel_p
            if not fp.is_file():
                continue
            try:
                lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                chunk = " ".join(ln.strip() for ln in lines[max(0, lno - 1) : min(len(lines), lno + 5)])
                m_sig = re.match(r"((?:async\s+)?def\s+[A-Za-z0-9_]+\s*\([^)]*\)(?:\s*->\s*[^:]+)?)\s*:", chunk)
                sig_str = re.sub(r"\s+", " ", (m_sig.group(1) if m_sig else lines[lno - 1].strip()))[:116]
                # Strip any accidental test-like identifier
                if re.search(r"\btest_[A-Za-z0-9_]+", sig_str):
                    continue
                hdr = f"`{rel_p}:L{lno}` -> `{sig_str}`"
                if hdr not in seen:
                    seen.add(hdr)
                    seen.add(leaf)
                    headers.append(hdr)
                    break
            except OSError:
                continue
        if len(headers) >= max_items:
            break
    return headers


def _build_mro_and_fixture_summary(index: Any, displayed_ids: Sequence[str], max_bytes: int = 620) -> str:
    lines = ["### C3 MRO Inheritance & Fixture Parameter Bindings"]
    used = len(lines[0].encode("utf-8")) + 1
    added = 0
    for slot_i, cid in enumerate(displayed_ids[:8], start=1):
        tm = index.tests_by_id.get(cid) or {}
        bases = [str(b) for b in (tm.get("base_classes") or []) if b not in ("object", "unittest.TestCase", "TestCase")]
        fargs = [str(a) for a in (tm.get("arg_names") or []) if a not in ("self", "cls")]
        ufx = [str(u) for u in (tm.get("direct_usefixtures") or []) if u not in fargs]
        all_fx = fargs + ufx
        if not bases and not all_fx:
            continue
        ln = f"- [C{slot_i}] `{tm.get('qual_name') or cid}`: bases={bases or ['none']}, fixtures={all_fx or ['none']}"
        b_len = len((ln + "\n").encode("utf-8"))
        if used + b_len > max_bytes:
            break
        lines.append(ln)
        used += b_len
        added += 1
    return "\n".join(lines) if added > 0 else ""


def _build_partition_ledger_d2(ws: Path, index: Any, displayed_ids: Sequence[str], max_bytes: int = 1050) -> str:
    lines = ["### Candidate Input-Partition & Extension-Host Ledger"]
    used = len(lines[0].encode("utf-8")) + 1
    for slot_i, cid in enumerate(displayed_ids[:8], start=1):
        tm = index.tests_by_id.get(cid)
        if not tm:
            continue
        rp = str(tm["rel_path"])
        d_start = int(tm.get("decorator_start_line") or tm.get("lineno") or 1)
        l_end = int(tm.get("end_lineno") or d_start)
        decs = [str(d) for d in (tm.get("decorators") or [])]
        param_axes = ""
        loop_or_sub = False
        fp = ws / rp
        if fp.is_file():
            try:
                sl = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                stxt = "\n".join(sl[max(0, d_start - 1) : min(len(sl), l_end)])
                pm = re.findall(r"parametrize\(\s*['\"]([^'\"]+)['\"]", stxt)
                if pm:
                    param_axes = f"@parametrize({', '.join(pm[:3])})"
                if "subTest(" in stxt or re.search(r"^\s*for\s+.+\s+in\s+[\[\(]", stxt, flags=re.M):
                    loop_or_sub = True
            except OSError:
                pass
        if not param_axes and any("parametrize" in d for d in decs):
            param_axes = "@parametrize"
        role = "EXTENSION_HOST" if (param_axes or loop_or_sub) else "SINGLE_CASE"
        parts = [f"role={role}"]
        if param_axes:
            parts.append(f"axes={param_axes}")
        elif loop_or_sub:
            parts.append("axes=loop_or_subTest")
        samps = [repr(s)[:22] for s in (tm.get("str_samples") or [])[:2]]
        if samps:
            parts.append(f"cases=[{', '.join(samps)}]")
        ln = f"- [C{slot_i}] `{tm.get('qual_name') or cid}`: {' | '.join(parts)}"
        b_len = len((ln + "\n").encode("utf-8"))
        if used + b_len > max_bytes:
            break
        lines.append(ln)
        used += b_len
    return "\n".join(lines) if len(lines) > 1 else ""


def render_routed_info_evidence_block(
    *,
    routed_arm: str,
    ws: Path,
    index: Any,
    bundle: Any,
    clues: Any,
    spec: Any,
    conv_ctx: dict[str, Any],
    canonical_p0: list[str],
    displayed_ids: list[str],
    max_total_bytes: int = DEFAULT_TOTAL_MAX_BYTES,
) -> tuple[str, dict[str, Any]]:
    """Render `<= 8,192 B` contract-routed Stage-2 evidence block with exact `base_json_span` offsets."""
    if routed_arm not in ("S+ConflictE4", "S+ExtHost"):
        raise ValueError(f"Unexpected routed_arm: {routed_arm!r}")

    target_syms = [str(x["symbol"]) for x in (clues.explicit_symbols or [])] + [
        str(d["leaf"]) for d in (getattr(spec, "grounded_prod_defs", None) or [])[:4]
    ]
    d1_headers = _extract_focal_signatures_d1(ws, index, target_syms, max_items=3)

    aux_sections: list[str] = []
    if routed_arm == "S+ConflictE4":
        mro_blk = _build_mro_and_fixture_summary(index, displayed_ids, max_bytes=600)
        if mro_blk:
            aux_sections.append(mro_blk)
        if spec is not None and not bool(getattr(spec, "has_inlined_issue", True)):
            imp_card = render_implicit_production_contract_card(spec, index, max_bytes=min(950, DEFAULT_CONTRACT_CARD_MAX_BYTES))
            c_errs = audit_contract_card_hygiene(imp_card, index, max_bytes=950)
            if not c_errs and len(imp_card.splitlines()) > 1:
                aux_sections.append(imp_card)
        elif d1_headers:
            aux_sections.append(
                "### Focal Production Signatures & Default Parameters\n" + "\n".join(f"- {h}" for h in d1_headers)
            )
    else:
        if d1_headers:
            aux_sections.append(
                "### Focal Production Signatures & Default Parameters\n" + "\n".join(f"- {h}" for h in d1_headers)
            )
        d2_blk = _build_partition_ledger_d2(ws, index, displayed_ids, max_bytes=1020)
        if d2_blk:
            aux_sections.append(d2_blk)
        suite_card = render_suite_convention_card(
            displayed_ids,
            index,
            conv_ctx,
            max_bytes=DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
        )
        s_errs = audit_suite_convention_card_hygiene(
            suite_card,
            displayed_ids,
            index,
            max_bytes=DEFAULT_SUITE_CONVENTION_CARD_MAX_BYTES,
        )
        if s_errs:
            raise RuntimeError(f"Suite convention card hygiene errors: {s_errs}")
        aux_sections.append(suite_card)

    aux_text = "\n\n".join(s.strip() for s in aux_sections if s.strip())
    aux_bytes = len(aux_text.encode("utf-8")) + (4 if aux_text else 0)
    header_wrapper_overhead = 140
    s_json_budget = max(2400, max_total_bytes - aux_bytes - header_wrapper_overhead)

    ext_bundle = ensure_bundle_covers_candidates(
        bundle=bundle,
        task_markdown="",
        index=index,
        candidate_ids=displayed_ids,
        canonical_p0=canonical_p0,
    ) if any(cid not in {g.test_id for g in bundle.groups} for cid in displayed_ids) else bundle

    lpair = render_location_pair(
        index=index,
        bundle=ext_bundle,
        canonical_p0=canonical_p0,
        max_groups=max(len(displayed_ids), 1),
        max_bytes=s_json_budget,
        ordered_candidate_ids=displayed_ids,
        include_prep_fixture_scope=True,
    )
    val_errs = validate_location_relation_payload(
        json.loads(lpair.l_json),
        json.loads(lpair.s_json),
        ws,
        max_groups=max(len(displayed_ids), 1),
    )

    base_header = "## Static Candidate Locations & Dependence Relations (`/workspace` Base Revision)\n```json\n"
    base_footer = "\n```"
    base_sec = f"{base_header}{lpair.s_json}{base_footer}"
    full_block = f"{base_sec}\n\n{aux_text}".strip() if aux_text else base_sec

    # Hard T9d <= 8,192 B safeguard: shrink S_json budget if multi-byte UTF-8 pushed total over cap
    while len(full_block.encode("utf-8")) > max_total_bytes and s_json_budget > 1800:
        s_json_budget -= 350
        lpair = render_location_pair(
            index=index,
            bundle=ext_bundle,
            canonical_p0=canonical_p0,
            max_groups=max(len(displayed_ids), 1),
            max_bytes=s_json_budget,
            ordered_candidate_ids=displayed_ids,
            include_prep_fixture_scope=True,
        )
        base_sec = f"{base_header}{lpair.s_json}{base_footer}"
        full_block = f"{base_sec}\n\n{aux_text}".strip() if aux_text else base_sec

    fb_bytes = full_block.encode("utf-8")
    if len(fb_bytes) > max_total_bytes:
        raise RuntimeError(f"T9d overflow: {len(fb_bytes)} > {max_total_bytes}")

    j_start = len(base_header.encode("utf-8"))
    j_end = j_start + len(lpair.s_json.encode("utf-8"))
    parsed_chk = json.loads(fb_bytes[j_start:j_end].decode("utf-8"))
    if "locations" not in parsed_chk:
        raise RuntimeError("Rendered base_json_span missing `locations` key")

    for bad_tok in FORBIDDEN_ORACLE_SUBSTRINGS:
        if bad_tok.lower() in full_block.lower():
            raise RuntimeError(f"Forbidden oracle substring {bad_tok!r} in evidence block")

    return full_block, {
        "locations_sha256": lpair.locations_sha256,
        "displayed_candidate_ids": list(lpair.displayed_candidate_ids),
        "evidence_bytes": len(fb_bytes),
        "section_offsets": {"base_json": (j_start, j_end)},
        "audit_errors": [*lpair.audit_errors, *val_errs],
        "has_e4_relations": any(r.get("category") == "05_PREP_FIXTURE_SCOPE" for r in json.loads(lpair.s_json).get("relations", [])),
    }


# ============================================================================
# 4. Parallel Per-Task Unified Pool Extraction Worker (`Train-197` & `Dev-63`)
# ============================================================================


def _extract_unified_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    tid, tdir_str, base_sha, dataset_tag, p0_by_model, cache_dir_str = args_tuple
    tdir = Path(tdir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    tmd_sha = sha256_file(tmd_path)
    cdir = Path(cache_dir_str) if cache_dir_str else None

    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    raw_clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=raw_clues)
    use_implicit_enrichment = (not spec.has_inlined_issue) and (not raw_clues.explicit_paths)
    eff_clues = enrich_task_clues_with_implicit_spec(raw_clues, spec, index=idx) if use_implicit_enrichment else raw_clues

    models_out: dict[str, dict[str, Any]] = {}
    for model, p0_list in p0_by_model.items():
        bundle, rows_by_id, _ = extract_unified_task_evidence_and_features(
            task_id=tid,
            task_markdown=task_md,
            index=idx,
            canonical_p0=p0_list,
            model_profile=model,
            clues_override=eff_clues,
        )
        if use_implicit_enrichment:
            enr_rmeta, _, _ = compute_implicit_enriched_eqrrf_ranks(
                idx, task_md, clues=raw_clues, canonical_p0=p0_list, spec=spec
            )
            # Project top-12 multi-channel implicit discoveries into unified pool if outside initial cap
            top_enr = [
                c for c, m in sorted(enr_rmeta.items(), key=lambda kv: int(kv[1].get("eqrrf_full_rank", 999)))[:12]
                if int(m.get("eqrrf_channels_hit", 0)) >= 3 and c not in rows_by_id and c in idx.tests_by_id
            ]
            if top_enr:
                ext_b = ensure_bundle_covers_candidates(
                    bundle=bundle,
                    task_markdown=task_md,
                    index=idx,
                    candidate_ids=top_enr,
                    canonical_p0=p0_list,
                )
                extra_f, _ = extract_d_layer_structural_features(
                    index=idx,
                    bundle=ext_b,
                    task_markdown=task_md,
                    canonical_p0=p0_list,
                    model_profile=model,
                )
                for fr in extra_f:
                    cid_e = str(fr["test_id"])
                    if cid_e in top_enr and cid_e not in rows_by_id:
                        rm = enr_rmeta[cid_e]
                        row = dict(fr)
                        row.update(rm)
                        row["unified_rrf_score"] = float(rm["eqrrf_score"])
                        row["in_unified_d"] = True
                        row["unified_pool_rank"] = int(rm.get("eqrrf_full_rank", 50))
                        row["qualified_review_hook"] = False
                        rows_by_id[cid_e] = row
            for cid, row in rows_by_id.items():
                em = enr_rmeta.get(cid)
                if em:
                    row["eqrrf_score"] = max(float(row.get("eqrrf_score") or 0.0), float(em["eqrrf_score"]))
                    row["unified_rrf_score"] = max(float(row.get("unified_rrf_score") or 0.0), float(em["eqrrf_score"]))
                    row["eqrrf_channels_hit"] = max(int(row.get("eqrrf_channels_hit") or 0), int(em["eqrrf_channels_hit"]))
                    for rk_k in ("ch_call_rank", "ch_path_rank", "ch_kwarg_rank", "ch_guard_rank", "ch_bm25_rank"):
                        row[rk_k] = min(int(row.get(rk_k, 999)), int(em.get(rk_k, 999)))

        models_out[model] = {
            "canonical_p0": list(p0_list),
            "rows_by_id": rows_by_id,
        }

    return {
        "task_id": tid,
        "repo": "/".join(tid.split("__")[:2]),
        "dataset": dataset_tag,
        "stage1_task_dir": tdir_str,
        "base_sha": base_sha,
        "tree_sha256": idx.tree_sha256,
        "task_md_sha256": tmd_sha,
        "has_inlined_issue": bool(spec.has_inlined_issue),
        "net_new_api_veto": bool(spec.net_new_api_veto),
        "models": models_out,
    }


def _render_woken_task_material_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    (
        tid,
        tdir_str,
        base_sha,
        dataset_tag,
        per_model_decisions,
        contract_doc,
        cache_dir_str,
    ) = args_tuple
    tdir = Path(tdir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    tmd_sha = sha256_file(tmd_path)
    cdir = Path(cache_dir_str) if cache_dir_str else None

    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))
    raw_clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=raw_clues)
    use_implicit = (not spec.has_inlined_issue) and (not raw_clues.explicit_paths)
    eff_clues = enrich_task_clues_with_implicit_spec(raw_clues, spec, index=idx) if use_implicit else raw_clues
    conv_ctx = extract_task_convention_context(task_md, idx, clues=raw_clues, spec=spec)
    default_contract_blk = render_default_delta_contract_block(contract_doc=contract_doc, spec=spec)

    rendered_by_model: dict[str, dict[str, Any]] = {}
    for model, dec in per_model_decisions.items():
        p0_list = list(dec["canonical_p0"])
        disp_ids = list(dec["displayed_ids"])
        allow_rem = bool(dec["allow_remove"])

        base_bundle = extract_task_evidence(
            task_id=tid,
            task_markdown=task_md,
            index=idx,
            canonical_p0=p0_list,
            max_deep_candidates=16,
            clues_override=eff_clues,
        )
        bundle = ensure_bundle_covers_candidates(
            bundle=base_bundle,
            task_markdown=task_md,
            index=idx,
            candidate_ids=disp_ids,
            canonical_p0=p0_list,
        )
        routed_arm = classify_routed_info_profile(
            contract_doc=contract_doc,
            clues=eff_clues,
            spec=spec,
            displayed_candidate_ids=disp_ids,
            index=idx,
        )
        ev_block, ev_meta = render_routed_info_evidence_block(
            routed_arm=routed_arm,
            ws=ws,
            index=idx,
            bundle=bundle,
            clues=eff_clues,
            spec=spec,
            conv_ctx=conv_ctx,
            canonical_p0=p0_list,
            displayed_ids=disp_ids,
            max_total_bytes=DEFAULT_TOTAL_MAX_BYTES,
        )
        prompt_txt, poff = render_v52_selective_prompt_with_offsets(
            routed_evidence_arm=routed_arm,
            task_markdown=task_md,
            canonical_p0=p0_list,
            evidence_block=ev_block,
            section_offsets=ev_meta["section_offsets"],
            include_prep_fixture_scope_hint=bool(ev_meta["has_e4_relations"]),
            allow_remove=allow_rem,
            default_delta_contract_block=default_contract_blk,
        )
        for bad_tok in FORBIDDEN_ORACLE_SUBSTRINGS:
            if bad_tok.lower() in prompt_txt.lower():
                raise RuntimeError(f"Oracle marker {bad_tok!r} leaked into prompt for {tid}")

        rendered_by_model[model] = {
            "task_id": tid,
            "dataset": dataset_tag,
            "stage1_task_dir": tdir_str,
            "base_sha": base_sha,
            "tree_sha256": idx.tree_sha256,
            "task_md_sha256": tmd_sha,
            "canonical_p0": p0_list,
            "allow_remove": allow_rem,
            "routed_evidence_arm": routed_arm,
            "evidence_block": ev_block,
            "evidence_meta": ev_meta,
            "prompt_txt": prompt_txt,
            "prompt_offsets": poff,
        }
    return rendered_by_model


# ============================================================================
# 5. End-to-End Offline Pipeline: LORO Fit, Freeze, Material Build & Preflight
# ============================================================================


def _collect_split_stage1_metadata(
    stage1_root: Path,
    split_subdirs: Sequence[tuple[str, str]],
    seals_filename: str | None = None,
    seals_path_by_model: dict[str, Path] | None = None,
) -> dict[str, dict[str, Any]]:
    tasks: dict[str, dict[str, Any]] = {}
    for model in MODELS:
        m_root = stage1_root / model
        seals_f = seals_path_by_model[model] if seals_path_by_model else (m_root / str(seals_filename))
        seals_by_tid: dict[str, dict[str, Any]] = {}
        for ln in seals_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                if r.get("sealed") is True:
                    seals_by_tid[str(r["task_id"])] = r
        for sub, dtag in split_subdirs:
            pf = m_root / sub / "plan.json"
            for tgt in read_json(pf).get("targets") or []:
                tid = str(tgt["task_id"])
                if tid not in seals_by_tid:
                    continue
                ent = tasks.setdefault(
                    tid,
                    {
                        "task_id": tid,
                        "task_dir": str(tgt["task_dir"]),
                        "base_sha": str(seals_by_tid[tid].get("base_sha") or tgt.get("base_sha") or ""),
                        "dataset": dtag,
                        "p0_by_model": {},
                    },
                )
                ent["p0_by_model"][model] = list(seals_by_tid[tid].get("canonical_p0") or [])
    return dict(sorted(tasks.items()))


def _serialize_unified_policy_state(state: dict[str, Any], trained_note: str) -> dict[str, Any]:
    def _ser_l2(mod: Any) -> dict[str, Any]:
        return {
            "l2": float(getattr(mod, "l2", 50.0)),
            "means": list(getattr(mod, "means", []) or []),
            "stds": list(getattr(mod, "stds", []) or []),
            "weights": list(getattr(mod, "weights", []) or []),
            "degenerate_prob": getattr(mod, "degenerate_prob", None),
        }

    return {
        "schema": "v53-unified-w6-train197-freeze-v1",
        "created_at": now_utc(),
        "policy_name": state["name"],
        "trained_on_split": trained_note,
        "l2": state["l2"],
        "add_model": _ser_l2(state["add_model"]),
        "rev_model": _ser_l2(state["rev_model"]),
        "tau_bands_by_n": {str(k): list(v) for k, v in state["tau_bands_by_n"].items()},
    }


def _write_split_materials_and_preflight(
    *,
    split_name: str,
    split_out_dir: Path,
    gate_csv: Path,
    decisions_by_model: dict[str, dict[str, dict[str, Any]]],
    rendered_by_tid: dict[str, dict[str, dict[str, Any]]],
    features_rows_by_model: dict[str, list[dict[str, Any]]],
    allow_dev_oos: bool,
) -> dict[str, Any]:
    split_out_dir.mkdir(parents=True, exist_ok=True)
    shared_dir = split_out_dir / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)

    # Write public structural+unified features JSONL so `v52_single_arm_runner` T12c has 100% AST coverage
    feat_jsonl = shared_dir / f"{split_name}-unified-public-features.jsonl"
    with feat_jsonl.open("w", encoding="utf-8") as fh:
        for m in MODELS:
            for r in features_rows_by_model[m]:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")

    topn_jsonl = shared_dir / f"{split_name}-unified-w6-top8-lists.jsonl"
    with topn_jsonl.open("w", encoding="utf-8") as fh:
        for m in MODELS:
            for tid, dec in sorted(decisions_by_model[m].items()):
                fh.write(
                    json.dumps(
                        {
                            "model": m,
                            "task_id": tid,
                            "option_a_triggered": dec["option_a_triggered"],
                            "wake": dec["wake"],
                            "lock_reason": dec["lock_reason"],
                            "allow_remove": dec["allow_remove"],
                            "add_ids": dec["add_ids"],
                            "rev_ids": dec["rev_ids"],
                            "displayed_ids": dec["displayed_ids"],
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

    arms_jsonl = shared_dir / "arms-text.jsonl"
    manifest_jsonl = shared_dir / "prompt-manifest.jsonl"
    t9d_audit_json = shared_dir / "t9d-delivery-audit.json"

    failed_t9d = 0
    max_ev_bytes = 0
    ev_bytes_list: list[int] = []
    route_counts: dict[str, Counter[str]] = {m: Counter() for m in MODELS}

    with arms_jsonl.open("w", encoding="utf-8") as fa, manifest_jsonl.open("w", encoding="utf-8") as fm:
        for tid in sorted(rendered_by_tid.keys()):
            for m, rinfo in sorted(rendered_by_tid[tid].items()):
                ra = rinfo["routed_evidence_arm"]
                route_counts[m][ra] += 1
                eb = int(rinfo["evidence_meta"]["evidence_bytes"])
                ev_bytes_list.append(eb)
                max_ev_bytes = max(max_ev_bytes, eb)
                if eb > DEFAULT_TOTAL_MAX_BYTES or rinfo["evidence_meta"]["audit_errors"]:
                    failed_t9d += 1
                fa.write(
                    json.dumps(
                        {
                            "model": m,
                            "task_id": tid,
                            "ranker": UNIFIED_W6_POLICY_NAME,
                            "k": 8,
                            "arm_texts": {ra: rinfo["evidence_block"]},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
                fm.write(
                    json.dumps(
                        {
                            "model": m,
                            "task_id": tid,
                            "ranker": UNIFIED_W6_POLICY_NAME,
                            "k": 8,
                            "base_sha": rinfo["base_sha"],
                            "locations_sha256": rinfo["evidence_meta"]["locations_sha256"],
                            "displayed_candidate_ids": rinfo["evidence_meta"]["displayed_candidate_ids"],
                            "section_offsets": {ra: rinfo["evidence_meta"]["section_offsets"]},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

    arms_sha = sha256_file(arms_jsonl)
    manifest_sha = sha256_file(manifest_jsonl)
    t9d_doc = {
        "schema": "v53-routed-info-t9d-audit-v1",
        "created_at": now_utc(),
        "split": split_name,
        "passed": failed_t9d == 0,
        "failed_configs": failed_t9d,
        "audited_woken_configs": len(ev_bytes_list),
        "max_evidence_bytes": max_ev_bytes,
        "mean_evidence_bytes": round(sum(ev_bytes_list) / max(1, len(ev_bytes_list)), 1),
        "byte_ceiling": DEFAULT_TOTAL_MAX_BYTES,
        "arms_text_sha256": arms_sha,
    }
    write_json(t9d_audit_json, t9d_doc)
    if failed_t9d != 0:
        raise RuntimeError(f"T9d audit failed on {split_name}: failed_configs={failed_t9d}")

    t9d_sha = sha256_file(t9d_audit_json)
    gate_sha = sha256_file(gate_csv)
    preflight_by_model: dict[str, dict[str, Any]] = {}

    for m in MODELS:
        spec_m = resolve_model_profile(m)
        m_dir = split_out_dir / "materials" / m
        m_dir.mkdir(parents=True, exist_ok=True)
        woken_tids = sorted(tid for tid, d in decisions_by_model[m].items() if d["wake"])

        plan_items: list[dict[str, Any]] = []
        hash_rows: list[dict[str, Any]] = []

        for tid in woken_tids:
            rinfo = rendered_by_tid[tid][m]
            p0 = list(rinfo["canonical_p0"])
            p0_sha = hashlib.sha256(
                json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            poff = rinfo["prompt_offsets"]

            p_file = m_dir / f"arm_{V52_SINGLE_ARM}" / "tasks" / tid / "prompt.txt"
            p_file.parent.mkdir(parents=True, exist_ok=True)
            p_file.write_text(rinfo["prompt_txt"], encoding="utf-8")

            item = {
                "task_id": tid,
                "dataset": rinfo["dataset"],
                "stage1_task_dir": rinfo["stage1_task_dir"],
                "base_sha": rinfo["base_sha"],
                "task_md_sha256": rinfo["task_md_sha256"],
                "p0_sha256": p0_sha,
                "canonical_p0": p0,
                "allow_remove": bool(rinfo["allow_remove"]),
                "enable_extension_host_allowance": True,
                "routed_evidence_arm": rinfo["routed_evidence_arm"],
                "displayed_candidate_ids": list(rinfo["evidence_meta"]["displayed_candidate_ids"]),
                "rendered_repo_facts": [],
                "locations_sha256": rinfo["evidence_meta"]["locations_sha256"],
                "arm_execution_order": [V52_SINGLE_ARM],
                "prompt_sha256_by_arm": {V52_SINGLE_ARM: poff["full_prompt_sha256"]},
                "prompt_bytes_by_arm": {V52_SINGLE_ARM: int(poff["total_bytes"])},
                "prompt_offsets_by_arm": {V52_SINGLE_ARM: poff},
                "unique_prompt_sha_count": 1,
            }
            vres = verify_assembled_v52_single_arm_prompt(item=item, materials_dir=m_dir)
            if not vres["ok"]:
                raise RuntimeError(f"Post-assembly verification failed on ({split_name}, {m}, {tid}): {vres['errors']}")
            plan_items.append(item)
            hash_rows.append(
                {
                    "model_profile": spec_m.profile_name,
                    "task_id": tid,
                    "dataset": rinfo["dataset"],
                    "arm": V52_SINGLE_ARM,
                    "routed_evidence_arm": rinfo["routed_evidence_arm"],
                    "allow_remove": bool(rinfo["allow_remove"]),
                    "prompt_bytes": int(poff["total_bytes"]),
                    "prompt_sha256": poff["full_prompt_sha256"],
                    "locations_sha256": rinfo["evidence_meta"]["locations_sha256"],
                    "p0_sha256": p0_sha,
                }
            )

        hashes_csv = m_dir / "canonical-prompt-hashes.csv"
        with hashes_csv.open("w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(hash_rows[0].keys()))
            w.writeheader()
            w.writerows(hash_rows)

        pilot_ids_p = m_dir / "pilot-ids.json"
        write_json(pilot_ids_p, woken_tids)

        plan_doc = {
            "schema": V52_PLAN_SCHEMA,
            "contract_version": V52_CONTRACT_VERSION,
            "evidence_mode": V52_EVIDENCE_MODE,
            "addition_verifier_version": ADDITION_VERIFIER_VERSION,
            "analyzer_version": ANALYZER_VERSION,
            "created_at": now_utc(),
            "live_model_calls_made": 0,
            "model_profile": spec_m.profile_name,
            "gate_policy_name": "OptionA_Plus_Rule1_CoherentDirectLock_ZeroReviewShield",
            "router_policy_name": "Rule2_DeltaContractRouted_ConflictE4_vs_ExtHost",
            "sanitized_v52_gate_csv_sha256": gate_sha,
            "ranker": UNIFIED_W6_POLICY_NAME,
            "k": 8,
            "question_policy": "RoutedMinimalSufficientTrio",
            "code_commit": _get_git_head_sha(),
            "t9d_audit_path": str(t9d_audit_json),
            "t9d_audit_sha256": t9d_sha,
            "arms_text_sha256": arms_sha,
            "prompt_manifest_sha256": manifest_sha,
            "canonical_prompt_hashes_sha256": sha256_file(hashes_csv),
            "stage2_budget": {
                "rollout_limit_tokens": ROLLOUT_LIMIT_TOKENS_S2,
                "reminder_tokens": list(REMINDER_TOKENS_S2),
                "timeout_seconds": TIMEOUT_SECONDS_S2,
            },
            "tool_config": {
                "codex_ephemeral": True,
                "workspace_readonly": True,
                "network_disabled": True,
            },
            "task_count": len(plan_items),
            "arms": [V52_SINGLE_ARM],
            "planned_logical_arm_runs": len(plan_items),
            "planned_unique_physical_runs": len(plan_items),
            "items": plan_items,
        }
        plan_p = m_dir / "v52-plan.json"
        write_json(plan_p, plan_doc)

        pre_res = preflight_v52_single_arm_run(
            plan_path=plan_p,
            pilot_ids_path=pilot_ids_p,
            model_profile=m,
            max_runs=max(len(woken_tids), 1),
            max_parallel=2,
            slot_base=20,
            require_credentials=False,
            allow_dev_oos=allow_dev_oos,
        )
        n_woken = len(woken_tids)
        n_zero_rev = sum(1 for tid in woken_tids if not decisions_by_model[m][tid]["allow_remove"])
        preflight_by_model[m] = {
            "preflight_status": pre_res["status"],
            "plan_path": str(plan_p),
            "plan_sha256": pre_res["plan_sha256"],
            "pilot_ids_path": str(pilot_ids_p),
            "option_a_candidates": sum(1 for d in decisions_by_model[m].values() if d["option_a_triggered"]),
            "woken_tasks": n_woken,
            "rule1a_locked_p0_saved": sum(
                1 for d in decisions_by_model[m].values() if d["option_a_triggered"] and not d["wake"]
            ),
            "rule1b_addition_only_zero_review_tasks": n_zero_rev,
            "routed_arms_breakdown": dict(route_counts[m]),
            "estimated_mean_cny": round(n_woken * MEASURED_MEAN_CNY_PER_RUN[m], 2),
            "worst_case_reserve_cny": round(n_woken * WORST_CASE_RESERVE_CNY_PER_RUN[m], 2),
        }

    return {
        "split": split_name,
        "t9d_audit": t9d_doc,
        "public_features_jsonl": str(feat_jsonl),
        "unified_top8_lists_jsonl": str(topn_jsonl),
        "models": preflight_by_model,
    }


def build_all_offline_routed_info_materials(
    *,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    workers: int = 12,
) -> dict[str, Any]:
    """Build & offline-audit Unified-TopN + 3-Rule Stage-2 materials for `Train-197` (LORO) and `Dev-63` (zero-label OOS)."""
    output_root.mkdir(parents=True, exist_ok=True)
    contracts_map = load_cached_delta_contracts()

    cache_sub = output_root / "cache"
    cache_sub.mkdir(parents=True, exist_ok=True)
    train_cache_p = cache_sub / "train197-unified-extracted.json"

    # 1) Extract unified single-pool features across Train-197 (`393` dual-model sealed records)
    if train_cache_p.is_file():
        train_extracted = read_json(train_cache_p)
    else:
        train_tasks = _collect_split_stage1_metadata(
            DEFAULT_STAGE1_ROOT,
            (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")),
            "native-train-seals.jsonl",
        )
        train_jobs = [
            (tid, meta["task_dir"], meta["base_sha"], meta["dataset"], meta["p0_by_model"], str(DEFAULT_SOURCE_INDEX_CACHE))
            for tid, meta in train_tasks.items()
        ]
        train_extracted = {}
        with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
            for res in pool.map(_extract_unified_task_worker, train_jobs):
                train_extracted[res["task_id"]] = res
        write_json(train_cache_p, train_extracted)

    # Load Train-197 labels ONLY for fitting Train-197 inner folds / full Train-197 freeze (NEVER touches Dev-63 / Test-173!)
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)
    train_tids_set = set(train_extracted.keys())

    # Build Train-197 entries strictly limited to `train_tids_set` (`7` outer training repos)
    repo_pr_counts = Counter(
        (res["repo"], m)
        for res in train_extracted.values()
        for m in res["models"]
    )
    all_train_entries: list[dict[str, Any]] = []
    for tid, res in sorted(train_extracted.items()):
        assert tid in train_tids_set
        repo = res["repo"]
        assert repo in OUTER_REPOS_7, f"Unexpected non-Train repo: {repo}"
        is_pos = res["dataset"] == "train_pos157" and tid != "scrapy__scrapy__pr8067"
        gold_set = set((labels_map.get(tid) or {}).get("gold_testcases") or []) if is_pos else set()
        for m, minfo in sorted(res["models"].items()):
            p0_s = set(minfo["canonical_p0"])
            fn_ids = sorted(gold_set - p0_s)
            fp_ids = sorted(p0_s - gold_set)
            pr_w = 1.0 / max(1, repo_pr_counts[(repo, m)])
            all_train_entries.append(
                {
                    "task_id": tid,
                    "model": m,
                    "repo_fold": repo,
                    "task": {"pr_weight": pr_w, "candidates": minfo["rows_by_id"]},
                    "target": {
                        "is_positive": is_pos,
                        "fn_candidate_ids": fn_ids,
                        "fp_candidate_ids": fp_ids,
                    },
                }
            )

    # 2) Nested 7-Repo LORO OOF selection on Train-197
    train_opt_a = {
        m: set(load_sanitized_v52_gate_decisions(sanitized_gate_csv=TRAIN_GATE_CSV, model_profile=m).keys())
        for m in MODELS
    }
    train_decisions: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in MODELS}
    train_feat_rows: dict[str, list[dict[str, Any]]] = {m: [] for m in MODELS}

    fold_states_by_repo: dict[str, dict[str, Any]] = {}
    for held_repo in OUTER_REPOS_7:
        inner_entries = [e for e in all_train_entries if e["repo_fold"] != held_repo]
        fold_state = fit_unified_single_pool_policy(inner_entries, widths=(8,), l2=50.0)
        fold_states_by_repo[held_repo] = fold_state
        for e in all_train_entries:
            if e["repo_fold"] != held_repo:
                continue
            tid = e["task_id"]
            m = e["model"]
            res_t = train_extracted[tid]
            p0_l = res_t["models"][m]["canonical_p0"]
            rows_m = res_t["models"][m]["rows_by_id"]
            dec = decide_routed_info_gate_and_slots(
                option_a_triggered=(tid in train_opt_a[m]),
                canonical_p0=p0_l,
                rows_by_id=rows_m,
                unified_state=fold_state,
                n_budget=8,
            )
            train_decisions[m][tid] = {**dec, "option_a_triggered": (tid in train_opt_a[m]), "canonical_p0": p0_l}
            for r in rows_m.values():
                train_feat_rows[m].append({**r, "task_id": tid, "model_profile": m, "tree_sha256": res_t["tree_sha256"]})

    # Audit Train-197 OOF Unified Top-8 Recall vs Legacy Sealed W6@8
    legacy_w6_by_mt: dict[tuple[str, str], dict[str, list[str]]] = {}
    if LEGACY_SEALED_W6_TRAIN_JSONL.is_file():
        for ln in LEGACY_SEALED_W6_TRAIN_JSONL.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                if int(o.get("n_budget") or o.get("k") or 0) == 8:
                    legacy_w6_by_mt[(str(o["model"]), str(o["task_id"]))] = {
                        "displayed_ids": list(
                            o.get("displayed_ids")
                            or o.get("ordered_candidates")
                            or (list(o.get("add_ids") or []) + list(o.get("rev_ids") or []))
                        ),
                        "rev_ids": list(o.get("rev_ids") or o.get("review_ids") or []),
                    }

    train_recall_audit: dict[str, dict[str, Any]] = {}
    for m in MODELS:
        u_fn_all = l_fn_all = u_fn_woken = l_fn_woken = u_tp_rev = l_tp_rev = 0
        for e in all_train_entries:
            if e["model"] != m or not e["target"]["is_positive"]:
                continue
            tid = e["task_id"]
            fn_s = set(e["target"]["fn_candidate_ids"])
            p0_s = set(train_extracted[tid]["models"][m]["canonical_p0"])
            tp_s = p0_s - set(e["target"]["fp_candidate_ids"])
            dec = train_decisions[m][tid]

            # Also check ungated full-156 unified Top-8 shortlist recall
            f_st = fold_states_by_repo[e["repo_fold"]]
            if dec["wake"]:
                u_full_disp = set(dec["displayed_ids"])
            else:
                u_add_raw, u_rev_raw = select_unified_topn_for_width(f_st, e["task"], n_budget=8)
                u_full_disp = set(u_add_raw) | set(u_rev_raw)
            u_fn_all += len(fn_s & u_full_disp)

            leg_rec = legacy_w6_by_mt.get((m, tid)) or {"displayed_ids": [], "rev_ids": []}
            leg_disp = set(leg_rec["displayed_ids"])
            leg_rev = set(leg_rec["rev_ids"])
            if tid in train_opt_a[m]:
                l_fn_woken += len(fn_s & leg_disp)
                l_tp_rev += len(tp_s & leg_rev)
            if dec["wake"]:
                u_fn_woken += len(fn_s & set(dec["displayed_ids"]))
                u_tp_rev += len(tp_s & set(dec["rev_ids"]))
            l_fn_all += len(fn_s & leg_disp)
        train_recall_audit[m] = {
            "legacy_w6_all156_fn_hits": l_fn_all,
            "unified_w6_all156_fn_hits": u_fn_all,
            "delta_all156_fn_hits": u_fn_all - l_fn_all,
            "legacy_w6_woken_fn_hits": l_fn_woken,
            "upgraded_woken_fn_hits": u_fn_woken,
            "delta_woken_fn_hits": u_fn_woken - l_fn_woken,
            "legacy_w6_woken_tp_exposed_to_review": l_tp_rev,
            "upgraded_woken_tp_exposed_to_review": u_tp_rev,
            "delta_tp_exposed_to_review": u_tp_rev - l_tp_rev,
        }

    # Render woken Train-197 prompts in parallel
    train_render_jobs = []
    for tid, res in sorted(train_extracted.items()):
        pm_dec = {
            m: train_decisions[m][tid]
            for m in MODELS
            if tid in train_decisions[m] and train_decisions[m][tid]["wake"]
        }
        if pm_dec:
            train_render_jobs.append(
                (
                    tid,
                    res["stage1_task_dir"],
                    res["base_sha"],
                    res["dataset"],
                    pm_dec,
                    contracts_map.get(tid),
                    str(DEFAULT_SOURCE_INDEX_CACHE),
                )
            )
    train_rendered: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for rmap in pool.map(_render_woken_task_material_worker, train_render_jobs):
            if rmap:
                first_tid = next(iter(rmap.values()))["task_id"]
                train_rendered[first_tid] = rmap

    train_split_summary = _write_split_materials_and_preflight(
        split_name="train197",
        split_out_dir=output_root / "train197",
        gate_csv=TRAIN_GATE_CSV,
        decisions_by_model=train_decisions,
        rendered_by_tid=train_rendered,
        features_rows_by_model=train_feat_rows,
        allow_dev_oos=False,
    )
    train_split_summary["recall_and_tp_exposure_audit"] = train_recall_audit

    # 3) Freeze unified ranker strictly ONCE on full Train-197 (`0` Dev-63 / Test-173 labels ever touched!)
    del labels_raw, labels_map  # Explicit firewall before Dev-63 zero-label preparation!
    full_u_state = fit_unified_single_pool_policy(all_train_entries, widths=(8,), l2=50.0)
    freeze_json_p = output_root / "unified-w6-train197-freeze.json"
    write_json(
        freeze_json_p,
        _serialize_unified_policy_state(
            full_u_state,
            "Train-197 (393 sealed dual-model records; 0 Dev-63 / Test-173 exposure)",
        ),
    )

    # 4) Prepare Zero-Label Dev-63 (`33 Active Dev + 30 Neg Dev`, `dev_labels_accessed = False`!)
    dev_cache_p = cache_sub / "dev63-unified-extracted.json"
    if dev_cache_p.is_file():
        dev_extracted = read_json(dev_cache_p)
    else:
        dev_tasks = _collect_split_stage1_metadata(
            DEV_STAGE1_ROOT,
            (("pos_dev33__A_stage1", "dev_pos33"), ("neg_dev30__A_stage1", "dev_neg30")),
            seals_path_by_model={m: HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl" for m in MODELS},
        )
        dev_jobs = [
            (tid, meta["task_dir"], meta["base_sha"], meta["dataset"], meta["p0_by_model"], str(DEV_SOURCE_INDEX_CACHE))
            for tid, meta in dev_tasks.items()
        ]
        dev_extracted = {}
        with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
            for res in pool.map(_extract_unified_task_worker, dev_jobs):
                dev_extracted[res["task_id"]] = res
        write_json(dev_cache_p, dev_extracted)

    dev_opt_a = {
        m: set(load_sanitized_v52_gate_decisions(sanitized_gate_csv=DEV_GATE_CSV, model_profile=m).keys())
        for m in MODELS
    }
    dev_decisions: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in MODELS}
    dev_feat_rows: dict[str, list[dict[str, Any]]] = {m: [] for m in MODELS}

    for tid, res in sorted(dev_extracted.items()):
        for m, minfo in sorted(res["models"].items()):
            p0_l = minfo["canonical_p0"]
            rows_m = minfo["rows_by_id"]
            dec = decide_routed_info_gate_and_slots(
                option_a_triggered=(tid in dev_opt_a[m]),
                canonical_p0=p0_l,
                rows_by_id=rows_m,
                unified_state=full_u_state,
                n_budget=8,
            )
            dev_decisions[m][tid] = {**dec, "option_a_triggered": (tid in dev_opt_a[m]), "canonical_p0": p0_l}
            for r in rows_m.values():
                dev_feat_rows[m].append({**r, "task_id": tid, "model_profile": m, "tree_sha256": res["tree_sha256"]})

    dev_render_jobs = []
    for tid, res in sorted(dev_extracted.items()):
        pm_dec = {
            m: dev_decisions[m][tid]
            for m in MODELS
            if tid in dev_decisions[m] and dev_decisions[m][tid]["wake"]
        }
        if pm_dec:
            dev_render_jobs.append(
                (
                    tid,
                    res["stage1_task_dir"],
                    res["base_sha"],
                    res["dataset"],
                    pm_dec,
                    contracts_map.get(tid),
                    str(DEV_SOURCE_INDEX_CACHE),
                )
            )
    dev_rendered: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for rmap in pool.map(_render_woken_task_material_worker, dev_render_jobs):
            if rmap:
                first_tid = next(iter(rmap.values()))["task_id"]
                dev_rendered[first_tid] = rmap

    dev_split_summary = _write_split_materials_and_preflight(
        split_name="dev63",
        split_out_dir=output_root / "dev63",
        gate_csv=DEV_GATE_CSV,
        decisions_by_model=dev_decisions,
        rendered_by_tid=dev_rendered,
        features_rows_by_model=dev_feat_rows,
        allow_dev_oos=True,
    )
    dev_split_summary["dev_labels_accessed"] = False
    dev_split_summary["test173_accessed"] = False

    summary_doc = {
        "schema": "v53-routed-info-offline-readiness-v1",
        "created_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "live_model_calls_made": 0,
        "api_spend_cny": 0.0,
        "dev_labels_accessed": False,
        "test173_accessed": False,
        "unified_train197_freeze_path": str(freeze_json_p),
        "unified_train197_freeze_sha256": sha256_file(freeze_json_p),
        "train197": train_split_summary,
        "dev63": dev_split_summary,
        "budget_quotes_cny": {
            "dev63_dual_model_expected_cny": round(
                sum(dev_split_summary["models"][m]["estimated_mean_cny"] for m in MODELS), 2
            ),
            "dev63_dual_model_worst_reserve_cny": round(
                sum(dev_split_summary["models"][m]["worst_case_reserve_cny"] for m in MODELS), 2
            ),
            "train197_dual_model_expected_cny": round(
                sum(train_split_summary["models"][m]["estimated_mean_cny"] for m in MODELS), 2
            ),
            "train197_dual_model_worst_reserve_cny": round(
                sum(train_split_summary["models"][m]["worst_case_reserve_cny"] for m in MODELS), 2
            ),
        },
    }
    write_json(output_root / "offline-readiness-summary.json", summary_doc)
    return summary_doc


def _deserialize_unified_policy_state(freeze_doc: dict[str, Any]) -> dict[str, Any]:
    def _deser_l2(d: dict[str, Any]) -> L2LogisticModel:
        mod = L2LogisticModel(l2=float(d.get("l2", 50.0)))
        mod.means = [float(x) for x in (d.get("means") or [])]
        mod.stds = [float(x) for x in (d.get("stds") or [])]
        mod.weights = [float(x) for x in (d.get("weights") or [])]
        mod.degenerate_prob = d.get("degenerate_prob", None)
        return mod

    return {
        "name": str(freeze_doc["policy_name"]),
        "l2": float(freeze_doc.get("l2", 50.0)),
        "add_model": _deser_l2(freeze_doc["add_model"]),
        "rev_model": _deser_l2(freeze_doc["rev_model"]),
        "tau_bands_by_n": {int(k): tuple(float(x) for x in v) for k, v in (freeze_doc.get("tau_bands_by_n") or {}).items()},
    }


def build_dev63_full63_materials(
    *,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    workers: int = 16,
) -> dict[str, Any]:
    """Build & T9d-audit full `Dev-63` (`63 DS + 63 GLM = 126` prompts, Always-Wake, `0` Dev labels accessed)."""
    freeze_json_p = output_root / "unified-w6-train197-freeze.json"
    if not freeze_json_p.is_file() or not (read_json(freeze_json_p).get("add_model") or {}).get("weights"):
        build_all_offline_routed_info_materials(output_root=output_root, workers=workers)
    full_u_state = _deserialize_unified_policy_state(read_json(freeze_json_p))
    contracts_map = load_cached_delta_contracts()

    cache_sub = output_root / "cache"
    cache_sub.mkdir(parents=True, exist_ok=True)
    dev_cache_p = cache_sub / "dev63-unified-extracted.json"
    if dev_cache_p.is_file():
        dev_extracted = read_json(dev_cache_p)
    else:
        dev_tasks = _collect_split_stage1_metadata(
            DEV_STAGE1_ROOT,
            (("pos_dev33__A_stage1", "dev_pos33"), ("neg_dev30__A_stage1", "dev_neg30")),
            seals_path_by_model={m: HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl" for m in MODELS},
        )
        dev_jobs = [
            (tid, meta["task_dir"], meta["base_sha"], meta["dataset"], meta["p0_by_model"], str(DEV_SOURCE_INDEX_CACHE))
            for tid, meta in dev_tasks.items()
        ]
        dev_extracted = {}
        with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
            for res in pool.map(_extract_unified_task_worker, dev_jobs):
                dev_extracted[res["task_id"]] = res
        write_json(dev_cache_p, dev_extracted)

    dev_opt_a = {
        m: set(load_sanitized_v52_gate_decisions(sanitized_gate_csv=DEV_GATE_CSV, model_profile=m).keys())
        for m in MODELS
    }
    dev_decisions: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in MODELS}
    dev_feat_rows: dict[str, list[dict[str, Any]]] = {m: [] for m in MODELS}

    for tid, res in sorted(dev_extracted.items()):
        for m, minfo in sorted(res["models"].items()):
            p0_l = minfo["canonical_p0"]
            rows_m = minfo["rows_by_id"]
            # Always-Wake (`option_a_triggered=True` passed to gate so all 63 tasks wake!)
            dec = decide_routed_info_gate_and_slots(
                option_a_triggered=True,
                canonical_p0=p0_l,
                rows_by_id=rows_m,
                unified_state=full_u_state,
                n_budget=8,
            )
            dev_decisions[m][tid] = {
                **dec,
                "option_a_triggered": (tid in dev_opt_a[m]),
                "canonical_p0": p0_l,
            }
            for r in rows_m.values():
                dev_feat_rows[m].append({**r, "task_id": tid, "model_profile": m, "tree_sha256": res["tree_sha256"]})

    dev_render_jobs = [
        (
            tid,
            res["stage1_task_dir"],
            res["base_sha"],
            res["dataset"],
            {m: dev_decisions[m][tid] for m in MODELS if tid in dev_decisions[m]},
            contracts_map.get(tid),
            str(DEV_SOURCE_INDEX_CACHE),
        )
        for tid, res in sorted(dev_extracted.items())
    ]
    dev_rendered: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for rmap in pool.map(_render_woken_task_material_worker, dev_render_jobs):
            if rmap:
                first_tid = next(iter(rmap.values()))["task_id"]
                dev_rendered[first_tid] = rmap

    full_summary = _write_split_materials_and_preflight(
        split_name="dev63_full63",
        split_out_dir=output_root / "dev63_full63",
        gate_csv=DEV_GATE_CSV,
        decisions_by_model=dev_decisions,
        rendered_by_tid=dev_rendered,
        features_rows_by_model=dev_feat_rows,
        allow_dev_oos=True,
    )
    full_summary["dev_labels_accessed"] = False
    full_summary["test173_accessed"] = False
    write_json(output_root / "dev63_full63/full63-readiness-summary.json", full_summary)
    return full_summary


def run_dev63_full63_online(
    *,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
    ds_parallel: int = 8,
    glm_parallel: int = 2,
    ds_slot_base: int = 20,
    glm_slot_base: int = 50,
    authorize_live: bool = False,
) -> dict[str, Any]:
    """Execute all `63 DS + 63 GLM = 126` `Dev-63` containers concurrently on disjoint 16-slot Docker rings."""
    split_dir = output_root / "dev63_full63"
    pub_feats = split_dir / "shared/dev63_full63-unified-public-features.jsonl"

    def _run_m(m: str) -> tuple[str, dict[str, Any]]:
        mat_m = split_dir / "materials" / m
        par = ds_parallel if m == "deepseek-flash" else min(2, glm_parallel)
        sb = ds_slot_base if m == "deepseek-flash" else glm_slot_base
        res_m = execute_v52_single_arm(
            plan_path=mat_m / "v52-plan.json",
            pilot_ids_path=mat_m / "pilot-ids.json",
            model_profile=m,
            output_dir=split_dir / "runs" / m,
            max_runs=63,
            max_parallel=par,
            slot_base=sb,
            authorize_live=authorize_live,
            public_features_jsonl=pub_feats,
            source_index_cache_dir=DEV_SOURCE_INDEX_CACHE,
            allow_dev_oos=True,
            enable_t12c_v2_w6_contract=True,
        )
        return m, res_m

    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for m_name, m_out in pool.map(_run_m, MODELS):
            results[m_name] = m_out
    return results


def _paired_perm_p(deltas: Sequence[float], n_perm: int = 10_000, seed: int = 20261229) -> float:
    nz = [float(d) for d in deltas if abs(d) > 1e-12]
    if not nz:
        return 1.0
    obs = abs(sum(deltas) / len(deltas))
    n = len(deltas)
    rng = random.Random(seed)
    ge = 0
    for _ in range(n_perm):
        s = sum(d if rng.getrandbits(1) else -d for d in nz)
        if abs(s / n) >= obs - 1e-12:
            ge += 1
    return round((ge + 1) / (n_perm + 1), 4)


def evaluate_dev63_full63(
    *,
    output_root: Path = DEFAULT_OUTPUT_ROOT,
) -> dict[str, Any]:
    """Score completed `126` (`63 DS + 63 GLM`) `Dev-63` runs (both Full-63 Always-Wake and Option-A slice)."""
    split_dir = output_root / "dev63_full63"
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)
    dev_cache = read_json(output_root / "cache/dev63-unified-extracted.json")

    dev_opt_a = {
        m: set(load_sanitized_v52_gate_decisions(sanitized_gate_csv=DEV_GATE_CSV, model_profile=m).keys())
        for m in MODELS
    }

    # Load historical Dev-63 baselines (`E_v52_HostVerified_B0` & `W6_8_S_E4_ND_T12cV2`)
    hist_by_task_csv = BENCH.parent.parent / "experiment-artifacts/analysis/v52-top-n-20261223/dev63-oos-eval/dev63-oos-by-task.csv"
    hist_f1_by_sys: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    if hist_by_task_csv.is_file():
        with hist_by_task_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                mk = str(row.get("model") or "")
                tk = str(row.get("task_id") or "")
                sk = str(row.get("system") or "")
                if mk and tk and sk and row.get("f1") is not None:
                    hist_f1_by_sys[sk][(mk, tk)] = float(row["f1"]) * (100.0 if float(row["f1"]) <= 1.0001 else 1.0)

    usd_to_cny = 7.25
    eval_by_model: dict[str, Any] = {}

    for m in MODELS:
        seals_f = HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl"
        p0_by_tid: dict[str, list[str]] = {}
        dset_by_tid: dict[str, str] = {}
        for ln in seals_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                p0_by_tid[str(r["task_id"])] = list(r.get("canonical_p0") or [])
        for tid, rmeta in dev_cache.items():
            dset_by_tid[tid] = str(rmeta["dataset"])

        runs_f = split_dir / "runs" / m / "v52-runs.jsonl"
        if not runs_f.is_file():
            raise FileNotFoundError(f"Missing completed v52-runs.jsonl for {m}: {runs_f}")
        live_by_tid: dict[str, dict[str, Any]] = {}
        for ln in runs_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                live_by_tid[str(o["task_id"])] = o

        pos_tids = sorted(t for t, d in dset_by_tid.items() if d == "dev_pos33")
        neg_tids = sorted(t for t, d in dset_by_tid.items() if d == "dev_neg30")

        # Usage & cost accounting across all 63 runs
        r_in, r_cache, r_out = RATES_PER_1M[m]
        tot_cny = 0.0
        in_toks: list[int] = []
        out_toks: list[int] = []
        elapseds: list[float] = []
        failures = 0
        for tid, lrec in live_by_tid.items():
            arm_r = lrec["arms"][V52_SINGLE_ARM]
            if arm_r.get("failure_reason"):
                failures += 1
            if arm_r.get("elapsed_seconds") is not None:
                elapseds.append(float(arm_r["elapsed_seconds"]))
            us = arm_r.get("usage") or {}
            if us.get("usage_status") == "COMPLETE":
                itk = int(us["input_tokens"])
                ctk = int(us["cached_input_tokens"])
                otk = int(us["output_tokens"])
                in_toks.append(itk)
                out_toks.append(otk)
                usd = ((itk - ctk) * r_in + ctk * r_cache + otk * r_out) / 1_000_000.0
                tot_cny += usd * usd_to_cny
            else:
                tot_cny += WORST_CASE_RESERVE_CNY_PER_RUN[m]

        def _score_variant(pred_fn: Any) -> dict[str, Any]:
            tp_sum = fp_sum = fn_sum = 0
            fn_rec = tp_lost = fp_add = fp_rem = 0
            exact_p0_tot = exact_p0_dmg = 0
            f1_all: dict[str, float] = {}
            f1_iss: list[float] = []
            f1_noiss: list[float] = []
            per_pr_changes: list[dict[str, Any]] = []

            for tid in pos_tids:
                gold = set(labels_map[tid]["gold_testcases"])
                p0_s = set(p0_by_tid[tid])
                p1_s = set(pred_fn(tid, p0_by_tid[tid]))
                p0_f1 = 100.0 * _set_prf(p0_s, gold)[2]
                p1_p, p1_r, p1_f1_raw = _set_prf(p1_s, gold)[:3]
                p1_f1 = 100.0 * p1_f1_raw
                f1_all[tid] = p1_f1

                if bool(dev_cache[tid]["has_inlined_issue"]):
                    f1_iss.append(p1_f1)
                else:
                    f1_noiss.append(p1_f1)

                if p0_s == gold:
                    exact_p0_tot += 1
                    if p1_s != gold:
                        exact_p0_dmg += 1

                tp_sum += len(p1_s & gold)
                fp_sum += len(p1_s - gold)
                fn_sum += len(gold - p1_s)

                r_tp = len((p1_s - p0_s) & gold)
                l_tp = len((p0_s - p1_s) & gold)
                a_fp = len((p1_s - p0_s) - gold)
                rm_fp = len((p0_s - p1_s) - gold)
                fn_rec += r_tp
                tp_lost += l_tp
                fp_add += a_fp
                fp_rem += rm_fp
                if p1_s != p0_s:
                    per_pr_changes.append(
                        {
                            "task_id": tid,
                            "has_inlined_issue": bool(dev_cache[tid]["has_inlined_issue"]),
                            "p0_f1": round(p0_f1, 2),
                            "p1_f1": round(p1_f1, 2),
                            "delta_f1_pp": round(p1_f1 - p0_f1, 2),
                            "fn_rescued": sorted((p1_s - p0_s) & gold),
                            "tp_lost": sorted((p0_s - p1_s) & gold),
                            "fp_added": sorted((p1_s - p0_s) - gold),
                            "fp_removed": sorted((p0_s - p1_s) - gold),
                        }
                    )

            neg_clean = 0
            neg_fp_methods = 0
            neg_polluted_tids: list[str] = []
            for tid in neg_tids:
                p0_s = set(p0_by_tid[tid])
                p1_s = set(pred_fn(tid, p0_by_tid[tid]))
                if len(p1_s) == 0:
                    neg_clean += 1
                else:
                    neg_fp_methods += len(p1_s)
                    if len(p0_s) == 0:
                        neg_polluted_tids.append(tid)

            micro_f1 = round(100.0 * (2 * tp_sum) / max(1, 2 * tp_sum + fp_sum + fn_sum), 4)
            return {
                "pos_tasks": len(pos_tids),
                "neg_tasks": len(neg_tids),
                "macro_f1_pct": round(sum(f1_all.values()) / len(pos_tids), 4),
                "micro_f1_pct": micro_f1,
                "with_inlined_issue_18_macro_f1_pct": round(sum(f1_iss) / max(1, len(f1_iss)), 4),
                "without_inlined_issue_15_macro_f1_pct": round(sum(f1_noiss) / max(1, len(f1_noiss)), 4),
                "FN_rec": fn_rec,
                "TP_lost": tp_lost,
                "FP_add": fp_add,
                "FP_rem": fp_rem,
                "exact_p0_damaged": f"{exact_p0_dmg}/{exact_p0_tot}",
                "neg_30_clean": f"{neg_clean}/{len(neg_tids)}",
                "neg_30_fp_methods": neg_fp_methods,
                "neg_30_newly_polluted": neg_polluted_tids,
                "changed_positive_prs": per_pr_changes,
                "_f1_by_tid": f1_all,
            }

        # Re-apply current `apply_v52_structured_delta` (`addition_verifier v1.2` with loop/subTest host alignment)
        plan_m = read_json(split_dir / "materials" / m / "v52-plan.json")
        plan_items_m = {str(it["task_id"]): it for it in (plan_m.get("items") or [])}
        p1_v12_by_tid: dict[str, list[str]] = {}
        for tid, lrec in live_by_tid.items():
            arm_r = lrec["arms"][V52_SINGLE_ARM]
            p0_l = p0_by_tid[tid]
            if arm_r.get("failure_reason"):
                p1_v12_by_tid[tid] = list(p0_l)
                continue
            s_add = list(arm_r.get("structured_add") or [])
            s_rem = list(arm_r.get("structured_remove") or [])
            if not s_add and not s_rem:
                p1_v12_by_tid[tid] = list(p0_l)
                continue
            it_m = plan_items_m[tid]
            tdir_p = Path(dev_cache[tid]["stage1_task_dir"])
            ws_p = tdir_p / "workspace"
            tmd_txt = (tdir_p / "experiment-inputs/task.md").read_text(encoding="utf-8")
            sidx_p = load_cached_source_index_payload(
                tree_sha256=str(dev_cache[tid]["tree_sha256"]),
                workspace_dir=ws_p,
                cache_dir=DEV_SOURCE_INDEX_CACHE,
            )
            re_m = apply_v52_structured_delta(
                repo_root=ws_p,
                canonical_p0=list(p0_l),
                delta={
                    "add": [str(x["test_id"]) for x in s_add],
                    "remove": [str(x["test_id"]) for x in s_rem],
                    "structured_add": s_add,
                    "structured_remove": s_rem,
                },
                task_markdown=tmd_txt,
                d_features_by_id=dev_cache[tid]["models"][m]["rows_by_id"],
                displayed_candidate_ids=list(it_m.get("displayed_candidate_ids") or []),
                rendered_repo_facts=list(it_m.get("rendered_repo_facts") or []),
                source_index_payload=sidx_p,
                source_index_cache_dir=DEV_SOURCE_INDEX_CACHE,
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=bool(it_m.get("allow_remove", True)),
                enable_extension_host_allowance=bool(it_m.get("enable_extension_host_allowance", True)),
            )
            p1_v12_by_tid[tid] = list(re_m["p1"])

        v_p0 = _score_variant(lambda tid, p0: p0)
        v_opt_a_v11 = _score_variant(
            lambda tid, p0: live_by_tid[tid]["arms"][V52_SINGLE_ARM]["p1"] if tid in dev_opt_a[m] else p0
        )
        v_full63_v11 = _score_variant(
            lambda tid, p0: live_by_tid[tid]["arms"][V52_SINGLE_ARM]["p1"]
        )
        v_opt_a_v12 = _score_variant(
            lambda tid, p0: p1_v12_by_tid[tid] if tid in dev_opt_a[m] else p0
        )
        v_full63_v12 = _score_variant(
            lambda tid, p0: p1_v12_by_tid[tid]
        )
        v_full63_raw = _score_variant(
            lambda tid, p0: live_by_tid[tid]["arms"][V52_SINGLE_ARM]["p1_structured_only"]
        )

        # Contrasts
        contrasts = []
        for lhs_name, lhs_f1, rhs_name, rhs_f1 in [
            ("V53_RoutedInfo_Full63_VerifierV12", v_full63_v12["_f1_by_tid"], "A_Native_P0", v_p0["_f1_by_tid"]),
            ("V53_RoutedInfo_OptionA_VerifierV12", v_opt_a_v12["_f1_by_tid"], "A_Native_P0", v_p0["_f1_by_tid"]),
            ("V53_RoutedInfo_Full63_VerifierV12", v_full63_v12["_f1_by_tid"], "V53_RoutedInfo_Full63_PreFixV11", v_full63_v11["_f1_by_tid"]),
            ("V53_RoutedInfo_Full63_PreFixV11", v_full63_v11["_f1_by_tid"], "A_Native_P0", v_p0["_f1_by_tid"]),
            ("V53_RoutedInfo_Full63_VerifierV12", v_full63_v12["_f1_by_tid"], "V53_RoutedInfo_Full63_RawUnfiltered", v_full63_raw["_f1_by_tid"]),
        ]:
            deltas = [lhs_f1[t] - rhs_f1[t] for t in pos_tids]
            w = sum(1 for d in deltas if d > 1e-6)
            l = sum(1 for d in deltas if d < -1e-6)
            t_cnt = len(pos_tids) - w - l
            contrasts.append(
                {
                    "lhs": lhs_name,
                    "rhs": rhs_name,
                    "delta_macro_f1_pp": round(sum(deltas) / len(pos_tids), 4),
                    "perm_p_value": _paired_perm_p(deltas),
                    "wins_ties_losses": f"{w}/{t_cnt}/{l}",
                }
            )

        for v_d in (v_p0, v_opt_a_v11, v_full63_v11, v_opt_a_v12, v_full63_v12, v_full63_raw):
            v_d.pop("_f1_by_tid", None)

        eval_by_model[m] = {
            "runs_completed": len(live_by_tid),
            "failures": failures,
            "mean_input_tokens": int(sum(in_toks) / max(1, len(in_toks))) if in_toks else None,
            "mean_output_tokens": int(sum(out_toks) / max(1, len(out_toks))) if out_toks else None,
            "mean_elapsed_sec": round(sum(elapseds) / max(1, len(elapseds)), 1) if elapseds else None,
            "measured_cost_cny": round(tot_cny, 4),
            "variants": {
                "A_Native_P0": v_p0,
                "V53_RoutedInfo_OptionA_PreFixV11": v_opt_a_v11,
                "V53_RoutedInfo_Full63_PreFixV11": v_full63_v11,
                "V53_RoutedInfo_OptionA_VerifierV12": v_opt_a_v12,
                "V53_RoutedInfo_Full63_VerifierV12": v_full63_v12,
                "V53_RoutedInfo_Full63_RawUnfiltered": v_full63_raw,
            },
            "paired_contrasts": contrasts,
        }

    out_rep = {
        "schema": "v53-routed-info-dev63-full63-eval-v1",
        "evaluated_at": now_utc(),
        "total_runs_completed": sum(eval_by_model[m]["runs_completed"] for m in MODELS),
        "total_measured_cost_cny": round(sum(eval_by_model[m]["measured_cost_cny"] for m in MODELS), 4),
        "models": eval_by_model,
    }
    write_json(split_dir / "dev63-full63-evaluation-report.json", out_rep)
    return out_rep


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build, run & evaluate Mainline Upgraded Stage-2 (`Unified Top-N + 3 Validated Rules`)."
    )
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT_ROOT)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--prepare-all-offline", action="store_true")
    parser.add_argument("--prepare-dev63-full63", action="store_true")
    parser.add_argument("--run-dev63-full63", action="store_true")
    parser.add_argument("--evaluate-dev63-full63", action="store_true")
    parser.add_argument("--ds-parallel", type=int, default=8)
    parser.add_argument("--glm-parallel", type=int, default=2)
    parser.add_argument("--ds-slot-base", type=int, default=20)
    parser.add_argument("--glm-slot-base", type=int, default=50)
    parser.add_argument("--authorize-live-models", action="store_true")
    args = parser.parse_args(argv)

    ran_any = False
    if args.prepare_all_offline:
        ran_any = True
        res = build_all_offline_routed_info_materials(output_root=args.output_root, workers=args.workers)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.prepare_dev63_full63:
        ran_any = True
        res = build_dev63_full63_materials(output_root=args.output_root, workers=args.workers)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.run_dev63_full63:
        ran_any = True
        res = run_dev63_full63_online(
            output_root=args.output_root,
            ds_parallel=args.ds_parallel,
            glm_parallel=args.glm_parallel,
            ds_slot_base=args.ds_slot_base,
            glm_slot_base=args.glm_slot_base,
            authorize_live=args.authorize_live_models,
        )
        print(json.dumps({"online_dispatch_results": res}, indent=2, ensure_ascii=False))
    if args.evaluate_dev63_full63:
        ran_any = True
        res = evaluate_dev63_full63(output_root=args.output_root)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if not ran_any:
        res = build_all_offline_routed_info_materials(output_root=args.output_root, workers=args.workers)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
