"""End-to-End Funnel FN-Rescue Suite (`v5.6-FunnelRescue`): `T12c-v3` + Primary Card Promotion + AST Micro-Slice + Add-Only Wake.

Co-designed with `Gemini Neon (High)` (`28e63dfa-f85e-4c2e-99c3-685ffb37ca21`) under strict anti-leakage
and `<= 100 CNY` online budget governance:

- **Wave 0 (`¥0.00` Offline)**:
  - Evaluates `T12c-v3` (`has_top8_mirror_table_host` + empty-`P0` 3-item cluster allowance + `in_qualified_d_pool`
    + raw `RQ4` zero-focal-execution counterevidence veto) offline against cached `Train-197` runs.
- **Wave 1 (`Train-197` Woken Delta-Only Online Verification)**:
  - Stays on proven `W6_8_S_E4_ND` (`S+Repo+CS` + `05_PREP_FIXTURE_SCOPE`).
  - Enables surgical `Rule 1` (`zero_review_shield -> allow_remove = False`) slot liberation while preserving
    `rev_ids` whenever `allow_remove = True` (preserving 100% of `FP_rem`).
  - Promotes up to 2 high-specificity `RQ4 (D1/D2)` / `RQ2 (H0 fn cochange)` / `RQ3 (<=2h indirect)` discoveries
    directly into Primary Cards (backfilling liberated `P0` slots + upgrading weak 1-channel tail slots `#7-8`).
  - Replaces bare-name supplementary menus on `G1 U G2 U G3` tasks with `<= 820 B` AST Micro-Slices
    (`@parametrize` / `call:` / `chk:`), keeping 100% of prompts `<= 8,192 B` (`T9d`).
  - Dispatches ONLY woken tasks whose `displayed_ids` or `menu` actually changed vs `W6_8_S_E4_ND`!
- **Wave 2 (`Train-197` Surgical Add-Only Locked-Task Wake `W-Add1 U W-Add2`, `allow_remove = False`)**:
  - Wakes ONLY grounded locked `|P0| == 0` (`W-Add1`) and cross-module `exact_prod_binding` / uncovered
    ultra-specific dynamic `D1` tasks (`W-Add2`) strictly under `allow_remove = False` (`TP_lost == 0`).
- **Wave 3 (Single Locked Zero-Label Out-of-Sample `Dev-63` Blind Evaluation)**:
  - Builds `Dev-63` (`33` Pos + `30` Neg) materials with `dev_labels_accessed = False`, reuses cached
    byte-identical `W6_8_S_E4_ND` OOS runs, executes ONLY delta/woken containers once, and evaluates OOS.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import _get_git_head_sha
from .v52_loro_eval import _set_prf
from .v52_single_arm_runner import (
    RATES_PER_1M,
    execute_v52_single_arm,
    load_cached_source_index_payload,
    preflight_v52_single_arm_run,
)
from .v52_state_features import DEFAULT_SOURCE_INDEX_CACHE, DEFAULT_STAGE1_ROOT
from .v52_structured_contract import (
    V52_SINGLE_ARM,
    _v52_prompt_prefix_and_suffix,
    apply_v52_structured_delta,
    is_generic_meta_test_file,
    load_sanitized_v52_gate_decisions,
    render_v52_selective_prompt_with_offsets,
    verify_assembled_v52_single_arm_prompt,
)
from .v52_w6_dev63_oos_suite import (
    DEFAULT_DEV63_OOS_ROOT,
    DEV_SPLIT_SUBDIRS,
    DEV_STAGE1_ROOT,
    HIST_DEV63_GATE_CSV,
    HIST_DEV63_ROOT,
    HIST_DEV63_SOURCE_CACHE,
)
from .v52_w6_ranker import is_pure_tp_conjunction
from .v53_routed_info_stage2_suite import (
    CACHED_CONTRACTS_DIR,
    DEFAULT_OUTPUT_ROOT as V53_OUTPUT_ROOT,
    FORBIDDEN_ORACLE_SUBSTRINGS,
    HOST_TRAIN_LABELS_JSON,
    MODELS,
    WORST_CASE_RESERVE_CNY_PER_RUN,
    classify_routed_info_profile,
    load_cached_delta_contracts,
    render_default_delta_contract_block,
)
from .v54_ac_history_indirect_suite import (
    DEFAULT_GIT_CACHE_DIR,
    DEFAULT_V54_OUTPUT_ROOT,
    DEFAULT_W6_PURE_STATIC_ROOT,
    _paired_perm_p,
    extract_title_focus_tokens,
)
from .v55_rq4_dynamic_coverage_suite import (
    DEFAULT_V55_OUTPUT_ROOT,
    build_additive_rq234_selection,
    select_pre_task_target_test_files_for_tracing,
    select_rq234_two_level_candidates,
    should_attach_on_demand_rq234_menu,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    DynamicCoverageHit,
    IndirectCallHit,
    PreTaskCoChangeLedger,
    TaskDynamicTraceLedger,
    build_or_load_source_index,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    discover_dynamic_coverage_candidates,
    discover_indirect_call_candidates,
    ensure_bundle_covers_candidates,
    extract_base_prod_implicit_spec,
    extract_d_layer_structural_features,
    extract_pre_task_cochange_signals,
    extract_task_clues,
    extract_task_convention_context,
    extract_task_evidence,
    extract_task_structural_facts,
    load_sealed_trace_bundle_ledger,
    make_unavailable_dynamic_ledger,
    render_five_arm_evidence_blocks,
    render_location_pair,
    score_candidate_convention_profile,
)

V56_VERSION = "v56.2-funnel-fn-rescue-rq234-t12cv3.2"
HARD_BUDGET_CAP_CNY = 95.0  # 5 CNY safety margin inside authorized 100.0 CNY budget
CONSERVATIVE_CNY_PER_RUN = {
    "deepseek-flash": 0.085,
    "glm-5-3-flash": 0.170,
}
MICRO_MENU_MAX_BYTES = 1480
G1_MICRO_MENU_MAX_BYTES = 680
DEFAULT_WAVE1_SUBDIR = "wave1_6_v562_final"


# ============================================================================
# 0. Strict Cumulative Online CNY Budget Ledger & Fail-Closed Guard
# ============================================================================


def _budget_ledger_path(output_root: Path) -> Path:
    return output_root / "online-budget-ledger.json"


def load_budget_ledger(output_root: Path = DEFAULT_V55_OUTPUT_ROOT) -> dict[str, Any]:
    p = _budget_ledger_path(output_root)
    if p.is_file():
        return read_json(p)
    return {
        "schema": "v56-online-budget-ledger-v1",
        "authorized_cap_cny": 100.0,
        "hard_stop_ceiling_cny": HARD_BUDGET_CAP_CNY,
        "total_measured_cny": 0.0,
        "waves": [],
    }


def check_budget_before_wave(
    *,
    output_root: Path,
    wave_name: str,
    ds_runs: int,
    glm_runs: int,
    hard_ceiling_cny: float = HARD_BUDGET_CAP_CNY,
) -> dict[str, Any]:
    ledger = load_budget_ledger(output_root)
    spent = float(ledger.get("total_measured_cny") or 0.0)
    est = (
        int(ds_runs) * CONSERVATIVE_CNY_PER_RUN["deepseek-flash"]
        + int(glm_runs) * CONSERVATIVE_CNY_PER_RUN["glm-5-3-flash"]
    )
    if spent + est > hard_ceiling_cny:
        raise RuntimeError(
            f"Budget guardrail blocked {wave_name}: prior_spent={spent:.4f} CNY + est={est:.4f} CNY "
            f"= {spent + est:.4f} CNY > hard_ceiling={hard_ceiling_cny:.2f} CNY"
        )
    return {
        "wave": wave_name,
        "prior_spent_cny": round(spent, 4),
        "estimated_wave_cny": round(est, 4),
        "remaining_after_est_cny": round(hard_ceiling_cny - (spent + est), 4),
    }


def record_wave_measured_cost(
    *,
    output_root: Path,
    wave_name: str,
    ds_runs: int,
    glm_runs: int,
    ds_cny: float,
    glm_cny: float,
) -> dict[str, Any]:
    ledger = load_budget_ledger(output_root)
    waves = [w for w in (ledger.get("waves") or []) if w.get("wave") != wave_name]
    waves.append(
        {
            "wave": wave_name,
            "recorded_at": now_utc(),
            "ds_runs": int(ds_runs),
            "glm_runs": int(glm_runs),
            "ds_measured_cny": round(float(ds_cny), 4),
            "glm_measured_cny": round(float(glm_cny), 4),
            "wave_total_cny": round(float(ds_cny) + float(glm_cny), 4),
        }
    )
    ledger["waves"] = waves
    ledger["total_measured_cny"] = round(sum(float(w["wave_total_cny"]) for w in waves), 4)
    output_root.mkdir(parents=True, exist_ok=True)
    write_json(_budget_ledger_path(output_root), ledger)
    return ledger


# ============================================================================
# 1. Purely Pre-Task AST Micro-Slice Extractor & Compact Menu Renderer (`<= 820 B`)
# ============================================================================

_ASSERT_CALL_NAMES = frozenset({
    "raises", "warns", "deprecated_call", "assertRaises", "assertRaisesRegex",
    "assertWarns", "assertEqual", "assertNotEqual", "assertTrue", "assertFalse",
    "assertIn", "assertNotIn", "assertIsNone", "assertIsNotNone", "subTest",
})


def _compact_ast_unparse(node: ast.AST, max_chars: int = 44) -> str:
    try:
        s = ast.unparse(node)
    except Exception:
        return ""
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        s = s[: max_chars - 3].rstrip() + "..."
    return s


def extract_test_ast_micro_slice(
    *,
    ws: Path,
    index: Any,
    test_id: str,
    focal_tokens: set[str] | None = None,
) -> str:
    """Extract a `<= 105 B` pre-task AST micro-slice (`@parametrize` | `call: ...` | `chk: ...`) for a test method."""
    t_rec = index.tests_by_id.get(test_id)
    if not t_rec:
        return ""
    rel_p = str(t_rec.get("rel_path") or test_id.split("::", 1)[0])
    d_start = int(t_rec.get("decorator_start_line") or t_rec.get("lineno") or 1)
    l_start = int(t_rec.get("lineno") or d_start)
    l_end = int(t_rec.get("end_lineno") or l_start)
    fp = ws / rel_p
    if not fp.is_file():
        return ""

    try:
        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""

    raw_chunk = "\n".join(lines[max(0, d_start - 1) : min(len(lines), l_end)])
    foc = {t.lower().strip("_") for t in (focal_tokens or set()) if len(t) >= 3}

    host_tag = ""
    pm = re.findall(r"parametrize\(\s*['\"]([^'\"]+)['\"]", raw_chunk)
    if pm:
        axes = ",".join(a.strip() for a in pm[0].split(",")[:3])[:26]
        host_tag = f"@parametrize({axes})"
    elif "subTest(" in raw_chunk:
        host_tag = "subTest-loop"

    # Dedent snippet and parse AST of the single method for clean call + assertion extraction
    fn_lines = lines[max(0, d_start - 1) : min(len(lines), l_end)]
    if not fn_lines:
        return host_tag
    indent = len(fn_lines[0]) - len(fn_lines[0].lstrip())
    dedented = "\n".join((ln[indent:] if len(ln) >= indent else ln.lstrip()) for ln in fn_lines)

    best_call = ""
    best_call_is_focal = False
    best_chk = ""

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            mod = ast.parse(dedented)
        for node in ast.walk(mod):
            if isinstance(node, ast.For) and not host_tag:
                host_tag = "for-case"
            elif isinstance(node, ast.Call):
                fn_n = ""
                if isinstance(node.func, ast.Name):
                    fn_n = node.func.id
                elif isinstance(node.func, ast.Attribute):
                    fn_n = node.func.attr
                if not fn_n:
                    continue
                if fn_n in _ASSERT_CALL_NAMES or fn_n.startswith("assert"):
                    if not best_chk and fn_n != "subTest":
                        best_chk = _compact_ast_unparse(node, 38)
                else:
                    is_f = fn_n.lower().strip("_") in foc
                    if is_f and not best_call_is_focal:
                        best_call = _compact_ast_unparse(node, 42)
                        best_call_is_focal = True
                    elif not best_call:
                        best_call = _compact_ast_unparse(node, 42)
            elif isinstance(node, ast.Assert) and not best_chk:
                best_chk = "assert " + _compact_ast_unparse(node.test, 34)
    except SyntaxError:
        for raw_ln in lines[max(0, l_start) : min(len(lines), l_end)]:
            st = raw_ln.strip()
            if not st or st.startswith("#"):
                continue
            if ("assert" in st or "raises(" in st) and not best_chk:
                best_chk = st[:38]
            elif "(" in st and not best_call:
                best_call = st[:42]

    parts: list[str] = []
    if host_tag:
        parts.append(f"`{host_tag}`")
    if best_call:
        parts.append(f"call `{best_call}`")
    if best_chk:
        parts.append(f"chk `{best_chk}`")
    out = " | ".join(parts)
    if len(out.encode("utf-8")) > 112:
        out = out.encode("utf-8")[:109].decode("utf-8", errors="ignore").rstrip() + "..."
    return out


def render_micro_sliced_ondemand_menu(
    *,
    ws: Path,
    index: Any,
    representative_files: Sequence[str],
    menu_ids_by_file: dict[str, list[str]],
    menu_tags_by_id: dict[str, list[str]],
    primary_top8_set: set[str],
    focal_tokens: set[str],
    max_files: int = 5,
    max_methods_per_file: int = 7,
    max_micro_sliced_items: int = 7,
    max_bytes: int = MICRO_MENU_MAX_BYTES,
) -> tuple[str, int, list[str]]:
    """Render `<= 1,480 B` On-Demand Gap-Fill Menu: top items get AST Call+Assertion Micro-Slices, rest stay compact."""
    header = (
        "## Additional Multi-Modal Gap-Fill Candidates & AST Micro-Slices\n"
        "- Add an item below ONLY when its call/assertion/table evidence proves a direct behavioral conflict "
        "or canonical parameter-table gap omitted by `P0`:"
    )
    lines = [header]
    used_bytes = len(header.encode("utf-8")) + 1
    rendered_ids: list[str] = []
    f_added = 0
    sliced_cnt = 0

    for fp in representative_files:
        if f_added >= max_files:
            break
        cids = [c for c in (menu_ids_by_file.get(fp) or []) if c not in primary_top8_set][:max_methods_per_file]
        if not cids:
            continue
        f_hdr = f"- [F{f_added + 1}] `{fp}`:"
        f_hdr_b = len((f_hdr + "\n").encode("utf-8"))
        if used_bytes + f_hdr_b + 52 > max_bytes:
            break

        m_lines: list[str] = []
        m_ids_ok: list[str] = []
        cur_b = used_bytes + f_hdr_b
        for idx_m, cid in enumerate(cids):
            t_rec = index.tests_by_id.get(cid) or {}
            qual = str(t_rec.get("qual_name") or (cid.split("::", 1)[1] if "::" in cid else cid))
            l_s = int(t_rec.get("decorator_start_line") or t_rec.get("lineno") or 1)
            l_e = int(t_rec.get("end_lineno") or l_s)
            tgs_list = list((menu_tags_by_id.get(cid) or [])[:3])
            tgs = ",".join(tgs_list)
            tg_s = f" ({tgs})" if tgs else ""

            want_slice = (
                sliced_cnt < max_micro_sliced_items
                and (idx_m < 2 or any(t.startswith(("D:", "DP:", "H0:", "Tbl")) for t in tgs_list))
            )
            ms_s = ""
            if want_slice:
                mslice = extract_test_ast_micro_slice(ws=ws, index=index, test_id=cid, focal_tokens=focal_tokens)
                if mslice:
                    ms_s = f" -> {mslice}"
            ln = f"  * `{qual}` [L{l_s}-L{l_e}]{tg_s}{ms_s}"
            ln_b = len((ln + "\n").encode("utf-8"))
            if cur_b + ln_b > max_bytes and ms_s:
                # Fallback to compact 1-line entry without micro-slice so recall is never dropped by budget!
                ln = f"  * `{qual}` [L{l_s}-L{l_e}]{tg_s}"
                ln_b = len((ln + "\n").encode("utf-8"))
                ms_s = ""
            if cur_b + ln_b > max_bytes:
                continue
            if ms_s:
                sliced_cnt += 1
            m_lines.append(ln)
            m_ids_ok.append(cid)
            cur_b += ln_b

        if m_lines:
            lines.append(f_hdr)
            lines.extend(m_lines)
            rendered_ids.extend(m_ids_ok)
            used_bytes = cur_b
            f_added += 1

    if not rendered_ids:
        return "", 0, []
    txt = "\n".join(lines)
    return txt, len(txt.encode("utf-8")), rendered_ids


# ============================================================================
# 2. Rule 1 Slot Liberation + Primary Card Promotion + Add-Only Wake Gates
# ============================================================================


def check_rule1_zero_review_shield(
    canonical_p0: Sequence[str],
    rows_by_id: dict[str, dict[str, Any]],
) -> bool:
    """Exact `Rule 1` (`v5.3` validated 3-cell shield): `1 <= |P0| <= 9` direct-bound draft -> `allow_remove = False`."""
    p0_list = list(canonical_p0)
    n_p0 = len(p0_list)
    if not (1 <= n_p0 <= 9):
        return False
    p0_rows = [rows_by_id[c] for c in p0_list if c in rows_by_id]
    if len(p0_rows) != n_p0:
        return False
    all_direct_no_omitted = all(
        bool(r.get("ep_symbol_call")) and (not bool(r.get("b_has_omitted_default")))
        for r in p0_rows
    )
    singleton_direct_assert = (
        n_p0 == 1
        and bool(p0_rows[0].get("ep_symbol_call"))
        and bool(p0_rows[0].get("a_local_assertion", True))
    )
    all_pure_tp = all(is_pure_tp_conjunction(r) for r in p0_rows)
    return bool(all_direct_no_omitted or singleton_direct_assert or all_pure_tp)


def select_promoted_primary_cards_and_menu(
    *,
    ws: Path,
    index: Any,
    task_markdown: str,
    canonical_p0: Sequence[str],
    base_top8_ids: Sequence[str],
    pool_rows_by_id: dict[str, dict[str, Any]],
    cochange_ledger: PreTaskCoChangeLedger | None,
    indirect_hits_by_id: dict[str, IndirectCallHit],
    dynamic_hits_by_id: dict[str, DynamicCoverageHit],
    conv_profiles_by_id: dict[str, dict[str, float]],
    net_new_api_veto: bool,
    has_inlined_issue: bool,
    force_allow_remove_false: bool = False,
    max_tail_promotions: int = 2,
    max_promoted_per_file: int = 2,
    mode: str = "woken_w6",
    orig_w6_arm: str = "",
    contract_doc: dict[str, Any] | None = None,
    clues: Any = None,
    spec: Any = None,
) -> dict[str, Any]:
    """`v5.6.1` Dual-Regime Selector (Rule A for `|P0| >= 1`, Rule B for `|P0| == 0`).

    - **Rule A (`|P0| >= 1`)**:
      * Strictly Primary-Card-Only (`ZERO` bottom text menu, `ZERO` `Delta S` injection).
      * Leaves all `allow_remove == True` tasks 100% untouched (`clean_base_top8`, byte-identical `W6` reuse).
      * On `allow_remove == False` (`Rule 1` `zero_review_shield` or `W_Add2a`), liberates `P0` slots and promotes
        high-specificity `RQ4 / RQ2 / RQ3` discoveries (`max_promoted_per_file = 2`) directly into Primary Cards.
    - **Rule B (`|P0| == 0`)**:
      * Preserves `W6` Top-8 intact on `woken_w6` (allowing up to `max_tail_promotions` tail upgrades on `W_Add1`).
      * Splices a tight `<= 680 B` (`2` files x `3` methods) AST Micro-Sliced Menu ONLY when `G1` scattered
        (`top8_files >= 3`, or `W_Add1` on-demand gap) and `not net_new_api_veto`.
      * Injects `< 550 B` `Delta S` (`render_default_delta_contract_block`) into prefix ONLY when routed profile is
        `S+ExtHost` (and `is_g1_scattered` on `woken_w6` so concentrated `|P0| == 0` stays byte-identical to `W6`).
    """
    p0_set = set(canonical_p0)
    n_p0 = len(p0_set)
    tmd_low = (task_markdown or "").lower()
    rule1_shield = check_rule1_zero_review_shield(canonical_p0, pool_rows_by_id)
    allow_remove = False if (force_allow_remove_false or rule1_shield or n_p0 == 0) else True
    clean_base_top8 = [c for c in base_top8_ids if c in index.tests_by_id][:8]

    # Fast path under Rule A: `|P0| >= 1` with `allow_remove == True` stays 100% untouched W6!
    if n_p0 >= 1 and allow_remove:
        return {
            "allow_remove": True,
            "rule1_zero_review_shield": False,
            "routed_profile": "S+ConflictE4",
            "delta_contract_block": "",
            "displayed_ids": clean_base_top8,
            "promoted_ids": [],
            "ondemand_attached": False,
            "gate_reason": "ruleA_allow_remove_preserve_w6",
            "menu_markdown": "",
            "menu_bytes": 0,
            "menu_ids": [],
            "all_exposed_ids": list(clean_base_top8),
            "cards_changed": False,
            "prompt_changed": False,
        }

    # Build Arm1 (RQ23), Arm2 (RQ34), and Arm3 (RQ234) selections + G1/G2/G3 on-demand decision
    sel_rq23 = select_rq234_two_level_candidates(
        index=index,
        task_markdown=task_markdown,
        canonical_p0=canonical_p0,
        base_top8_ids=base_top8_ids,
        pool_rows_by_id=pool_rows_by_id,
        cochange_ledger=cochange_ledger,
        indirect_hits_by_id=indirect_hits_by_id,
        dynamic_hits_by_id=None,
        conv_profiles_by_id=conv_profiles_by_id,
    )
    od_rq23, rsn_rq23 = should_attach_on_demand_rq234_menu(
        canonical_p0=canonical_p0,
        top8_ids=base_top8_ids,
        selection=sel_rq23,
        net_new_api_veto=net_new_api_veto,
        has_inlined_issue=has_inlined_issue,
        cochange_ledger=cochange_ledger,
        dynamic_hits_by_id=None,
    )
    sel_rq34 = select_rq234_two_level_candidates(
        index=index,
        task_markdown=task_markdown,
        canonical_p0=canonical_p0,
        base_top8_ids=base_top8_ids,
        pool_rows_by_id=pool_rows_by_id,
        cochange_ledger=None,
        indirect_hits_by_id=indirect_hits_by_id,
        dynamic_hits_by_id=dynamic_hits_by_id,
        conv_profiles_by_id=conv_profiles_by_id,
    )
    sel_rq234, od_rq234, rsn_rq234, _ = build_additive_rq234_selection(
        index=index,
        task_markdown=task_markdown,
        canonical_p0=canonical_p0,
        base_top8_ids=base_top8_ids,
        pool_rows_by_id=pool_rows_by_id,
        cochange_ledger=cochange_ledger,
        indirect_hits_by_id=indirect_hits_by_id,
        dynamic_hits_by_id=dynamic_hits_by_id,
        conv_profiles_by_id=conv_profiles_by_id,
        base_rq23_selection=sel_rq23,
        arm2_rq34_selection=sel_rq34,
        base_rq23_ondemand_attached=od_rq23,
        base_rq23_ondemand_reason=rsn_rq23,
        net_new_api_veto=net_new_api_veto,
    )

    m_co_counts = (cochange_ledger.method_cochange_counts if cochange_ledger else {}) or {}
    f_co_scores = (cochange_ledger.file_cochange_scores if cochange_ledger else {}) or {}
    arm3_menu_only = [c for c in sel_rq234.all_exposed_ids if c not in set(clean_base_top8) and c not in p0_set]
    arm3_order = {cid: idx_i for idx_i, cid in enumerate(arm3_menu_only)}

    promo_scored: list[tuple[int, int, float, str]] = []
    cand_pool = set(arm3_menu_only) | set(dynamic_hits_by_id.keys()) | set(indirect_hits_by_id.keys())

    for cid in cand_pool:
        if cid in p0_set or cid not in index.tests_by_id:
            continue
        fp_c = cid.split("::", 1)[0]
        if is_generic_meta_test_file(fp_c, tmd_low):
            continue
        lf_c = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
        dh = dynamic_hits_by_id.get(cid)
        ih = indirect_hits_by_id.get(cid)
        h0_m = int(m_co_counts.get(f"{fp_c}::{lf_c}", 0))
        h0_f = float(f_co_scores.get(fp_c, 0.0))
        tgs_c = set(sel_rq234.menu_tags_by_id.get(cid) or [])
        in_arm3_top = cid in arm3_order

        if net_new_api_veto:
            continue

        tier = 0
        boost = 0.0
        if in_arm3_top and "Tbl" in tgs_c and ("Tgt" in tgs_c or "Call" in tgs_c or dh is not None or h0_f >= 0.35):
            tier = 5
            boost = 20.0 - 0.5 * arm3_order[cid]
        elif (
            dh is not None
            and in_arm3_top
            and (
                (dh.bridge_channel == "D1_target_exec" and dh.covering_test_count <= 10 and dh.min_call_depth <= 2 and dh.dynamic_score >= 10.5)
                or (dh.bridge_channel == "D2_p0_shared_exec" and dh.covering_test_count <= 6 and dh.min_call_depth <= 2 and dh.dynamic_score >= 8.8)
            )
        ):
            tier = 4
            boost = float(dh.dynamic_score) + (4.0 if "Tgt" in tgs_c or "Body" in tgs_c else 0.0)
        elif in_arm3_top and (h0_m >= 1 or (h0_f >= 0.40 and arm3_order[cid] <= 3)):
            tier = 3
            boost = 12.0 + 2.0 * h0_m + 4.0 * h0_f - 0.4 * arm3_order[cid]
        elif (
            in_arm3_top
            and ih is not None
            and (ih.prod_hops + ih.test_hops) <= 2
            and float(ih.indirect_score) >= 6.0
        ):
            tier = 2
            boost = float(ih.indirect_score)
        elif (
            dh is not None
            and dh.bridge_channel == "D1_target_exec"
            and dh.covering_test_count <= 8
            and dh.min_call_depth <= 2
            and dh.dynamic_score >= 11.5
        ):
            tier = 1
            boost = float(dh.dynamic_score)

        if tier > 0:
            promo_scored.append((-tier, arm3_order.get(cid, 500), -boost, cid))

    promo_scored.sort()
    promo_queue = [cid for _, _, _, cid in promo_scored]
    promoted_per_file: Counter[str] = Counter()
    promoted_ids: list[str] = []

    # ------------------------------------------------------------------
    # Rule A (`|P0| >= 1`, `allow_remove == False`): Pure 8-Card Promotion, ZERO Menu
    # ------------------------------------------------------------------
    if n_p0 >= 1:
        w6_p0_slots = sum(1 for c in clean_base_top8 if c in p0_set)
        w6_nonp0_exact = sum(
            1
            for c in clean_base_top8
            if c not in p0_set
            and str((pool_rows_by_id.get(c) or {}).get("a_target_call_match") or "") == "exact_prod_binding"
        )
        # Slot-liberation deficit gate (`v5.6.2`): when <= 1 slot is occupied by P0, >= 3 non-P0 slots
        # already hold `exact_prod_binding` direct callers, AND W6 already includes `Repo` structural facts
        # (`orig_w6_arm != "S"`), preserve cached W6 prompt untouched!
        if mode == "woken_w6" and orig_w6_arm != "S" and w6_p0_slots <= 1 and w6_nonp0_exact >= 3:
            return {
                "allow_remove": False,
                "rule1_zero_review_shield": rule1_shield,
                "routed_profile": "S+ConflictE4",
                "delta_contract_block": "",
                "displayed_ids": clean_base_top8,
                "promoted_ids": [],
                "ondemand_attached": False,
                "gate_reason": "ruleA_rich_w6_exact_preserve",
                "menu_markdown": "",
                "menu_bytes": 0,
                "menu_ids": [],
                "all_exposed_ids": list(clean_base_top8),
                "cards_changed": False,
                "prompt_changed": False,
            }

        working_top8 = [c for c in clean_base_top8 if c not in p0_set]
        working_set = set(working_top8)
        can_promote = bool(od_rq234 or any(-t >= 3 for t, _, _, _ in promo_scored))
        if len(working_top8) < 8 and can_promote:
            for pcid in promo_queue:
                fp_p = pcid.split("::", 1)[0]
                if pcid not in working_set and promoted_per_file[fp_p] < max_promoted_per_file:
                    working_top8.append(pcid)
                    working_set.add(pcid)
                    promoted_ids.append(pcid)
                    promoted_per_file[fp_p] += 1
                    if len(working_top8) == 8:
                        break
        if len(working_top8) < 8 and (promoted_ids or mode == "locked_candidate") and not net_new_api_veto:
            for rcid in arm3_menu_only:
                fp_r = rcid.split("::", 1)[0]
                if (
                    rcid not in working_set
                    and promoted_per_file[fp_r] < max_promoted_per_file
                    and not is_generic_meta_test_file(fp_r, tmd_low)
                ):
                    working_top8.append(rcid)
                    working_set.add(rcid)
                    promoted_per_file[fp_r] += 1
                    if len(working_top8) == 8:
                        break

        if mode == "woken_w6" and not promoted_ids:
            final_top8 = clean_base_top8
        else:
            final_top8 = working_top8 if working_top8 else clean_base_top8

        cards_changed = final_top8 != clean_base_top8
        return {
            "allow_remove": False,
            "rule1_zero_review_shield": rule1_shield,
            "routed_profile": "S+ConflictE4",
            "delta_contract_block": "",
            "displayed_ids": final_top8,
            "promoted_ids": promoted_ids,
            "ondemand_attached": False,
            "gate_reason": ("ruleA_primary_card_promoted" if cards_changed else "ruleA_no_promotion_preserve_w6"),
            "menu_markdown": "",
            "menu_bytes": 0,
            "menu_ids": [],
            "all_exposed_ids": list(final_top8),
            "cards_changed": cards_changed,
            "prompt_changed": cards_changed,
        }

    # ------------------------------------------------------------------
    # Rule B (`|P0| == 0`): Preserve W6 Top-8 on woken_w6 + G1 `<= 680 B` Menu + S+ExtHost `Delta S`
    # ------------------------------------------------------------------
    working_top8 = list(clean_base_top8)
    working_set = set(working_top8)
    if mode == "locked_candidate" and (od_rq234 or any(-t >= 3 for t, _, _, _ in promo_scored)) and max_tail_promotions > 0:
        if len(working_top8) < 8:
            for pcid in promo_queue:
                fp_p = pcid.split("::", 1)[0]
                if pcid not in working_set and promoted_per_file[fp_p] < max_promoted_per_file:
                    working_top8.append(pcid)
                    working_set.add(pcid)
                    promoted_ids.append(pcid)
                    promoted_per_file[fp_p] += 1
                    if len(working_top8) == 8:
                        break
        elif len(working_top8) >= 7:
            tail_up_cnt = 0
            for pcid in promo_queue:
                if tail_up_cnt >= max_tail_promotions:
                    break
                fp_p = pcid.split("::", 1)[0]
                if pcid in working_set or promoted_per_file[fp_p] >= max_promoted_per_file:
                    continue
                rep_idx = None
                for cand_slot in (len(working_top8) - 1, len(working_top8) - 2):
                    if cand_slot < 6:
                        continue
                    cur_id = working_top8[cand_slot]
                    if cur_id in promoted_ids:
                        continue
                    r_cur = pool_rows_by_id.get(cur_id) or {}
                    p_cur = conv_profiles_by_id.get(cur_id) or {}
                    cur_is_table = (
                        float(p_cur.get("b1_multi_case_or_subtest_host") or 0.0) >= 0.9
                        or str(r_cur.get("a_case_table_owner") or "") in ("parametrize_table", "explicit_case_list")
                    )
                    if (
                        not bool(r_cur.get("ep_symbol_call"))
                        and not cur_is_table
                        and int(r_cur.get("unified_pool_rank") or 999) > 6
                    ):
                        rep_idx = cand_slot
                        break
                if rep_idx is not None:
                    working_set.discard(working_top8[rep_idx])
                    working_top8[rep_idx] = pcid
                    working_set.add(pcid)
                    promoted_ids.append(pcid)
                    promoted_per_file[fp_p] += 1
                    tail_up_cnt += 1

    final_top8 = working_top8 if working_top8 else clean_base_top8
    eff_clues = clues if clues is not None else extract_task_clues(task_markdown)
    eff_spec = spec if spec is not None else extract_base_prod_implicit_spec(task_markdown, index, clues=eff_clues)
    routed_profile = classify_routed_info_profile(
        contract_doc=contract_doc,
        clues=eff_clues,
        spec=eff_spec,
        displayed_candidate_ids=final_top8,
        index=index,
    )

    top8_files = {c.split("::", 1)[0] for c in final_top8 if "::" in c}
    is_g1_scattered = bool(len(top8_files) >= 3 and not net_new_api_veto)
    attach_empty_p0_menu = bool(
        is_g1_scattered or (mode == "locked_candidate" and od_rq234 and not net_new_api_veto)
    )

    delta_contract_block = ""
    if (not net_new_api_veto) and routed_profile == "S+ExtHost" and (is_g1_scattered or mode == "locked_candidate"):
        delta_contract_block = render_default_delta_contract_block(
            contract_doc=contract_doc,
            spec=eff_spec,
        )

    menu_md = ""
    menu_b = 0
    menu_ids: list[str] = []
    if attach_empty_p0_menu:
        foc_toks = set(extract_title_focus_tokens(task_markdown))
        for s_it in eff_clues.explicit_symbols or []:
            lf = str(s_it.get("symbol") or "").rsplit(".", 1)[-1].lower().strip("_")
            if len(lf) >= 3:
                foc_toks.add(lf)
        menu_md, menu_b, menu_ids = render_micro_sliced_ondemand_menu(
            ws=ws,
            index=index,
            representative_files=sel_rq234.representative_files,
            menu_ids_by_file=sel_rq234.menu_ids_by_file,
            menu_tags_by_id=sel_rq234.menu_tags_by_id,
            primary_top8_set=set(final_top8),
            focal_tokens=foc_toks,
            max_files=2,
            max_methods_per_file=3,
            max_micro_sliced_items=4,
            max_bytes=G1_MICRO_MENU_MAX_BYTES,
        )

    cards_changed = final_top8 != clean_base_top8
    prompt_changed = bool(cards_changed or menu_b > 0 or bool(delta_contract_block))
    all_exposed = list(dict.fromkeys([*final_top8, *menu_ids]))
    gate_rsn = (
        f"ruleB_g1_{routed_profile}"
        if is_g1_scattered
        else (rsn_rq234 if attach_empty_p0_menu else "ruleB_concentrated_preserve_w6")
    )

    return {
        "allow_remove": False,
        "rule1_zero_review_shield": False,
        "routed_profile": routed_profile,
        "delta_contract_block": delta_contract_block,
        "displayed_ids": final_top8,
        "promoted_ids": promoted_ids,
        "ondemand_attached": bool(menu_b > 0),
        "gate_reason": gate_rsn,
        "menu_markdown": menu_md,
        "menu_bytes": menu_b,
        "menu_ids": menu_ids,
        "all_exposed_ids": all_exposed,
        "cards_changed": cards_changed,
        "prompt_changed": prompt_changed,
    }


def should_wake_locked_task_add_only(
    *,
    canonical_p0: Sequence[str],
    base_top8_ids: Sequence[str],
    pool_rows_by_id: dict[str, dict[str, Any]],
    net_new_api_veto: bool,
    dynamic_hits_by_id: dict[str, DynamicCoverageHit],
    dyn_ledger: TaskDynamicTraceLedger,
    wide_empty_p0: bool = False,
) -> tuple[bool, str]:
    """Surgical Add-Only Wake Gate (`W_Add1 U W_Add2a`, hardware-locked `allow_remove = False`) for locked tasks.

    Eliminates the `exact_p0` singleton trap (`W_Add2b` dropped per Neon Round-2 audit):
    - `W_Add1`: Locked `|P0| == 0` (`0` `exact_p0` risk!) where `Top-8` is concentrated (`<= 2` files)
      OR has `>= 1` `exact_prod_binding` candidate (or `wide_empty_p0` with `max_eqrrf_channels_hit >= 3`).
    - `W_Add2a`: Locked `2 <= |P0| <= 4` where `Top-8` has `>= 1` non-`P0` candidate in a DIFFERENT module
      (`fp not in p0_files`) with `a_target_call_match == "exact_prod_binding"` (`0` Neg-40 tasks on both models!).
    """
    _ = dyn_ledger
    if net_new_api_veto:
        return False, "locked_net_new_api_veto"

    p0_set = set(canonical_p0)
    n_p0 = len(p0_set)
    top8_non_p0 = [c for c in base_top8_ids if c not in p0_set]
    if not top8_non_p0 and not dynamic_hits_by_id:
        return False, "locked_empty_candidates"

    # W-Add1: Locked Empty P0 (`|P0| == 0` -> 0% exact_p0 damage risk!)
    if n_p0 == 0:
        t8_files = {c.split("::", 1)[0] for c in top8_non_p0 if "::" in c}
        has_exact_prod = any(
            str((pool_rows_by_id.get(c) or {}).get("a_target_call_match") or "") == "exact_prod_binding"
            for c in top8_non_p0
        )
        max_ch = max(
            (int((pool_rows_by_id.get(c) or {}).get("eqrrf_channels_hit") or 0) for c in top8_non_p0),
            default=0,
        )
        if (1 <= len(t8_files) <= 2) or has_exact_prod or (wide_empty_p0 and max_ch >= 3):
            return True, "W_Add1_locked_empty_p0_grounded"
        return False, "locked_empty_p0_ungrounded"

    # W-Add2a: Locked 2 <= |P0| <= 4 with cross-module `exact_prod_binding` partner
    p0_files = {c.split("::", 1)[0] for c in p0_set if "::" in c}
    if 2 <= n_p0 <= 4:
        for cid in top8_non_p0:
            fp_c = cid.split("::", 1)[0]
            if fp_c not in p0_files:
                r_c = pool_rows_by_id.get(cid) or {}
                if str(r_c.get("a_target_call_match") or "") == "exact_prod_binding":
                    return True, "W_Add2_cross_file_exact_prod_partner"

    return False, "keep_locked"


# ============================================================================
# 3. `S+Repo+CS` (`W6_8_S_E4_ND`) Evidence & Prompt Builder + Public Features
# ============================================================================


def render_w6_s_repo_cs_prompt_with_menu(
    *,
    ws: Path,
    index: Any,
    model: str,
    tid: str,
    base_sha: str,
    dataset: str,
    task_md: str,
    canonical_p0: list[str],
    displayed_ids: list[str],
    allow_remove: bool,
    menu_markdown: str,
    default_delta_contract_block: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """Render a full `S+Repo+CS` (`W6_8_S_E4_ND`) Stage-2 prompt with promoted Primary Cards & optional AST Micro-Menu."""
    menu_add_str = f"\n\n{menu_markdown}" if menu_markdown else ""
    menu_add_b = len(menu_add_str.encode("utf-8"))
    inner_cap = DEFAULT_TOTAL_MAX_BYTES - menu_add_b
    if inner_cap < 4800:
        raise RuntimeError(f"Insufficient inner evidence cap {inner_cap} on ({model}, {tid})")

    base_bundle = extract_task_evidence(
        task_id=tid,
        task_markdown=task_md,
        index=index,
        canonical_p0=canonical_p0,
    )
    ext_bundle = ensure_bundle_covers_candidates(
        bundle=base_bundle,
        task_markdown=task_md,
        index=index,
        candidate_ids=displayed_ids,
        canonical_p0=canonical_p0,
    )
    sf_rows, sf_refs = extract_task_structural_facts(
        workspace_dir=ws,
        model_profile=model,
        task_id=tid,
        base_sha=base_sha,
        candidate_test_ids=displayed_ids,
    )
    sf_by_id = {str(r["test_id"]): r for r in sf_rows}
    refs_by_id = {str(r["ref_id"]): r for r in sf_refs}

    lpair_base = render_location_pair(
        index=index,
        bundle=ext_bundle,
        canonical_p0=canonical_p0,
        max_groups=max(8, len(displayed_ids), 1),
        max_bytes=inner_cap,
        ordered_candidate_ids=displayed_ids,
        include_prep_fixture_scope=False,
    )
    lpair_e4 = render_location_pair(
        index=index,
        bundle=ext_bundle,
        canonical_p0=canonical_p0,
        max_groups=max(8, len(displayed_ids), 1),
        max_bytes=inner_cap,
        ordered_candidate_ids=displayed_ids,
        include_prep_fixture_scope=True,
    )
    eff_disp = list(lpair_base.displayed_candidate_ids)
    cmp_b = build_task_candidate_comparisons(
        model=model,
        task_id=tid,
        base_sha=base_sha,
        displayed_candidate_ids=eff_disp,
        facts_by_test_id=sf_by_id,
        fact_refs_by_id=refs_by_id,
    )
    heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)

    base_s_cap = min(DEFAULT_BASE_S_MAX_BYTES, inner_cap - 1100)
    cmp_s = {**cmp_b, "ranker": "W6_S", "k": 8, "max_bytes": inner_cap, "locations_sha256": lpair_base.locations_sha256}
    heur_s = {**heur_b, "ranker": "W6_S", "k": 8, "max_bytes": inner_cap, "locations_sha256": lpair_base.locations_sha256}
    five_base = render_five_arm_evidence_blocks(
        model=model,
        task_id=tid,
        ranker="W6_S",
        k=8,
        locations=list(lpair_base.locations),
        base_relations=list(lpair_base.relations),
        comparison_bundle=cmp_s,
        heuristics_bundle=heur_s,
        fact_refs_by_id=refs_by_id,
        total_max_bytes=inner_cap,
        base_s_max_bytes=base_s_cap,
        max_questions=DEFAULT_MAX_QUESTIONS,
    )

    base_s_packed: list[dict[str, Any]] = []
    if five_base.arm_texts.get("S"):
        s_json_str = five_base.arm_texts["S"].split("```json\n", 1)[1].split("\n```", 1)[0]
        base_s_packed = list(json.loads(s_json_str).get("relations") or [])
    only_05 = [r for r in lpair_e4.relations if r.get("category") == "05_PREP_FIXTURE_SCOPE"]
    nd_rels = [*base_s_packed, *only_05]

    cmp_nd = {**cmp_b, "ranker": "W6_S_E4_ND", "k": 8, "max_bytes": inner_cap, "locations_sha256": lpair_e4.locations_sha256}
    heur_nd = {**heur_b, "ranker": "W6_S_E4_ND", "k": 8, "max_bytes": inner_cap, "locations_sha256": lpair_e4.locations_sha256}
    base_repo_cnt = len(five_base.rendered_repo_facts)
    base_cs_cnt = len(five_base.rendered_cs_questions)
    slack = max(0, inner_cap - five_base.arm_bytes["S+Repo+CS"])
    eff_base_s = min(inner_cap, base_s_cap + slack) if only_05 else base_s_cap

    while True:
        five_nd = render_five_arm_evidence_blocks(
            model=model,
            task_id=tid,
            ranker="W6_S_E4_ND",
            k=8,
            locations=list(lpair_e4.locations),
            base_relations=nd_rels,
            comparison_bundle=cmp_nd,
            heuristics_bundle=heur_nd,
            fact_refs_by_id=refs_by_id,
            total_max_bytes=inner_cap,
            base_s_max_bytes=eff_base_s,
            max_questions=DEFAULT_MAX_QUESTIONS,
        )
        if (
            not five_nd.audit_errors
            and len(five_nd.rendered_repo_facts) >= base_repo_cnt
            and len(five_nd.rendered_cs_questions) >= base_cs_cnt
        ):
            break
        if eff_base_s <= base_s_cap:
            break
        eff_base_s = max(base_s_cap, eff_base_s - 64)

    routed_arm = "S+Repo+CS"
    inner_ev = five_nd.arm_texts[routed_arm]
    full_ev = f"{inner_ev}{menu_add_str}" if menu_markdown else inner_ev
    full_ev_b = len(full_ev.encode("utf-8"))
    if full_ev_b > DEFAULT_TOTAL_MAX_BYTES:
        raise RuntimeError(f"T9d overflow on ({model}, {tid}): {full_ev_b} > {DEFAULT_TOTAL_MAX_BYTES}")

    sec_offs = dict((five_nd.section_offsets or {}).get(routed_arm) or {})
    has_e4 = "05_PREP_FIXTURE_SCOPE" in inner_ev
    ptxt, poff = render_v52_selective_prompt_with_offsets(
        routed_evidence_arm=routed_arm,
        task_markdown=task_md,
        canonical_p0=canonical_p0,
        evidence_block=full_ev,
        section_offsets=sec_offs,
        include_prep_fixture_scope_hint=has_e4,
        allow_remove=allow_remove,
        default_delta_contract_block=default_delta_contract_block,
    )
    for bad_tok in FORBIDDEN_ORACLE_SUBSTRINGS:
        if bad_tok.lower() in ptxt.lower():
            raise RuntimeError(f"Forbidden oracle substring {bad_tok!r} in prompt for {tid}")

    p0_sha = hashlib.sha256(
        json.dumps(canonical_p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    tmd_file = ws.parent / "experiment-inputs/task.md"
    tmd_sha = sha256_file(tmd_file) if tmd_file.is_file() else hashlib.sha256(task_md.encode("utf-8")).hexdigest()
    item = {
        "task_id": tid,
        "dataset": dataset,
        "model_profile": model,
        "stage1_task_dir": str(ws.parent),
        "base_sha": base_sha,
        "tree_sha256": index.tree_sha256,
        "task_md_sha256": tmd_sha,
        "canonical_p0": canonical_p0,
        "p0_sha256": p0_sha,
        "allow_remove": allow_remove,
        "enable_extension_host_allowance": True,
        "routed_evidence_arm": routed_arm,
        "displayed_candidate_ids": eff_disp,
        "locations_sha256": five_nd.locations_sha256,
        "rendered_repo_facts": list(five_nd.rendered_repo_facts),
        "rendered_cs_questions": list(five_nd.rendered_cs_questions),
        "prompt_sha256_by_arm": {V52_SINGLE_ARM: poff["full_prompt_sha256"]},
        "prompt_bytes_by_arm": {V52_SINGLE_ARM: int(poff["total_bytes"])},
        "prompt_offsets_by_arm": {V52_SINGLE_ARM: poff},
    }
    return ptxt.encode("utf-8"), {
        "item": item,
        "ev_bytes_len": full_ev_b,
    }


def splice_menu_onto_existing_w6_prompt(
    *,
    orig_item: dict[str, Any],
    orig_pb: bytes,
    allow_remove: bool,
    menu_markdown: str,
    task_markdown: str = "",
    canonical_p0: list[str] | None = None,
    default_delta_contract_block: str = "",
) -> tuple[bytes, dict[str, Any]]:
    """Splice `menu_markdown` + optional `Delta S` / fixed empty-`P0` Rule 5 onto an unchanged-Top-8 `W6_8_S_E4_ND` prompt (`<= 8,192 B` `T9d`)."""
    orig_off = dict((orig_item.get("prompt_offsets_by_arm") or {})[V52_SINGLE_ARM])
    p_end = int(orig_off["prefix_end_byte"])
    e_end = int(orig_off["evidence_end_byte"])
    orig_ev_b = orig_pb[p_end + 1 : e_end]

    if not menu_markdown and not default_delta_contract_block:
        new_it = {
            **json.loads(json.dumps(orig_item)),
            "allow_remove": allow_remove,
            "enable_extension_host_allowance": True,
        }
        return orig_pb, {"item": new_it, "ev_bytes_len": len(orig_ev_b)}

    if task_markdown:
        has_e4 = b"05_PREP_FIXTURE_SCOPE" in orig_ev_b
        pref_txt, suff_txt = _v52_prompt_prefix_and_suffix(
            task_markdown=task_markdown,
            canonical_p0=list(canonical_p0 if canonical_p0 is not None else (orig_item.get("canonical_p0") or [])),
            include_prep_fixture_scope_hint=has_e4,
            allow_remove=allow_remove,
            default_delta_contract_block=default_delta_contract_block,
        )
        prefix_b = pref_txt.encode("utf-8")
        suffix_b = suff_txt.encode("utf-8")
    else:
        prefix_b = orig_pb[:p_end]
        suffix_b = orig_pb[e_end:]

    delta_p = len(prefix_b) - p_end
    menu_add_b = ("\n\n" + menu_markdown).encode("utf-8") if menu_markdown else b""

    js, je = int(orig_off["base_json_span"][0]), int(orig_off["base_json_span"][1])
    rel_js = js - (p_end + 1)
    rel_je = je - (p_end + 1)
    ev_b = orig_ev_b
    delta_j = 0

    if menu_add_b and len(ev_b) + len(menu_add_b) > DEFAULT_TOTAL_MAX_BYTES:
        s_obj = json.loads(ev_b[rel_js:rel_je].decode("utf-8"))
        rels = list(s_obj.get("relations") or [])
        new_json_b = ev_b[rel_js:rel_je]
        while rels and (len(ev_b) - (rel_je - rel_js) + len(new_json_b) + len(menu_add_b)) > DEFAULT_TOTAL_MAX_BYTES:
            rels.pop()
            s_obj["relations"] = rels
            new_json_b = json.dumps(s_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        delta_j = len(new_json_b) - (rel_je - rel_js)
        ev_b = ev_b[:rel_js] + new_json_b + ev_b[rel_je:]

    new_ev_b = ev_b + menu_add_b
    if len(new_ev_b) > DEFAULT_TOTAL_MAX_BYTES:
        raise RuntimeError(f"Spliced T9d overflow on {orig_item['task_id']}: {len(new_ev_b)} > {DEFAULT_TOTAL_MAX_BYTES}")

    new_p_end = len(prefix_b)
    new_pb = prefix_b + b"\n" + new_ev_b + suffix_b
    new_sha = hashlib.sha256(new_pb).hexdigest()
    new_e_end = new_p_end + 1 + len(new_ev_b)

    def _shift_sp(sp: Any) -> list[int] | None:
        return [int(sp[0]) + delta_p + delta_j, int(sp[1]) + delta_p + delta_j] if sp else None

    new_off = {
        **orig_off,
        "prefix_end_byte": new_p_end,
        "evidence_start_byte": new_p_end,
        "evidence_end_byte": new_e_end,
        "base_json_span": [js + delta_p, je + delta_p + delta_j],
        "repo_facts_span": _shift_sp(orig_off.get("repo_facts_span")),
        "cs_questions_span": _shift_sp(orig_off.get("cs_questions_span")),
        "suffix_start_byte": new_e_end,
        "total_bytes": len(new_pb),
        "full_prompt_sha256": new_sha,
    }
    new_item = {
        **json.loads(json.dumps(orig_item)),
        "allow_remove": allow_remove,
        "enable_extension_host_allowance": True,
        "prompt_sha256_by_arm": {V52_SINGLE_ARM: new_sha},
        "prompt_bytes_by_arm": {V52_SINGLE_ARM: len(new_pb)},
        "prompt_offsets_by_arm": {V52_SINGLE_ARM: new_off},
    }
    return new_pb, {"item": new_item, "ev_bytes_len": len(new_ev_b)}


def build_rich_t12cv3_feature_rows(
    *,
    tid: str,
    model: str,
    index: Any,
    task_md: str,
    canonical_p0: list[str],
    all_exposed_ids: list[str],
    base_rows_by_id: dict[str, dict[str, Any]],
    cochange: PreTaskCoChangeLedger,
    indirect_hits: dict[str, IndirectCallHit],
    dyn_hits: dict[str, DynamicCoverageHit],
    dyn_ledger: TaskDynamicTraceLedger,
    focal_prod_defs: set[str],
    net_new_api_veto: bool,
) -> list[dict[str, Any]]:
    """Populate `ac_*` and `rq4_*` public structural flags for `T12c-v3` post-verification."""
    base_bundle = extract_task_evidence(
        task_id=tid,
        task_markdown=task_md,
        index=index,
        canonical_p0=canonical_p0,
        max_deep_candidates=16,
    )
    ext_b = ensure_bundle_covers_candidates(
        bundle=base_bundle,
        task_markdown=task_md,
        index=index,
        candidate_ids=all_exposed_ids,
        canonical_p0=canonical_p0,
    )
    extra_f, _ = extract_d_layer_structural_features(
        index=index,
        bundle=ext_b,
        task_markdown=task_md,
        canonical_p0=canonical_p0,
        model_profile=model,
    )
    f_by_cid = {str(fr["test_id"]): dict(fr) for fr in extra_f}
    for cid_k, row_k in base_rows_by_id.items():
        f_by_cid.setdefault(cid_k, {}).update(row_k)

    p0_set_local = set(canonical_p0)
    exposed_set = set(all_exposed_ids)
    task_has_raw_focal = bool(
        dyn_ledger.collection_status == "ok"
        and focal_prod_defs
        and any(pf in dyn_ledger.production_to_tests for pf in focal_prod_defs)
    )

    out_rows: list[dict[str, Any]] = []
    for cid_r in sorted(set(f_by_cid.keys()) | exposed_set):
        if cid_r not in index.tests_by_id:
            continue
        fp_r = cid_r.split("::", 1)[0]
        lf_r = cid_r.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
        ind_obj = indirect_hits.get(cid_r)
        dh_obj = dyn_hits.get(cid_r)
        is_comp = dyn_ledger.test_status_by_id.get(cid_r) == "complete"
        exec_pfs = set((dyn_ledger.test_to_production_depths.get(cid_r) or {}).keys()) if is_comp else set()
        exec_any_focal = True
        if is_comp and task_has_raw_focal:
            exec_any_focal = bool(exec_pfs & focal_prod_defs)

        is_spec_rq4 = bool(
            (not net_new_api_veto)
            and dh_obj is not None
            and (
                (dh_obj.bridge_channel == "D1_target_exec" and dh_obj.covering_test_count <= 10 and dh_obj.min_call_depth <= 2 and dh_obj.dynamic_score >= 10.5)
                or (dh_obj.bridge_channel == "D2_p0_shared_exec" and dh_obj.covering_test_count <= 6 and dh_obj.min_call_depth <= 2 and dh_obj.dynamic_score >= 8.8)
            )
        )
        row_out: dict[str, Any] = {
            **(f_by_cid.get(cid_r) or {}),
            "test_id": cid_r,
            "task_id": tid,
            "model_profile": model,
            "tree_sha256": index.tree_sha256,
            "ac_menu_displayed": (cid_r in exposed_set),
            "ac_indirect_hit": bool((not net_new_api_veto) and ind_obj is not None and float(ind_obj.indirect_score) >= 4.0),
            "ac_h0_method_cochange": bool(
                (not net_new_api_veto) and int(cochange.method_cochange_counts.get(f"{fp_r}::{lf_r}", 0)) >= 1
            ),
            "rq4_dynamic_target_hit": is_spec_rq4,
            "rq4_complete_traced": is_comp,
            "rq4_task_has_d1_hits": task_has_raw_focal,
            "rq4_executed_any_focal_prod": exec_any_focal,
        }
        out_rows.append(row_out)
    return out_rows


# ============================================================================
# 4. Parallel Task Worker for `Train-197` (Waves 0, 1, 2) & `Dev-63` (Wave 3)
# ============================================================================


def _load_task_dynamic_ledger_and_focal_defs(
    *,
    trace_cache_path: Path,
    base_sha: str,
    index: Any,
    spec: Any,
    clues: Any,
) -> tuple[TaskDynamicTraceLedger, set[str]]:
    if trace_cache_path.is_file():
        raw_tc = read_json(trace_cache_path)
        if raw_tc.get("bundle_manifest_path"):
            dyn_ledger = load_sealed_trace_bundle_ledger(
                bundle_manifest_path=Path(str(raw_tc["bundle_manifest_path"])),
                base_sha=base_sha,
                index=index,
            )
        else:
            dyn_ledger = TaskDynamicTraceLedger.from_dict(raw_tc)
    else:
        dyn_ledger = make_unavailable_dynamic_ledger(base_sha, "missing_cache")

    focal_defs: set[str] = set()
    for d in getattr(spec, "grounded_prod_defs", None) or []:
        did = str(d.get("def_id") or d.get("id") or "") if isinstance(d, dict) else str(d)
        if "::" in did:
            focal_defs.add(did)
    grounded_pfs = {
        str(f).strip("/")
        for f in (getattr(spec, "grounded_prod_files", None) or [])[:6]
        if str(f).strip("/")
    }
    sym_leaves = {
        str(s.get("symbol") or "").rsplit(".", 1)[-1].lower().strip("_")
        for s in (getattr(clues, "explicit_symbols", None) or [])
        if len(str(s.get("symbol") or "").rsplit(".", 1)[-1].strip("_")) >= 3
    }
    if dyn_ledger.collection_status == "ok":
        for pf_id in dyn_ledger.production_to_tests:
            if "::" not in pf_id:
                continue
            pf_f, pf_q = pf_id.split("::", 1)
            lf = pf_q.rsplit(".", 1)[-1].lower().strip("_")
            if pf_f in grounded_pfs or (lf and lf in sym_leaves):
                focal_defs.add(pf_id)
    return dyn_ledger, focal_defs


def _v56_prepare_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    (
        tid,
        cmeta,
        per_model_cfg,
        trace_cache_path_str,
        git_cache_dir_str,
        src_cache_dir_str,
        wide_empty_p0,
    ) = args_tuple

    tdir = Path(cmeta["stage1_task_dir"])
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    base_sha = str(cmeta["base_sha"])
    dataset = str(cmeta["dataset"])
    idx = build_or_load_source_index(ws, cache_dir=Path(src_cache_dir_str), use_disk_cache=True)

    contract_fp = CACHED_CONTRACTS_DIR / f"{tid}.json"
    contract_doc: dict[str, Any] | None = None
    if contract_fp.is_file():
        try:
            contract_doc = read_json(contract_fp)
        except Exception:
            contract_doc = None

    raw_clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=raw_clues)
    conv_ctx = extract_task_convention_context(task_md, idx, clues=raw_clues, spec=spec)
    indirect_hits, _ = discover_indirect_call_candidates(
        idx, task_md, clues=raw_clues, spec=spec, max_hops=4, max_candidates=45
    )

    grounded_pf = set(spec.grounded_prod_files[:6]) | {
        str(p.get("path")).strip("/")
        for p in raw_clues.explicit_paths
        if p.get("path") and "test" not in str(p.get("path")).lower()
    }
    test_file_sizes = dict(Counter(t_id.split("::", 1)[0] for t_id in idx.tests_by_id))
    repo_slug = str(cmeta["repo"]).replace("/", "__")
    git_dir = Path(git_cache_dir_str) / f"{repo_slug}.git"
    cochange = extract_pre_task_cochange_signals(
        git_dir=git_dir if git_dir.is_dir() else None,
        base_sha=base_sha,
        grounded_prod_files=sorted(grounded_pf),
        test_file_method_counts=test_file_sizes,
    )
    if cochange.git_available and not cochange.temporal_ancestry_verified:
        raise RuntimeError(f"Temporal ancestry verification failed on {tid}")

    dyn_ledger, focal_defs = _load_task_dynamic_ledger_and_focal_defs(
        trace_cache_path=Path(trace_cache_path_str),
        base_sha=base_sha,
        index=idx,
        spec=spec,
        clues=raw_clues,
    )

    merged_pool: dict[str, dict[str, Any]] = {}
    for m in MODELS:
        for cid, row in (((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}).items():
            rk = int(row.get("unified_pool_rank", 999))
            if cid not in merged_pool or rk < int(merged_pool[cid].get("unified_pool_rank", 999)):
                merged_pool[cid] = row
    agnostic_top15 = set(
        select_pre_task_target_test_files_for_tracing(
            index=idx,
            task_markdown=task_md,
            pool_rows_by_id=merged_pool,
            cochange_file_scores=cochange.file_cochange_scores,
            indirect_hits_by_id=indirect_hits,
            seed_test_ids=(),
            max_files=15,
        )
    )

    dyn_hits_by_m: dict[str, dict[str, DynamicCoverageHit]] = {}
    cand_union: set[str] = set(indirect_hits.keys())
    for m, mcfg in per_model_cfg.items():
        p0_m = list(mcfg["canonical_p0"])
        allowed_files = (
            None
            if dyn_ledger.source_kind == "sealed_full_bundle"
            else (agnostic_top15 | {s.split("::", 1)[0] for s in p0_m if "::" in s})
        )
        dh_m, _ = discover_dynamic_coverage_candidates(
            index=idx,
            task_markdown=task_md,
            ledger=dyn_ledger,
            canonical_p0=p0_m,
            allowed_test_files=allowed_files,
            clues=raw_clues,
            spec=spec,
        )
        dyn_hits_by_m[m] = dh_m
        cand_union.update(dh_m.keys())
        rows_m = ((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}
        cand_union.update(
            c for c, _ in sorted(rows_m.items(), key=lambda kv: int(kv[1].get("unified_pool_rank", 999)))[:40]
        )
        cand_union.update(mcfg["base_top8_ids"])

    top_h0_files = set(sorted(cochange.file_cochange_scores, key=lambda k: -cochange.file_cochange_scores[k])[:6])
    if top_h0_files or cochange.method_cochange_counts:
        m_co_keys = set(cochange.method_cochange_counts.keys())
        for cid in idx.tests_by_id:
            fp_c = cid.split("::", 1)[0]
            if fp_c in top_h0_files and test_file_sizes.get(fp_c, 999) <= 35:
                cand_union.add(cid)
            elif m_co_keys:
                lf_c = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
                if f"{fp_c}::{lf_c}" in m_co_keys and test_file_sizes.get(fp_c, 999) < 45:
                    cand_union.add(cid)

    prof_map: dict[str, dict[str, float]] = {}
    for cid in cand_union:
        if cid in idx.tests_by_id:
            p = score_candidate_convention_profile(cid, idx, conv_ctx)
            prof_map[cid] = {**p.axis_a, **p.axis_b}

    out_by_m: dict[str, dict[str, Any]] = {}
    for m, mcfg in per_model_cfg.items():
        p0_m = list(mcfg["canonical_p0"])
        base_top8 = list(mcfg["base_top8_ids"])
        rows_m = dict((((cmeta["models"].get(m) or {}).get("rows_by_id")) or {}))
        dh_m = dyn_hits_by_m[m]
        mode = str(mcfg["mode"])  # "woken_w6" | "locked_candidate"

        if mode == "locked_candidate":
            should_w, wake_rsn = should_wake_locked_task_add_only(
                canonical_p0=p0_m,
                base_top8_ids=base_top8,
                pool_rows_by_id=rows_m,
                net_new_api_veto=bool(spec.net_new_api_veto),
                dynamic_hits_by_id=dh_m,
                dyn_ledger=dyn_ledger,
                wide_empty_p0=bool(wide_empty_p0),
            )
            if not should_w:
                out_by_m[m] = {"active": False, "wake_reason": wake_rsn}
                continue

            sel_info = select_promoted_primary_cards_and_menu(
                ws=ws,
                index=idx,
                task_markdown=task_md,
                canonical_p0=p0_m,
                base_top8_ids=base_top8,
                pool_rows_by_id=rows_m,
                cochange_ledger=cochange,
                indirect_hits_by_id=indirect_hits,
                dynamic_hits_by_id=dh_m,
                conv_profiles_by_id=prof_map,
                net_new_api_veto=bool(spec.net_new_api_veto),
                has_inlined_issue=bool(spec.has_inlined_issue),
                force_allow_remove_false=True,
                max_tail_promotions=2,
                mode="locked_candidate",
                contract_doc=contract_doc,
                clues=raw_clues,
                spec=spec,
            )
            pb, r_meta = render_w6_s_repo_cs_prompt_with_menu(
                ws=ws,
                index=idx,
                model=m,
                tid=tid,
                base_sha=base_sha,
                dataset=dataset,
                task_md=task_md,
                canonical_p0=p0_m,
                displayed_ids=sel_info["displayed_ids"],
                allow_remove=False,
                menu_markdown=sel_info["menu_markdown"],
                default_delta_contract_block=sel_info["delta_contract_block"],
            )
            f_rows = build_rich_t12cv3_feature_rows(
                tid=tid,
                model=m,
                index=idx,
                task_md=task_md,
                canonical_p0=p0_m,
                all_exposed_ids=sel_info["all_exposed_ids"],
                base_rows_by_id=rows_m,
                cochange=cochange,
                indirect_hits=indirect_hits,
                dyn_hits=dh_m,
                dyn_ledger=dyn_ledger,
                focal_prod_defs=focal_defs,
                net_new_api_veto=bool(spec.net_new_api_veto),
            )
            out_by_m[m] = {
                "active": True,
                "needs_live_run": True,
                "wake_reason": wake_rsn,
                "gate_reason": sel_info["gate_reason"],
                "promoted_ids": sel_info["promoted_ids"],
                "menu_bytes": sel_info["menu_bytes"],
                "ev_bytes_len": r_meta["ev_bytes_len"],
                "item": r_meta["item"],
                "prompt_bytes": pb,
                "extra_feat_rows": f_rows,
            }
            continue

        # mode == "woken_w6": already-woken W6_8_S_E4_ND task
        orig_it = dict(mcfg["orig_w6_item"])
        orig_pb = Path(str(mcfg["orig_w6_prompt_path"])).read_bytes()
        orig_arm = str(orig_it.get("routed_evidence_arm") or "")
        sel_info = select_promoted_primary_cards_and_menu(
            ws=ws,
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_m,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=indirect_hits,
            dynamic_hits_by_id=dh_m,
            conv_profiles_by_id=prof_map,
            net_new_api_veto=bool(spec.net_new_api_veto),
            has_inlined_issue=bool(spec.has_inlined_issue),
            force_allow_remove_false=False,
            max_tail_promotions=2,
            mode="woken_w6",
            orig_w6_arm=orig_arm,
            contract_doc=contract_doc,
            clues=raw_clues,
            spec=spec,
        )

        upgrade_bare_s_on_g1 = bool(
            len(p0_m) == 0
            and orig_arm == "S"
            and (sel_info["menu_bytes"] > 0 or sel_info["delta_contract_block"])
        )

        if sel_info["cards_changed"] or upgrade_bare_s_on_g1:
            pb, r_meta = render_w6_s_repo_cs_prompt_with_menu(
                ws=ws,
                index=idx,
                model=m,
                tid=tid,
                base_sha=base_sha,
                dataset=dataset,
                task_md=task_md,
                canonical_p0=p0_m,
                displayed_ids=sel_info["displayed_ids"],
                allow_remove=sel_info["allow_remove"],
                menu_markdown=sel_info["menu_markdown"],
                default_delta_contract_block=sel_info["delta_contract_block"],
            )
            needs_run = True
        elif sel_info["menu_bytes"] > 0 or sel_info["delta_contract_block"]:
            pb, r_meta = splice_menu_onto_existing_w6_prompt(
                orig_item=orig_it,
                orig_pb=orig_pb,
                allow_remove=sel_info["allow_remove"],
                menu_markdown=sel_info["menu_markdown"],
                task_markdown=task_md,
                canonical_p0=p0_m,
                default_delta_contract_block=sel_info["delta_contract_block"],
            )
            needs_run = True
        else:
            pb, r_meta = splice_menu_onto_existing_w6_prompt(
                orig_item=orig_it,
                orig_pb=orig_pb,
                allow_remove=sel_info["allow_remove"],
                menu_markdown="",
            )
            needs_run = False

        f_rows = build_rich_t12cv3_feature_rows(
            tid=tid,
            model=m,
            index=idx,
            task_md=task_md,
            canonical_p0=p0_m,
            all_exposed_ids=sel_info["all_exposed_ids"],
            base_rows_by_id=rows_m,
            cochange=cochange,
            indirect_hits=indirect_hits,
            dyn_hits=dh_m,
            dyn_ledger=dyn_ledger,
            focal_prod_defs=focal_defs,
            net_new_api_veto=bool(spec.net_new_api_veto),
        )
        out_by_m[m] = {
            "active": True,
            "needs_live_run": needs_run,
            "wake_reason": "OptionA_woken",
            "gate_reason": sel_info["gate_reason"],
            "promoted_ids": sel_info["promoted_ids"],
            "cards_changed": sel_info["cards_changed"],
            "menu_bytes": sel_info["menu_bytes"],
            "ev_bytes_len": r_meta["ev_bytes_len"],
            "item": r_meta["item"],
            "prompt_bytes": pb,
            "extra_feat_rows": f_rows,
        }

    return {"task_id": tid, "models": out_by_m}


# ============================================================================
# 5. Material Writer & Preflight Helper (Shared Across Wave 1, Wave 2, Wave 3)
# ============================================================================


def _load_reusable_runs_by_prompt_sha(
    *,
    output_root: Path,
    allow_dev_oos: bool,
) -> dict[tuple[str, str, str], dict[str, Any]]:
    """Index already-completed non-failed runs by `(model, task_id, prompt_sha256)` for zero-cost exact SHA reuse."""
    reusable: dict[tuple[str, str, str], dict[str, Any]] = {}
    sources: list[tuple[str, Path, list[Path]]] = []
    if allow_dev_oos:
        for m in MODELS:
            sources.append(
                (
                    m,
                    DEFAULT_DEV63_OOS_ROOT / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json",
                    [
                        DEFAULT_DEV63_OOS_ROOT / f"runs/W6_8_S/{m}/v52-runs.jsonl",
                        DEFAULT_DEV63_OOS_ROOT / f"runs-delta/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
                        DEFAULT_DEV63_OOS_ROOT / f"runs/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
                    ],
                )
            )
    else:
        for m in MODELS:
            sources.append(
                (
                    m,
                    DEFAULT_W6_PURE_STATIC_ROOT / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json",
                    [
                        DEFAULT_W6_PURE_STATIC_ROOT / f"runs/W6_8_S/{m}/v52-runs.jsonl",
                        DEFAULT_W6_PURE_STATIC_ROOT / f"runs-delta/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
                    ],
                )
            )
            for prev_w in ("wave1_train197_woken", "wave1_5_v561_woken"):
                w_plan = output_root / f"{prev_w}/materials/{m}/v52-plan.json"
                w_rpaths = [
                    output_root / f"{prev_w}/runs-reused/{m}/v52-runs.jsonl",
                    output_root / f"{prev_w}/runs-delta/{m}/v52-runs.jsonl",
                ]
                if w_plan.is_file() and any(rp.is_file() for rp in w_rpaths):
                    sources.append((m, w_plan, [rp for rp in w_rpaths if rp.is_file()]))

    for mp, plan_p, run_paths in sources:
        if not plan_p.is_file():
            continue
        pdoc = read_json(plan_p)
        sha_by_tk: dict[str, str] = {}
        for it in pdoc.get("items") or []:
            tk = str(it.get("task_id") or "")
            psha = str((it.get("prompt_sha256_by_arm") or {}).get(V52_SINGLE_ARM) or "")
            if tk and psha:
                sha_by_tk[tk] = psha
        for rp in run_paths:
            if not rp.is_file():
                continue
            for ln in rp.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                o = json.loads(ln)
                tk = str(o.get("task_id") or "")
                arm_r = (o.get("arms") or {}).get(V52_SINGLE_ARM) or {}
                if arm_r.get("failure_reason"):
                    continue
                psha = str(arm_r.get("prompt_sha256") or sha_by_tk.get(tk) or "")
                if tk and psha:
                    reusable[(mp, tk, psha)] = o
    return reusable


def _write_wave_materials_and_preflight(
    *,
    wave_dir: Path,
    wave_tag: str,
    worker_res: dict[str, dict[str, dict[str, Any]]],
    base_public_features_jsonl: Path,
    allow_dev_oos: bool,
    reusable_runs_by_sha: dict[tuple[str, str, str], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    shared_dir = wave_dir / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)

    active_mt = {
        (m, tid)
        for tid, mm in worker_res.items()
        for m, info in mm.items()
        if info.get("active")
    }
    merged_feats: dict[tuple[str, str, str], dict[str, Any]] = {}
    if base_public_features_jsonl.is_file():
        with base_public_features_jsonl.open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    mp = str(o.get("model_profile") or "")
                    tk = str(o.get("task_id") or "")
                    if (mp, tk) in active_mt:
                        o["base_p0_ep_symbol_call"] = bool(o.get("ep_symbol_call"))
                        merged_feats[(mp, tk, str(o["test_id"]))] = o

    for tid, mm in worker_res.items():
        for m, info in mm.items():
            if not info.get("active"):
                continue
            for er in info.get("extra_feat_rows") or []:
                k3 = (m, tid, str(er["test_id"]))
                merged_feats[k3] = {**(merged_feats.get(k3) or {}), **er}

    out_feats_p = shared_dir / f"{wave_tag}-public-features.jsonl"
    with out_feats_p.open("w", encoding="utf-8") as fh:
        for k3 in sorted(merged_feats.keys()):
            fh.write(json.dumps(merged_feats[k3], ensure_ascii=False) + "\n")

    arms_p = shared_dir / "arms-text.jsonl"
    t9d_p = shared_dir / "t9d-delivery-audit.json"
    ev_lens: list[int] = []
    failed_t9d = 0
    with arms_p.open("w", encoding="utf-8") as fa:
        for tid in sorted(worker_res.keys()):
            for m in sorted(worker_res[tid].keys()):
                info = worker_res[tid][m]
                if not info.get("active"):
                    continue
                eb = int(info["ev_bytes_len"])
                ev_lens.append(eb)
                if eb > DEFAULT_TOTAL_MAX_BYTES:
                    failed_t9d += 1
                it_m = info["item"]
                off_m = it_m["prompt_offsets_by_arm"][V52_SINGLE_ARM]
                pb_m: bytes = info["prompt_bytes"]
                ev_txt = pb_m[int(off_m["prefix_end_byte"]) + 1 : int(off_m["evidence_end_byte"])].decode("utf-8")
                fa.write(
                    json.dumps(
                        {
                            "model": m,
                            "task_id": tid,
                            "ranker": f"v56_{wave_tag}",
                            "k": 8,
                            "arm_texts": {it_m["routed_evidence_arm"]: ev_txt},
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )

    arms_sha = sha256_file(arms_p)
    t9d_doc = {
        "schema": f"v56-{wave_tag}-t9d-audit-v1",
        "created_at": now_utc(),
        "passed": failed_t9d == 0,
        "failed_configs": failed_t9d,
        "audited_configs": len(ev_lens),
        "max_evidence_bytes": max(ev_lens, default=0),
        "mean_evidence_bytes": round(sum(ev_lens) / max(1, len(ev_lens)), 1),
        "byte_ceiling": DEFAULT_TOTAL_MAX_BYTES,
        "arms_text_sha256": arms_sha,
    }
    write_json(t9d_p, t9d_doc)
    if failed_t9d != 0:
        raise RuntimeError(f"{wave_tag} T9d audit failed: {failed_t9d} configs > {DEFAULT_TOTAL_MAX_BYTES} B")
    t9d_sha = sha256_file(t9d_p)

    # Borrow standard plan header fields from W6_8_S_E4_ND plan
    ref_root = DEFAULT_DEV63_OOS_ROOT if allow_dev_oos else DEFAULT_W6_PURE_STATIC_ROOT
    summary_by_m: dict[str, Any] = {}

    for m in MODELS:
        ref_plan = read_json(ref_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")
        m_dir = wave_dir / "materials" / m
        m_dir.mkdir(parents=True, exist_ok=True)
        items_m: list[dict[str, Any]] = []
        all_ids: list[str] = []
        delta_ids: list[str] = []
        reused_sha_records: list[dict[str, Any]] = []
        wake_counts: Counter[str] = Counter()
        gate_counts: Counter[str] = Counter()
        promoted_tasks: list[str] = []
        hash_rows: list[dict[str, Any]] = []
        sha_map = reusable_runs_by_sha or {}

        for tid in sorted(worker_res.keys()):
            info = worker_res[tid].get(m) or {}
            if not info.get("active"):
                continue
            all_ids.append(tid)
            wake_counts[str(info["wake_reason"])] += 1
            gate_counts[str(info["gate_reason"])] += 1
            if info.get("promoted_ids"):
                promoted_tasks.append(tid)
            it_new = info["item"]
            pb_new: bytes = info["prompt_bytes"]
            psha_new = str(it_new["prompt_sha256_by_arm"][V52_SINGLE_ARM])

            pf = m_dir / f"arm_{V52_SINGLE_ARM}" / "tasks" / tid / "prompt.txt"
            pf.parent.mkdir(parents=True, exist_ok=True)
            pf.write_bytes(pb_new)

            reused_rec = sha_map.get((m, tid, psha_new))
            eff_needs_run = bool(info.get("needs_live_run")) and (reused_rec is None)
            if reused_rec is not None and info.get("needs_live_run"):
                reused_sha_records.append(reused_rec)
            if eff_needs_run:
                delta_ids.append(tid)

            vres = verify_assembled_v52_single_arm_prompt(item=it_new, materials_dir=m_dir)
            if not vres["ok"]:
                raise RuntimeError(f"{wave_tag} prompt verification failed for ({m}, {tid}): {vres['errors']}")

            items_m.append(it_new)
            hash_rows.append(
                {
                    "model_profile": m,
                    "task_id": tid,
                    "dataset": it_new["dataset"],
                    "needs_live_run": eff_needs_run,
                    "reused_prior_sha": bool(reused_rec is not None and info.get("needs_live_run")),
                    "allow_remove": bool(it_new.get("allow_remove", True)),
                    "wake_reason": info["wake_reason"],
                    "gate_reason": info["gate_reason"],
                    "promoted_count": len(info.get("promoted_ids") or []),
                    "menu_bytes": int(info.get("menu_bytes") or 0),
                    "prompt_bytes": int(it_new["prompt_bytes_by_arm"][V52_SINGLE_ARM]),
                    "prompt_sha256": psha_new,
                }
            )

        reused_rf = wave_dir / "runs-reused" / m / "v52-runs.jsonl"
        reused_rf.parent.mkdir(parents=True, exist_ok=True)
        with reused_rf.open("w", encoding="utf-8") as fr:
            for rrec in reused_sha_records:
                fr.write(json.dumps(rrec, ensure_ascii=False) + "\n")

        hashes_csv = m_dir / "canonical-prompt-hashes.csv"
        if hash_rows:
            with hashes_csv.open("w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(hash_rows[0].keys()))
                w.writeheader()
                w.writerows(hash_rows)
        else:
            hashes_csv.write_text("model_profile,task_id\n", encoding="utf-8")

        pilot_all_p = m_dir / "pilot-ids.json"
        delta_p = m_dir / "delta-pilot-ids.json"
        write_json(pilot_all_p, all_ids)
        write_json(delta_p, delta_ids)

        plan_doc = {
            **{k: v for k, v in ref_plan.items() if k != "items"},
            "created_at": now_utc(),
            "router_policy_name": f"v56_FunnelRescue_{wave_tag}",
            "ranker": f"v56_{wave_tag}",
            "code_commit": _get_git_head_sha(),
            "t9d_audit_path": str(t9d_p),
            "t9d_audit_sha256": t9d_sha,
            "arms_text_sha256": arms_sha,
            "canonical_prompt_hashes_sha256": sha256_file(hashes_csv),
            "items": items_m,
        }
        plan_p = m_dir / "v52-plan.json"
        write_json(plan_p, plan_doc)

        pre_status = "ZERO_DELTA_REUSE"
        if delta_ids:
            pre_d = preflight_v52_single_arm_run(
                plan_path=plan_p,
                pilot_ids_path=delta_p,
                model_profile=m,
                max_runs=len(delta_ids),
                max_parallel=2,
                slot_base=20,
                require_credentials=False,
                allow_dev_oos=allow_dev_oos,
            )
            pre_status = pre_d["status"]

        summary_by_m[m] = {
            "preflight_status": pre_status,
            "active_tasks": len(all_ids),
            "reused_cached_tasks": len(all_ids) - len(delta_ids),
            "reused_prior_sha_tasks": len(reused_sha_records),
            "delta_tasks_to_run": len(delta_ids),
            "promoted_primary_card_tasks": len(promoted_tasks),
            "wake_reason_counts": dict(wake_counts),
            "gate_reason_counts": dict(gate_counts),
            "estimated_delta_cny": round(len(delta_ids) * CONSERVATIVE_CNY_PER_RUN[m], 2),
            "delta_pilot_ids": delta_ids,
        }

    readiness = {
        "schema": f"v56-{wave_tag}-readiness-v1",
        "version": V56_VERSION,
        "created_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "t9d_audit": t9d_doc,
        "public_features_jsonl": str(out_feats_p),
        "dev_labels_accessed": False,
        "test173_accessed": False,
        "models": summary_by_m,
    }
    write_json(wave_dir / "readiness-summary.json", readiness)
    return readiness


# ============================================================================
# 6. Wave 0, Wave 1, Wave 2 (`Train-197`) & Wave 3 (`Dev-63` OOS) Orchestration
# ============================================================================


def evaluate_wave0_offline_t12cv3_replay(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    w6_root: Path = DEFAULT_W6_PURE_STATIC_ROOT,
    v54_root: Path = DEFAULT_V54_OUTPUT_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    workers: int = 16,
) -> dict[str, Any]:
    """Wave 0 (`¥0.00`): Enrich `Train-197` public features with `RQ4` raw focal execution & replay `T12c-v3` on `v5.4.2`."""
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)
    v54_full = v54_root / "train197_online"
    v54_od = v54_root / "train197_ondemand"
    trace_dir = output_root / "trace_cache/train197"

    seals_p0_mt: dict[tuple[str, str], list[str]] = {}
    for m in MODELS:
        sf = DEFAULT_STAGE1_ROOT / m / "native-train-seals.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                seals_p0_mt[(m, str(r["task_id"]))] = list(r.get("canonical_p0") or [])

    pos_156 = sorted(t for t, r in train_cache.items() if r["dataset"] == "train_pos157" and t != "scrapy__scrapy__pr8067")
    neg_40 = sorted(t for t, r in train_cache.items() if "neg" in str(r["dataset"]))

    # Precompute RQ4 raw focal execution flags per task (`rq4_complete_traced`, `rq4_task_has_d1_hits`, `rq4_executed_any_focal_prod`)
    rq4_exec_flags_by_tid: dict[str, dict[str, dict[str, bool]]] = {}
    for tid in (*pos_156, *neg_40):
        cmeta = train_cache[tid]
        tdir = Path(cmeta["stage1_task_dir"])
        ws = tdir / "workspace"
        tmd = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
        idx = build_or_load_source_index(ws, cache_dir=DEFAULT_SOURCE_INDEX_CACHE, use_disk_cache=True)
        clues = extract_task_clues(tmd)
        spec = extract_base_prod_implicit_spec(tmd, idx, clues=clues)
        dyn_ledger, focal_defs = _load_task_dynamic_ledger_and_focal_defs(
            trace_cache_path=trace_dir / f"{tid}.json",
            base_sha=str(cmeta["base_sha"]),
            index=idx,
            spec=spec,
            clues=clues,
        )
        has_focal = bool(
            dyn_ledger.collection_status == "ok"
            and focal_defs
            and any(pf in dyn_ledger.production_to_tests for pf in focal_defs)
        )
        t_flags: dict[str, dict[str, bool]] = {}
        if dyn_ledger.collection_status == "ok":
            for cid_t, st_t in dyn_ledger.test_status_by_id.items():
                if st_t == "complete":
                    epfs = set((dyn_ledger.test_to_production_depths.get(cid_t) or {}).keys())
                    t_flags[cid_t] = {
                        "rq4_complete_traced": True,
                        "rq4_task_has_d1_hits": has_focal,
                        "rq4_executed_any_focal_prod": (bool(epfs & focal_defs) if has_focal else True),
                    }
        rq4_exec_flags_by_tid[tid] = t_flags

    out_by_m: dict[str, Any] = {}
    for m in MODELS:
        base_delta_ids = set(read_json(v54_od / f"materials/{m}/delta-pilot-ids.json"))
        w6_items = {
            str(it["task_id"]): it
            for it in read_json(w6_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")["items"]
        }
        v54_items = {
            str(it["task_id"]): it
            for it in read_json(v54_full / f"materials/{m}/v52-plan.json")["items"]
        }
        routed_gap_ids = {
            tid
            for tid in sorted(base_delta_ids)
            if len(seals_p0_mt.get((m, tid)) or []) > 0
            or len({c.split("::", 1)[0] for c in (w6_items[tid].get("displayed_candidate_ids") or [])}) >= 3
        }

        w6_feats: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        with (w6_root / "shared/w6-public-features.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if str(o.get("model_profile")) == m and str(o.get("task_id")) in w6_items:
                        w6_feats[str(o["task_id"])][str(o["test_id"])] = o
        v54_feats: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        with (v54_full / "shared/train197_online-unified-public-features.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    if str(o.get("model_profile")) == m:
                        v54_feats[str(o["task_id"])][str(o["test_id"])] = o

        w6_runs: dict[str, dict[str, Any]] = {}
        for p in (
            w6_root / f"runs/W6_8_S/{m}/v52-runs.jsonl",
            w6_root / f"runs-delta/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
        ):
            if p.is_file():
                for ln in p.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        w6_runs[str(o["task_id"])] = o
        v54_runs: dict[str, dict[str, Any]] = {}
        for ln in (v54_full / f"runs/{m}/v52-runs.jsonl").read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                v54_runs[str(o["task_id"])] = o

        preds: dict[str, list[str]] = {}
        for tid in (*pos_156, *neg_40):
            p0_l = list(seals_p0_mt.get((m, tid)) or [])
            if tid not in w6_items:
                preds[tid] = p0_l
                continue
            use_ac = tid in routed_gap_ids
            src_rec = v54_runs[tid]["arms"][V52_SINGLE_ARM] if use_ac else w6_runs[tid]["arms"][V52_SINGLE_ARM]
            it_use = v54_items[tid] if use_ac else w6_items[tid]
            base_f = dict(v54_feats.get(tid, {}) if use_ac else w6_feats.get(tid, {}))
            # Overlay unified_pool_rank / eqrrf_channels_hit from train_cache + RQ4 raw execution flags
            u_rows = ((train_cache[tid]["models"].get(m) or {}).get("rows_by_id")) or {}
            t_rq4 = rq4_exec_flags_by_tid.get(tid, {})
            for cid_k in set(base_f.keys()) | set(u_rows.keys()) | set(t_rq4.keys()):
                merged_r = {**(u_rows.get(cid_k) or {}), **(base_f.get(cid_k) or {}), **(t_rq4.get(cid_k) or {})}
                base_f[cid_k] = merged_r

            if src_rec.get("failure_reason"):
                preds[tid] = p0_l
                continue
            s_add = list(src_rec.get("structured_add") or [])
            s_rem = list(src_rec.get("structured_remove") or [])
            if not s_add and not s_rem:
                preds[tid] = p0_l
                continue
            tdir_p = Path(train_cache[tid]["stage1_task_dir"])
            ws_p = tdir_p / "workspace"
            tmd_txt = (tdir_p / "experiment-inputs/task.md").read_text(encoding="utf-8")
            sidx_p = load_cached_source_index_payload(
                tree_sha256=str(train_cache[tid]["tree_sha256"]),
                workspace_dir=ws_p,
                cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
            )
            eff_allow_rem = not check_rule1_zero_review_shield(p0_l, u_rows)
            re_m = apply_v52_structured_delta(
                repo_root=ws_p,
                canonical_p0=p0_l,
                delta={
                    "add": [str(x["test_id"]) for x in s_add],
                    "remove": [str(x["test_id"]) for x in s_rem],
                    "structured_add": s_add,
                    "structured_remove": s_rem,
                },
                task_markdown=tmd_txt,
                d_features_by_id=base_f,
                displayed_candidate_ids=list(it_use.get("displayed_candidate_ids") or []),
                rendered_repo_facts=list(it_use.get("rendered_repo_facts") or []),
                source_index_payload=sidx_p,
                source_index_cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                enable_t12c_verifier=True,
                enable_t12c_v2_w6_contract=True,
                allow_remove=eff_allow_rem,
                enable_extension_host_allowance=True,
            )
            preds[tid] = list(re_m["p1"])

        out_by_m[m] = _score_train197_predictions(
            model=m,
            pos_156=pos_156,
            neg_40=neg_40,
            seals_p0_mt=seals_p0_mt,
            labels_map=labels_map,
            preds_by_tid=preds,
        )

    rep = {
        "schema": "v56-wave0-offline-t12cv3-replay-v1",
        "version": V56_VERSION,
        "evaluated_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "live_llm_calls": 0,
        "measured_cost_cny": 0.0,
        "dev63_labels_accessed": False,
        "test173_accessed": False,
        "models": out_by_m,
    }
    write_json(output_root / "wave0-offline-t12cv3-replay-report.json", rep)
    return rep


def _score_train197_predictions(
    *,
    model: str,
    pos_156: Sequence[str],
    neg_40: Sequence[str],
    seals_p0_mt: dict[tuple[str, str], list[str]],
    labels_map: dict[str, Any],
    preds_by_tid: dict[str, list[str]],
    delta_set: set[str] | None = None,
) -> dict[str, Any]:
    tp_sum = fp_sum = fn_sum = 0
    fn_rec = tp_lost = fp_add = fp_rem = 0
    exact_p0_tot = exact_p0_dmg = 0
    f1_p0_all: dict[str, float] = {}
    f1_p1_all: dict[str, float] = {}
    changes: list[dict[str, Any]] = []
    dset = delta_set or set()

    for tid in pos_156:
        gold = set(labels_map[tid]["gold_testcases"])
        p0_l = list(seals_p0_mt.get((model, tid)) or [])
        p0_s = set(p0_l)
        p1_s = set(preds_by_tid.get(tid, p0_l))
        p0_f1 = 100.0 * _set_prf(p0_s, gold)[2]
        p1_f1 = 100.0 * _set_prf(p1_s, gold)[2]
        f1_p0_all[tid] = p0_f1
        f1_p1_all[tid] = p1_f1

        if p0_s == gold:
            exact_p0_tot += 1
            if p1_s != gold:
                exact_p0_dmg += 1

        tp_sum += len(p1_s & gold)
        fp_sum += len(p1_s - gold)
        fn_sum += len(gold - p1_s)
        fn_rec += len((p1_s - p0_s) & gold)
        tp_lost += len((p0_s - p1_s) & gold)
        fp_add += len((p1_s - p0_s) - gold)
        fp_rem += len((p0_s - p1_s) - gold)

        if p1_s != p0_s:
            changes.append(
                {
                    "task_id": tid,
                    "in_live_delta": (tid in dset),
                    "p0_f1": round(p0_f1, 2),
                    "p1_f1": round(p1_f1, 2),
                    "delta_f1_pp": round(p1_f1 - p0_f1, 2),
                    "fn_rescued": sorted((p1_s - p0_s) & gold),
                    "tp_lost": sorted((p0_s - p1_s) & gold),
                    "fp_added": sorted((p1_s - p0_s) - gold),
                    "fp_removed": sorted((p0_s - p1_s) - gold),
                }
            )

    neg_clean_p0 = 0
    neg_clean = 0
    neg_newly_polluted: list[str] = []
    for tid in neg_40:
        p0_l = list(seals_p0_mt.get((model, tid)) or [])
        p0_s = set(p0_l)
        p1_s = set(preds_by_tid.get(tid, p0_l))
        if len(p0_s) == 0:
            neg_clean_p0 += 1
        if len(p1_s) == 0:
            neg_clean += 1
        elif len(p0_s) == 0:
            neg_newly_polluted.append(tid)

    deltas = [f1_p1_all[t] - f1_p0_all[t] for t in pos_156]
    w = sum(1 for d in deltas if d > 1e-6)
    l = sum(1 for d in deltas if d < -1e-6)
    ties = len(pos_156) - w - l

    return {
        "pos_tasks": len(pos_156),
        "neg_tasks": len(neg_40),
        "p0_macro_f1_pct": round(sum(f1_p0_all.values()) / len(pos_156), 4),
        "macro_f1_pct": round(sum(f1_p1_all.values()) / len(pos_156), 4),
        "delta_vs_p0_macro_f1_pp": round(sum(deltas) / len(pos_156), 4),
        "perm_p_vs_p0": _paired_perm_p(deltas),
        "wins_ties_losses_vs_p0": f"{w}/{ties}/{l}",
        "micro_f1_pct": round(100.0 * (2 * tp_sum) / max(1, 2 * tp_sum + fp_sum + fn_sum), 4),
        "FN_rec": fn_rec,
        "TP_lost": tp_lost,
        "FP_add": fp_add,
        "FP_rem": fp_rem,
        "exact_p0_damaged": f"{exact_p0_dmg}/{exact_p0_tot}",
        "neg_40_clean": f"{neg_clean}/{len(neg_40)}",
        "neg_40_net_loss_vs_p0": max(0, neg_clean_p0 - neg_clean),
        "neg_40_newly_polluted": neg_newly_polluted,
        "changed_positive_prs": changes,
    }


def build_wave1_train197_woken_materials(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    w6_root: Path = DEFAULT_W6_PURE_STATIC_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    wave_subdir: str = DEFAULT_WAVE1_SUBDIR,
    workers: int = 16,
) -> dict[str, Any]:
    """Build Wave 1.5 (`v5.6.1` `Train-197` Woken: Rule A Primary-Card-Only + Rule B G1 `<= 680 B` Menu/`Delta S`)."""
    wave_dir = output_root / wave_subdir
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    trace_dir = output_root / "trace_cache/train197"

    w6_items_mt: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    w6_pfiles_mt: dict[str, dict[str, str]] = defaultdict(dict)
    for m in MODELS:
        p_doc = read_json(w6_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")
        for it in p_doc.get("items") or []:
            tk = str(it["task_id"])
            w6_items_mt[tk][m] = it
            w6_pfiles_mt[tk][m] = str(
                w6_root / f"materials/W6_8_S_E4_ND/{m}/arm_{V52_SINGLE_ARM}/tasks/{tk}/prompt.txt"
            )

    jobs = []
    for tid in sorted(w6_items_mt.keys()):
        pm_cfg = {
            m: {
                "mode": "woken_w6",
                "canonical_p0": list(w6_items_mt[tid][m].get("canonical_p0") or []),
                "base_top8_ids": list(w6_items_mt[tid][m].get("displayed_candidate_ids") or []),
                "orig_w6_item": w6_items_mt[tid][m],
                "orig_w6_prompt_path": w6_pfiles_mt[tid][m],
            }
            for m in w6_items_mt[tid]
        }
        jobs.append(
            (
                tid,
                train_cache[tid],
                pm_cfg,
                str(trace_dir / f"{tid}.json"),
                str(git_cache_dir),
                str(DEFAULT_SOURCE_INDEX_CACHE),
                False,
            )
        )

    worker_res: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for r in pool.map(_v56_prepare_task_worker, jobs):
            worker_res[str(r["task_id"])] = r["models"]

    reusable_sha = _load_reusable_runs_by_prompt_sha(output_root=output_root, allow_dev_oos=False)
    return _write_wave_materials_and_preflight(
        wave_dir=wave_dir,
        wave_tag=wave_subdir,
        worker_res=worker_res,
        base_public_features_jsonl=w6_root / "shared/w6-public-features.jsonl",
        allow_dev_oos=False,
        reusable_runs_by_sha=reusable_sha,
    )


def build_wave2_train197_locked_addonly_materials(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    w6_root: Path = DEFAULT_W6_PURE_STATIC_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    wide_empty_p0: bool = False,
    workers: int = 16,
) -> dict[str, Any]:
    """Build Wave 2 (`Train-197` Surgical Add-Only Locked-Task Wake `W-Add1 U W-Add2`, `allow_remove = False`)."""
    wave_tag = "wave2_locked_wide" if wide_empty_p0 else "wave2_locked_addonly"
    wave_dir = output_root / wave_tag
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    trace_dir = output_root / "trace_cache/train197"

    w6_woken_mt: dict[str, set[str]] = {}
    for m in MODELS:
        p_doc = read_json(w6_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")
        w6_woken_mt[m] = {str(it["task_id"]) for it in (p_doc.get("items") or [])}

    seals_p0_mt: dict[tuple[str, str], list[str]] = {}
    for m in MODELS:
        sf = DEFAULT_STAGE1_ROOT / m / "native-train-seals.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                seals_p0_mt[(m, str(r["task_id"]))] = list(r.get("canonical_p0") or [])

    top8_mt: dict[tuple[str, str], list[str]] = {}
    for ln in (v53_root / "train197/shared/train197-unified-w6-top8-lists.jsonl").read_text(encoding="utf-8").splitlines():
        if ln.strip():
            o = json.loads(ln)
            top8_mt[(str(o["model"]), str(o["task_id"]))] = list(o.get("displayed_ids") or [])

    jobs = []
    for tid, cmeta in sorted(train_cache.items()):
        if tid == "scrapy__scrapy__pr8067":
            continue
        pm_cfg = {}
        for m in MODELS:
            if m in cmeta["models"] and tid not in w6_woken_mt[m]:
                pm_cfg[m] = {
                    "mode": "locked_candidate",
                    "canonical_p0": list(seals_p0_mt.get((m, tid)) or []),
                    "base_top8_ids": list(top8_mt.get((m, tid)) or []),
                }
        if pm_cfg:
            jobs.append(
                (
                    tid,
                    cmeta,
                    pm_cfg,
                    str(trace_dir / f"{tid}.json"),
                    str(git_cache_dir),
                    str(DEFAULT_SOURCE_INDEX_CACHE),
                    wide_empty_p0,
                )
            )

    worker_res: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for r in pool.map(_v56_prepare_task_worker, jobs):
            worker_res[str(r["task_id"])] = r["models"]

    reusable_sha = _load_reusable_runs_by_prompt_sha(output_root=output_root, allow_dev_oos=False)
    return _write_wave_materials_and_preflight(
        wave_dir=wave_dir,
        wave_tag=wave_tag,
        worker_res=worker_res,
        base_public_features_jsonl=w6_root / "shared/w6-public-features.jsonl",
        allow_dev_oos=False,
        reusable_runs_by_sha=reusable_sha,
    )


def run_wave_delta_containers(
    *,
    output_root: Path,
    wave_subdir: str,
    wave_tag: str,
    allow_dev_oos: bool = False,
    ds_parallel: int = 8,
    glm_parallel: int = 2,
    ds_slot_base: int = 20,
    glm_slot_base: int = 50,
    authorize_live: bool = False,
) -> dict[str, Any]:
    """Execute ONLY `delta-pilot-ids.json` containers for a prepared wave with strict pre-wave budget guard."""
    wave_dir = output_root / wave_subdir
    pub_feats = wave_dir / f"shared/{wave_tag}-public-features.jsonl"
    src_cache = HIST_DEV63_SOURCE_CACHE if allow_dev_oos else DEFAULT_SOURCE_INDEX_CACHE

    ds_ids = read_json(wave_dir / "materials/deepseek-flash/delta-pilot-ids.json")
    glm_ids = read_json(wave_dir / "materials/glm-5-3-flash/delta-pilot-ids.json")
    b_chk = check_budget_before_wave(
        output_root=output_root,
        wave_name=wave_tag,
        ds_runs=len(ds_ids),
        glm_runs=len(glm_ids),
    )

    def _run_m(m: str) -> tuple[str, dict[str, Any]]:
        mat_m = wave_dir / "materials" / m
        delta_p = mat_m / "delta-pilot-ids.json"
        d_ids = read_json(delta_p)
        if not d_ids:
            return m, {"dispatched_unique_physical_runs": 0, "note": "Zero delta tasks."}
        par = ds_parallel if m == "deepseek-flash" else min(2, glm_parallel)
        sb = ds_slot_base if m == "deepseek-flash" else glm_slot_base
        res_m = execute_v52_single_arm(
            plan_path=mat_m / "v52-plan.json",
            pilot_ids_path=delta_p,
            model_profile=m,
            output_dir=wave_dir / "runs-delta" / m,
            max_runs=len(d_ids),
            max_parallel=par,
            slot_base=sb,
            authorize_live=authorize_live,
            public_features_jsonl=pub_feats,
            source_index_cache_dir=src_cache,
            allow_dev_oos=allow_dev_oos,
            enable_t12c_v2_w6_contract=True,
        )
        return m, res_m

    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for m_name, m_out in pool.map(_run_m, MODELS):
            results[m_name] = m_out
    return {"budget_check": b_chk, "runner_results": results}


def _compute_runs_cost_and_failures(
    model: str,
    runs_by_tid: dict[str, dict[str, Any]],
    runs_root_dir: Path | None = None,
) -> dict[str, Any]:
    r_in, r_cache, r_out = RATES_PER_1M[model]
    usd_to_cny = 7.25
    cny = 0.0
    failures = 0
    in_toks: list[int] = []
    out_toks: list[int] = []
    for tid, lrec in runs_by_tid.items():
        arm_r = lrec["arms"][V52_SINGLE_ARM]
        if arm_r.get("failure_reason"):
            failures += 1
        us = arm_r.get("usage") or {}
        if us.get("usage_status") == "COMPLETE":
            itk = int(us["input_tokens"])
            ctk = int(us["cached_input_tokens"])
            otk = int(us["output_tokens"])
            in_toks.append(itk)
            out_toks.append(otk)
            usd = ((itk - ctk) * r_in + ctk * r_cache + otk * r_out) / 1_000_000.0
            cny += usd * usd_to_cny
        elif runs_root_dir is not None:
            ag = runs_root_dir / "runs" / tid / f"arm_{V52_SINGLE_ARM}" / "output/agent.jsonl"
            itk = ctk = otk = 0
            if ag.is_file():
                for aln in ag.read_text(encoding="utf-8", errors="replace").splitlines():
                    if "turn.completed" in aln:
                        try:
                            ao = json.loads(aln)
                            u = ao.get("usage") or {}
                            itk += int(u.get("input_tokens") or 0)
                            ctk += int(u.get("cached_input_tokens") or 0)
                            otk += int(u.get("output_tokens") or 0)
                        except Exception:
                            pass
            if itk > 0 or otk > 0:
                usd = ((itk - ctk) * r_in + ctk * r_cache + otk * r_out) / 1_000_000.0
                cny += usd * usd_to_cny
            else:
                cny += 0.05  # 0-turn HTTP-429 / pre-execution abort reserve
        else:
            cny += WORST_CASE_RESERVE_CNY_PER_RUN[model]
    return {
        "runs_completed": len(runs_by_tid),
        "failures": failures,
        "mean_input_tokens": int(sum(in_toks) / max(1, len(in_toks))) if in_toks else None,
        "mean_output_tokens": int(sum(out_toks) / max(1, len(out_toks))) if out_toks else None,
        "measured_cost_cny": round(cny, 4),
    }


def evaluate_train197_cumulative_waves(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    w6_root: Path = DEFAULT_W6_PURE_STATIC_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    wave1_subdir: str = DEFAULT_WAVE1_SUBDIR,
    include_wave2_subdir: str | None = None,
) -> dict[str, Any]:
    """Evaluate `wave1_subdir` (`v5.6.1`) and optionally `wave1_subdir + include_wave2_subdir` on `Train-197`."""
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)
    w1_dir = output_root / wave1_subdir
    w2_dir = (output_root / include_wave2_subdir) if include_wave2_subdir else None

    seals_p0_mt: dict[tuple[str, str], list[str]] = {}
    for m in MODELS:
        sf = DEFAULT_STAGE1_ROOT / m / "native-train-seals.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                seals_p0_mt[(m, str(r["task_id"]))] = list(r.get("canonical_p0") or [])

    pos_156 = sorted(t for t, r in train_cache.items() if r["dataset"] == "train_pos157" and t != "scrapy__scrapy__pr8067")
    neg_40 = sorted(t for t, r in train_cache.items() if "neg" in str(r["dataset"]))

    # Load public features from Wave 1/1.5 (+ Wave 2 if present)
    w1_feat_tag = "wave1_woken" if wave1_subdir == "wave1_train197_woken" else wave1_subdir
    feats_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    for fp_j in [
        w1_dir / f"shared/{w1_feat_tag}-public-features.jsonl",
        *([w2_dir / f"shared/{include_wave2_subdir}-public-features.jsonl"] if w2_dir else []),
    ]:
        if fp_j.is_file():
            with fp_j.open("r", encoding="utf-8") as fh:
                for ln in fh:
                    if ln.strip():
                        o = json.loads(ln)
                        feats_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o

    # First ensure historical Wave 1 & Wave 1.5 true partial-adjusted spends are recorded honestly
    for hist_name, hist_sub in (("wave1_woken", "wave1_train197_woken"), ("wave1_5_v561_woken", "wave1_5_v561_woken")):
        hist_dir = output_root / hist_sub
        if hist_dir.is_dir() and wave1_subdir != hist_sub:
            hist_c: dict[str, tuple[int, float]] = {}
            for m in MODELS:
                hrf = hist_dir / f"runs-delta/{m}/v52-runs.jsonl"
                hruns = {}
                if hrf.is_file():
                    for ln in hrf.read_text(encoding="utf-8").splitlines():
                        if ln.strip():
                            o = json.loads(ln)
                            hruns[str(o["task_id"])] = o
                hs = _compute_runs_cost_and_failures(m, hruns, runs_root_dir=hist_dir / f"runs-delta/{m}")
                hist_c[m] = (hs["runs_completed"], hs["measured_cost_cny"])
            record_wave_measured_cost(
                output_root=output_root,
                wave_name=hist_name,
                ds_runs=hist_c["deepseek-flash"][0],
                glm_runs=hist_c["glm-5-3-flash"][0],
                ds_cny=hist_c["deepseek-flash"][1],
                glm_cny=hist_c["glm-5-3-flash"][1],
            )

    out_by_m: dict[str, Any] = {}
    w1_cost_by_m: dict[str, tuple[int, float]] = {}
    w2_cost_by_m: dict[str, tuple[int, float]] = {}

    for m in MODELS:
        w6_runs: dict[str, dict[str, Any]] = {}
        for p in (
            w6_root / f"runs/W6_8_S/{m}/v52-runs.jsonl",
            w6_root / f"runs-delta/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
        ):
            if p.is_file():
                for ln in p.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        w6_runs[str(o["task_id"])] = o

        w1_plan = {str(it["task_id"]): it for it in read_json(w1_dir / f"materials/{m}/v52-plan.json")["items"]}
        w1_delta_set = set(read_json(w1_dir / f"materials/{m}/delta-pilot-ids.json"))
        w1_delta_runs: dict[str, dict[str, Any]] = {}
        w1_rf = w1_dir / f"runs-delta/{m}/v52-runs.jsonl"
        if w1_rf.is_file():
            for ln in w1_rf.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    w1_delta_runs[str(o["task_id"])] = o
        w1_reused_runs: dict[str, dict[str, Any]] = {}
        w1_rrf = w1_dir / f"runs-reused/{m}/v52-runs.jsonl"
        if w1_rrf.is_file():
            for ln in w1_rrf.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    w1_reused_runs[str(o["task_id"])] = o

        w1_stats = _compute_runs_cost_and_failures(m, w1_delta_runs, runs_root_dir=w1_dir / f"runs-delta/{m}")
        w1_cost_by_m[m] = (w1_stats["runs_completed"], w1_stats["measured_cost_cny"])

        w2_plan: dict[str, dict[str, Any]] = {}
        w2_delta_runs: dict[str, dict[str, Any]] = {}
        w2_stats: dict[str, Any] = {"runs_completed": 0, "failures": 0, "measured_cost_cny": 0.0}
        if w2_dir and (w2_dir / f"materials/{m}/v52-plan.json").is_file():
            w2_plan = {str(it["task_id"]): it for it in read_json(w2_dir / f"materials/{m}/v52-plan.json")["items"]}
            for r_sub in ("runs-reused", "runs-delta"):
                w2_rf = w2_dir / f"{r_sub}/{m}/v52-runs.jsonl"
                if w2_rf.is_file():
                    for ln in w2_rf.read_text(encoding="utf-8").splitlines():
                        if ln.strip():
                            o = json.loads(ln)
                            w2_delta_runs[str(o["task_id"])] = o
            only_new_w2 = {}
            if (w2_dir / f"runs-delta/{m}/v52-runs.jsonl").is_file():
                for ln in (w2_dir / f"runs-delta/{m}/v52-runs.jsonl").read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        only_new_w2[str(o["task_id"])] = o
            w2_stats = _compute_runs_cost_and_failures(m, only_new_w2, runs_root_dir=w2_dir / f"runs-delta/{m}")
            w2_cost_by_m[m] = (w2_stats["runs_completed"], w2_stats["measured_cost_cny"])

        def _resolve_arm(include_w2: bool) -> dict[str, list[str]]:
            preds: dict[str, list[str]] = {}
            for tid in (*pos_156, *neg_40):
                p0_l = list(seals_p0_mt.get((m, tid)) or [])
                if tid in w1_plan:
                    it_use = w1_plan[tid]
                    if tid in w1_delta_set:
                        src_lrec = w1_delta_runs.get(tid)
                    elif tid in w1_reused_runs:
                        src_lrec = w1_reused_runs.get(tid)
                    else:
                        src_lrec = w6_runs.get(tid)
                elif include_w2 and tid in w2_plan:
                    it_use = w2_plan[tid]
                    src_lrec = w2_delta_runs.get(tid)
                else:
                    preds[tid] = p0_l
                    continue

                if not src_lrec:
                    preds[tid] = p0_l
                    continue
                src_rec = src_lrec["arms"][V52_SINGLE_ARM]
                if src_rec.get("failure_reason"):
                    preds[tid] = p0_l
                    continue
                s_add = list(src_rec.get("structured_add") or [])
                s_rem = list(src_rec.get("structured_remove") or [])
                if not s_add and not s_rem:
                    preds[tid] = p0_l
                    continue

                tdir_p = Path(train_cache[tid]["stage1_task_dir"])
                ws_p = tdir_p / "workspace"
                tmd_txt = (tdir_p / "experiment-inputs/task.md").read_text(encoding="utf-8")
                sidx_p = load_cached_source_index_payload(
                    tree_sha256=str(train_cache[tid]["tree_sha256"]),
                    workspace_dir=ws_p,
                    cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                )
                u_rows = ((train_cache[tid]["models"].get(m) or {}).get("rows_by_id")) or {}
                d_map = {**u_rows, **feats_mt.get((m, tid), {})}
                re_m = apply_v52_structured_delta(
                    repo_root=ws_p,
                    canonical_p0=p0_l,
                    delta={
                        "add": [str(x["test_id"]) for x in s_add],
                        "remove": [str(x["test_id"]) for x in s_rem],
                        "structured_add": s_add,
                        "structured_remove": s_rem,
                    },
                    task_markdown=tmd_txt,
                    d_features_by_id=d_map,
                    displayed_candidate_ids=list(it_use.get("displayed_candidate_ids") or []),
                    rendered_repo_facts=list(it_use.get("rendered_repo_facts") or []),
                    source_index_payload=sidx_p,
                    source_index_cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                    enable_t12c_verifier=True,
                    enable_t12c_v2_w6_contract=True,
                    allow_remove=bool(it_use.get("allow_remove", True)),
                    enable_extension_host_allowance=True,
                )
                preds[tid] = list(re_m["p1"])
            return preds

        w1_preds = _resolve_arm(include_w2=False)
        variants = {
            "Wave1_Woken_Promoted_MicroSlice_T12cV3": _score_train197_predictions(
                model=m,
                pos_156=pos_156,
                neg_40=neg_40,
                seals_p0_mt=seals_p0_mt,
                labels_map=labels_map,
                preds_by_tid=w1_preds,
                delta_set=w1_delta_set,
            )
        }
        if w2_dir and w2_plan:
            w12_preds = _resolve_arm(include_w2=True)
            variants["Wave1_Plus_Wave2_AddOnly_LockedWake"] = _score_train197_predictions(
                model=m,
                pos_156=pos_156,
                neg_40=neg_40,
                seals_p0_mt=seals_p0_mt,
                labels_map=labels_map,
                preds_by_tid=w12_preds,
                delta_set=w1_delta_set | set(w2_plan.keys()),
            )

        out_by_m[m] = {
            "wave1_run_stats": w1_stats,
            "wave2_run_stats": w2_stats,
            "variants": variants,
        }

    w1_cost_name = "wave1_woken" if wave1_subdir == "wave1_train197_woken" else wave1_subdir
    record_wave_measured_cost(
        output_root=output_root,
        wave_name=w1_cost_name,
        ds_runs=w1_cost_by_m["deepseek-flash"][0],
        glm_runs=w1_cost_by_m["glm-5-3-flash"][0],
        ds_cny=w1_cost_by_m["deepseek-flash"][1],
        glm_cny=w1_cost_by_m["glm-5-3-flash"][1],
    )
    if w2_cost_by_m:
        record_wave_measured_cost(
            output_root=output_root,
            wave_name=str(include_wave2_subdir),
            ds_runs=w2_cost_by_m.get("deepseek-flash", (0, 0.0))[0],
            glm_runs=w2_cost_by_m.get("glm-5-3-flash", (0, 0.0))[0],
            ds_cny=w2_cost_by_m.get("deepseek-flash", (0, 0.0))[1],
            glm_cny=w2_cost_by_m.get("glm-5-3-flash", (0, 0.0))[1],
        )

    ledger = load_budget_ledger(output_root)
    rep_name = (
        f"train197-{wave1_subdir}-plus-{include_wave2_subdir}-eval-report.json"
        if include_wave2_subdir
        else f"train197-{wave1_subdir}-eval-report.json"
    )
    rep = {
        "schema": "v56-train197-cumulative-wave-evaluation-v1",
        "version": V56_VERSION,
        "evaluated_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "budget_ledger": ledger,
        "dev63_labels_accessed": False,
        "test173_accessed": False,
        "models": out_by_m,
    }
    write_json(output_root / rep_name, rep)
    return rep


# ============================================================================
# 7. Wave 3: Single Locked Zero-Label Out-of-Sample `Dev-63` Blind Evaluation
# ============================================================================


def build_wave3_dev63_oos_materials(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    dev_w6_root: Path = DEFAULT_DEV63_OOS_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    enable_wave2_locked_wake: bool = False,
    wide_empty_p0: bool = False,
    workers: int = 16,
) -> dict[str, Any]:
    """Zero-label `Dev-63` (`33` Pos + `30` Neg) OOS material builder (`dev_labels_accessed = False`!)."""
    wave_dir = output_root / "wave3_dev63_oos"
    dev_cache = read_json(v53_root / "cache/dev63-unified-extracted.json")
    trace_dir = output_root / "trace_cache/dev63"

    # Load frozen Dev-63 W6_8_S_E4_ND (`S+Repo+CS`) Option-A items (`17 DS / 20 GLM`)
    w6_items_mt: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
    w6_pfiles_mt: dict[str, dict[str, str]] = defaultdict(dict)
    for m in MODELS:
        p_doc = read_json(dev_w6_root / f"materials/W6_8_S_E4_ND/{m}/v52-plan.json")
        for it in p_doc.get("items") or []:
            tk = str(it["task_id"])
            w6_items_mt[tk][m] = it
            w6_pfiles_mt[tk][m] = str(
                dev_w6_root / f"materials/W6_8_S_E4_ND/{m}/arm_{V52_SINGLE_ARM}/tasks/{tk}/prompt.txt"
            )

    # Load frozen Dev-63 Stage-1 sealed P0 & Top-8 lists (from v53 dev63_full63 plan, zero labels!)
    seals_p0_mt: dict[tuple[str, str], list[str]] = {}
    top8_mt: dict[tuple[str, str], list[str]] = {}
    for m in MODELS:
        sf = HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl"
        for ln in sf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                seals_p0_mt[(m, str(r["task_id"]))] = list(r.get("canonical_p0") or [])
        v53_plan = read_json(v53_root / f"dev63_full63/materials/{m}/v52-plan.json")
        for it in v53_plan.get("items") or []:
            top8_mt[(m, str(it["task_id"]))] = list(it.get("displayed_candidate_ids") or [])

    jobs = []
    for tid, cmeta in sorted(dev_cache.items()):
        pm_cfg = {}
        for m in MODELS:
            if tid in w6_items_mt and m in w6_items_mt[tid]:
                pm_cfg[m] = {
                    "mode": "woken_w6",
                    "canonical_p0": list(w6_items_mt[tid][m].get("canonical_p0") or []),
                    "base_top8_ids": list(w6_items_mt[tid][m].get("displayed_candidate_ids") or []),
                    "orig_w6_item": w6_items_mt[tid][m],
                    "orig_w6_prompt_path": w6_pfiles_mt[tid][m],
                }
            elif enable_wave2_locked_wake:
                pm_cfg[m] = {
                    "mode": "locked_candidate",
                    "canonical_p0": list(seals_p0_mt.get((m, tid)) or []),
                    "base_top8_ids": list(top8_mt.get((m, tid)) or []),
                }
        if pm_cfg:
            jobs.append(
                (
                    tid,
                    cmeta,
                    pm_cfg,
                    str(trace_dir / f"{tid}.json"),
                    str(git_cache_dir),
                    str(HIST_DEV63_SOURCE_CACHE),
                    wide_empty_p0,
                )
            )

    worker_res: dict[str, dict[str, dict[str, Any]]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for r in pool.map(_v56_prepare_task_worker, jobs):
            worker_res[str(r["task_id"])] = r["models"]

    reusable_dev_sha = _load_reusable_runs_by_prompt_sha(output_root=output_root, allow_dev_oos=True)
    return _write_wave_materials_and_preflight(
        wave_dir=wave_dir,
        wave_tag="wave3_dev63_oos",
        worker_res=worker_res,
        base_public_features_jsonl=dev_w6_root / "shared/dev63-w6-public-features.jsonl",
        allow_dev_oos=True,
        reusable_runs_by_sha=reusable_dev_sha,
    )


def evaluate_wave3_dev63_oos(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    v54_root: Path = DEFAULT_V54_OUTPUT_ROOT,
    dev_w6_root: Path = DEFAULT_DEV63_OOS_ROOT,
    output_root: Path = DEFAULT_V55_OUTPUT_ROOT,
) -> dict[str, Any]:
    """Single-shot OOS scoring of `Dev-63` (`33` Pos + `30` Neg) vs `A_Native_P0`, `v5.3`, and `v5.4.2`."""
    wave_dir = output_root / "wave3_dev63_oos"
    dev_cache = read_json(v53_root / "cache/dev63-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)
    v54_dev_rep = read_json(v54_root / "dev63_ondemand/dev63-ondemand-oos-evaluation-report.json")

    feats_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    fp_j = wave_dir / "shared/wave3_dev63_oos-public-features.jsonl"
    with fp_j.open("r", encoding="utf-8") as fh:
        for ln in fh:
            if ln.strip():
                o = json.loads(ln)
                feats_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o

    out_by_m: dict[str, Any] = {}
    cost_by_m: dict[str, tuple[int, float]] = {}

    for m in MODELS:
        p0_by_tid: dict[str, list[str]] = {}
        for ln in (HIST_DEV63_ROOT / f"public-static/native-seals-{m}.jsonl").read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                p0_by_tid[str(r["task_id"])] = list(r.get("canonical_p0") or [])

        pos_33 = sorted(t for t, r in dev_cache.items() if r["dataset"] == "dev_pos33")
        neg_30 = sorted(t for t, r in dev_cache.items() if r["dataset"] == "dev_neg30")

        # Load cached W6_8_S_E4_ND OOS runs (`runs/W6_8_S_E4_ND/{m}/v52-runs.jsonl`) AND cached v5.3 full63 runs
        w6_dev_runs: dict[str, dict[str, Any]] = {}
        for p in (
            dev_w6_root / f"runs/W6_8_S/{m}/v52-runs.jsonl",
            dev_w6_root / f"runs-delta/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
            dev_w6_root / f"runs/W6_8_S_E4_ND/{m}/v52-runs.jsonl",
        ):
            if p.is_file():
                for ln in p.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        w6_dev_runs[str(o["task_id"])] = o

        v53_full_runs: dict[str, dict[str, Any]] = {}
        v53_plan_items = {
            str(it["task_id"]): it
            for it in read_json(v53_root / f"dev63_full63/materials/{m}/v52-plan.json")["items"]
        }
        for ln in (v53_root / f"dev63_full63/runs/{m}/v52-runs.jsonl").read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                v53_full_runs[str(o["task_id"])] = o

        plan_items = {str(it["task_id"]): it for it in read_json(wave_dir / f"materials/{m}/v52-plan.json")["items"]}
        delta_set = set(read_json(wave_dir / f"materials/{m}/delta-pilot-ids.json"))
        delta_runs: dict[str, dict[str, Any]] = {}
        rf = wave_dir / f"runs-delta/{m}/v52-runs.jsonl"
        if rf.is_file():
            for ln in rf.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    delta_runs[str(o["task_id"])] = o
        r_stats = _compute_runs_cost_and_failures(m, delta_runs, runs_root_dir=wave_dir / f"runs-delta/{m}")
        cost_by_m[m] = (r_stats["runs_completed"], r_stats["measured_cost_cny"])
        reused_dev_runs: dict[str, dict[str, Any]] = {}
        rrf_dev = wave_dir / f"runs-reused/{m}/v52-runs.jsonl"
        if rrf_dev.is_file():
            for ln in rrf_dev.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    reused_dev_runs[str(o["task_id"])] = o

        def _resolve_dev(use_full63_fallback: bool) -> dict[str, list[str]]:
            preds: dict[str, list[str]] = {}
            for tid in (*pos_33, *neg_30):
                p0_l = list(p0_by_tid.get(tid) or [])
                if tid in plan_items:
                    it_use = plan_items[tid]
                    if tid in delta_set:
                        src_lrec = delta_runs.get(tid)
                    elif tid in reused_dev_runs:
                        src_lrec = reused_dev_runs.get(tid)
                    else:
                        src_lrec = w6_dev_runs.get(tid)
                elif use_full63_fallback and tid in v53_full_runs:
                    it_use = v53_plan_items[tid]
                    src_lrec = v53_full_runs[tid]
                else:
                    preds[tid] = p0_l
                    continue

                if not src_lrec:
                    preds[tid] = p0_l
                    continue
                src_rec = src_lrec["arms"][V52_SINGLE_ARM]
                if src_rec.get("failure_reason"):
                    preds[tid] = p0_l
                    continue
                s_add = list(src_rec.get("structured_add") or [])
                s_rem = list(src_rec.get("structured_remove") or [])
                if not s_add and not s_rem:
                    preds[tid] = p0_l
                    continue

                tdir_p = Path(dev_cache[tid]["stage1_task_dir"])
                ws_p = tdir_p / "workspace"
                tmd_txt = (tdir_p / "experiment-inputs/task.md").read_text(encoding="utf-8")
                sidx_p = load_cached_source_index_payload(
                    tree_sha256=str(dev_cache[tid]["tree_sha256"]),
                    workspace_dir=ws_p,
                    cache_dir=HIST_DEV63_SOURCE_CACHE,
                )
                u_rows = ((dev_cache[tid]["models"].get(m) or {}).get("rows_by_id")) or {}
                d_map = {**u_rows, **feats_mt.get((m, tid), {})}
                re_m = apply_v52_structured_delta(
                    repo_root=ws_p,
                    canonical_p0=p0_l,
                    delta={
                        "add": [str(x["test_id"]) for x in s_add],
                        "remove": [str(x["test_id"]) for x in s_rem],
                        "structured_add": s_add,
                        "structured_remove": s_rem,
                    },
                    task_markdown=tmd_txt,
                    d_features_by_id=d_map,
                    displayed_candidate_ids=list(it_use.get("displayed_candidate_ids") or []),
                    rendered_repo_facts=list(it_use.get("rendered_repo_facts") or []),
                    source_index_payload=sidx_p,
                    source_index_cache_dir=HIST_DEV63_SOURCE_CACHE,
                    enable_t12c_verifier=True,
                    enable_t12c_v2_w6_contract=True,
                    allow_remove=bool(it_use.get("allow_remove", True)),
                    enable_extension_host_allowance=True,
                )
                preds[tid] = list(re_m["p1"])
            return preds

        seals_dev_mt = {(m, t): p0_by_tid.get(t, []) for t in (*pos_33, *neg_30)}
        preds_selective = _resolve_dev(use_full63_fallback=False)
        preds_full63 = _resolve_dev(use_full63_fallback=True)

        sc_sel = _score_train197_predictions(
            model=m,
            pos_156=pos_33,
            neg_40=neg_30,
            seals_p0_mt=seals_dev_mt,
            labels_map=labels_map,
            preds_by_tid=preds_selective,
            delta_set=delta_set,
        )
        sc_full = _score_train197_predictions(
            model=m,
            pos_156=pos_33,
            neg_40=neg_30,
            seals_p0_mt=seals_dev_mt,
            labels_map=labels_map,
            preds_by_tid=preds_full63,
            delta_set=delta_set,
        )
        out_by_m[m] = {
            "delta_run_stats": r_stats,
            "v54_2_incumbent_full63_macro_f1_pct": v54_dev_rep["models"][m]["variants"]["V54_2_OnDemand_Full63"]["macro_f1_pct"],
            "v54_2_incumbent_full63_micro_f1_pct": v54_dev_rep["models"][m]["variants"]["V54_2_OnDemand_Full63"]["micro_f1_pct"],
            "v54_2_incumbent_optiona_macro_f1_pct": v54_dev_rep["models"][m]["variants"]["V54_2_OnDemand_OptionA"]["macro_f1_pct"],
            "variants": {
                "V56_Selective_OptionA_Plus_AddOnlyWake": sc_sel,
                "V56_Full63_Hybrid": sc_full,
            },
        }

    record_wave_measured_cost(
        output_root=output_root,
        wave_name="wave3_dev63_oos",
        ds_runs=cost_by_m["deepseek-flash"][0],
        glm_runs=cost_by_m["glm-5-3-flash"][0],
        ds_cny=cost_by_m["deepseek-flash"][1],
        glm_cny=cost_by_m["glm-5-3-flash"][1],
    )
    rep = {
        "schema": "v56-wave3-dev63-oos-evaluation-v1",
        "version": V56_VERSION,
        "evaluated_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "budget_ledger": load_budget_ledger(output_root),
        "test173_accessed": False,
        "models": out_by_m,
    }
    write_json(output_root / "dev63-v56-oos-evaluation-report.json", rep)
    return rep


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="v5.6 End-to-End Funnel FN-Rescue Suite (Waves 0, 1, 2, 3).")
    p.add_argument("--output-root", type=Path, default=DEFAULT_V55_OUTPUT_ROOT)
    p.add_argument("--workers", type=int, default=16)
    p.add_argument("--wave1-subdir", type=str, default=DEFAULT_WAVE1_SUBDIR)
    p.add_argument("--eval-wave0", action="store_true")
    p.add_argument("--build-wave1", action="store_true")
    p.add_argument("--run-wave1", action="store_true")
    p.add_argument("--eval-wave1", action="store_true")
    p.add_argument("--build-wave2", action="store_true")
    p.add_argument("--run-wave2", action="store_true")
    p.add_argument("--eval-wave2", action="store_true")
    p.add_argument("--wide-empty-p0", action="store_true")
    p.add_argument("--build-dev63", action="store_true")
    p.add_argument("--run-dev63", action="store_true")
    p.add_argument("--eval-dev63", action="store_true")
    p.add_argument("--enable-dev63-wave2-wake", action="store_true")
    p.add_argument("--authorize-live-models", action="store_true")
    p.add_argument("--ds-parallel", type=int, default=8)
    p.add_argument("--glm-parallel", type=int, default=1)
    args = p.parse_args(argv)

    w1_sub = str(args.wave1_subdir)
    w1_tag = "wave1_woken" if w1_sub == "wave1_train197_woken" else w1_sub
    w2_sub = "wave2_locked_wide" if args.wide_empty_p0 else "wave2_locked_addonly"

    if args.eval_wave0:
        res = evaluate_wave0_offline_t12cv3_replay(output_root=args.output_root, workers=args.workers)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.build_wave1:
        res = build_wave1_train197_woken_materials(
            output_root=args.output_root,
            wave_subdir=w1_sub,
            workers=args.workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.run_wave1:
        res = run_wave_delta_containers(
            output_root=args.output_root,
            wave_subdir=w1_sub,
            wave_tag=w1_tag,
            allow_dev_oos=False,
            ds_parallel=args.ds_parallel,
            glm_parallel=args.glm_parallel,
            authorize_live=args.authorize_live_models,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.eval_wave1:
        res = evaluate_train197_cumulative_waves(
            output_root=args.output_root,
            wave1_subdir=w1_sub,
            include_wave2_subdir=None,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.build_wave2:
        res = build_wave2_train197_locked_addonly_materials(
            output_root=args.output_root,
            wide_empty_p0=args.wide_empty_p0,
            workers=args.workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.run_wave2:
        res = run_wave_delta_containers(
            output_root=args.output_root,
            wave_subdir=w2_sub,
            wave_tag=w2_sub,
            allow_dev_oos=False,
            ds_parallel=args.ds_parallel,
            glm_parallel=args.glm_parallel,
            authorize_live=args.authorize_live_models,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.eval_wave2:
        res = evaluate_train197_cumulative_waves(
            output_root=args.output_root,
            wave1_subdir=w1_sub,
            include_wave2_subdir=w2_sub,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.build_dev63:
        res = build_wave3_dev63_oos_materials(
            output_root=args.output_root,
            enable_wave2_locked_wake=bool(args.enable_dev63_wave2_wake),
            wide_empty_p0=args.wide_empty_p0,
            workers=args.workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.run_dev63:
        res = run_wave_delta_containers(
            output_root=args.output_root,
            wave_subdir="wave3_dev63_oos",
            wave_tag="wave3_dev63_oos",
            allow_dev_oos=True,
            ds_parallel=args.ds_parallel,
            glm_parallel=args.glm_parallel,
            authorize_live=args.authorize_live_models,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.eval_dev63:
        res = evaluate_wave3_dev63_oos(output_root=args.output_root)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
