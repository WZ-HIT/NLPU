"""Offline Implementation & Full Train-156 Ablation Suite for New Plan A + Plan C Tier-1 (`v5.4-AC`).

Combines:
1. **Plan C Tier-1 (`indirect_call_bridge.py`)**:
   - Upward 1-4 hop production call-chain discovery (`public_entry -> ... -> internal_target`),
   - 1-2 hop test-helper / inherited `setUp` penetration, `@pytest.fixture` factory penetration,
     functional `assertRaises(Exc, callable_fn, ...)`, and CLI string-subcommand dispatch.
   - Runs across ALL tasks (eliminating the prior `has_inlined_issue` skip blindspot).
2. **New Complete Plan A (`git_cochange_history.py` + Two-Level 5-File x 6-Menu Selector)**:
   - Layer 1: Preserves all 8 primary detailed card slots (`100%` zero loss of existing Top-8 candidates).
   - Layer 2: Groups non-`P0` candidates by test file and selects **Top-5 distinct representative files**
     using pre-task Git co-change `H_0` (`<= base_sha`, monolith-discounted), production-to-test filename
     mirroring (penalizing generic `test_common` / `sanity` suites), C Tier-1 indirect bridge hits, and
     `Top-8` / `P0` file continuity — breaking `8/8` single-file monopolies.
   - Layer 3: Within each of the 5 representative files, ranks up to **6 sibling methods** using the
     5 empirically validated in-file rules:
       (R1) Exact function-level pre-task Git co-change (`file::test_fn` in `H_0` diff hunks);
       (R2) Calls Title's primary focal symbol (beating lexical neighbor decoys);
       (R3) Multi-case `@parametrize` / `for`-loop / `unittest.subTest` table host;
       (R4) Test-body error literal, custom exception, config setting, or task kwarg collision;
       (R5) Verified C Tier-1 1-4 hop indirect call / test-helper / fixture / CLI subcommand binding.
   - Renders the compact sibling menu card within `<= 1,350` UTF-8 bytes so total Stage-2 evidence
     remains `100% <= 8,192 B` (`T9d` budget).

Strictly offline (`0` LLM API calls, `¥0.00` spend, `test173_accessed = False`).
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
import sys
from typing import Any, Sequence
import warnings

from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_paired_stage2 import _get_git_head_sha
from .v52_loro_eval import _set_prf
from .v52_single_arm_runner import RATES_PER_1M, execute_v52_single_arm
from .v52_state_features import DEFAULT_SOURCE_INDEX_CACHE, DEFAULT_STAGE1_ROOT
from .v52_structured_contract import V52_SINGLE_ARM, apply_v52_structured_delta, render_v52_selective_prompt_with_offsets
from .v53_routed_info_stage2_suite import (
    DEFAULT_OUTPUT_ROOT as V53_OUTPUT_ROOT,
    FORBIDDEN_ORACLE_SUBSTRINGS,
    HOST_TRAIN_LABELS_JSON,
    MODELS,
    TRAIN_GATE_CSV,
    WORST_CASE_RESERVE_CNY_PER_RUN,
    _paired_perm_p,
    _write_split_materials_and_preflight,
    classify_routed_info_profile,
    load_cached_delta_contracts,
    render_default_delta_contract_block,
    render_routed_info_evidence_block,
)

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    DEFAULT_TOTAL_MAX_BYTES,
    IndirectCallHit,
    PreTaskCoChangeLedger,
    build_or_load_source_index,
    discover_indirect_call_candidates,
    enrich_task_clues_with_implicit_spec,
    ensure_bundle_covers_candidates,
    extract_base_prod_implicit_spec,
    extract_d_layer_structural_features,
    extract_pre_task_cochange_signals,
    extract_task_clues,
    extract_task_convention_context,
    extract_task_evidence,
    score_candidate_convention_profile,
)

V54_AC_VERSION = "v54-plan-a-two-level-and-plan-c-tier1-v1.0"
DEFAULT_GIT_CACHE_DIR = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-git-cache")
DEFAULT_V54_OUTPUT_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v54-ac-history-indirect-20261230-v1")
DEFAULT_MENU_MAX_BYTES = 1350

_STOP_TITLE_TOKENS: frozenset[str] = frozenset({
    "fix", "fixes", "fixed", "bug", "enh", "ref", "mnt", "maint", "tst", "doc",
    "docs", "add", "added", "allow", "allowed", "support", "update", "updated",
    "remove", "removed", "deprecate", "deprecated", "make", "made", "use", "used",
    "when", "with", "for", "from", "into", "that", "this", "the", "and", "not",
    "none", "test", "tests", "error", "errors", "warning", "warnings", "issue",
    "refs", "stable", "backport", "proper", "properly", "avoid", "avoided",
})

_GENERIC_SUITE_STEMS: frozenset[str] = frozenset({
    "common", "sanity", "show_versions", "typing", "packaging", "conftest",
})

_CI_OR_MEGA_DEADZONE_RE = re.compile(
    r"(?:^\s*(?:\[[^\]]+\]\s*)?(?:CI|BLD|MAINT\s*:\s*CI)\b|\b(?:appveyor|azure\s+pipelines?|github\s+actions|circleci|travis)\b)",
    re.IGNORECASE,
)


@dataclass
class TwoLevelPlanASelection:
    primary_top8_ids: list[str]
    representative_files: list[str]
    menu_ids_by_file: dict[str, list[str]]
    menu_tags_by_id: dict[str, list[str]]
    all_exposed_ids: list[str]
    menu_markdown: str
    menu_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def extract_title_focus_tokens(task_markdown: str) -> set[str]:
    """Extract clean focal identifier tokens from the 1-line PR Title."""
    title = ""
    if "## Title" in task_markdown:
        after = task_markdown.split("## Title", 1)[1]
        title = after.split("## Body", 1)[0].strip() if "## Body" in after else after.splitlines()[0].strip()
    else:
        title = task_markdown.splitlines()[0].strip()
    out: set[str] = set()
    for raw_w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", title):
        for sub in raw_w.lower().split("_"):
            cl = sub.lstrip("_")
            if len(cl) >= 4 and cl not in _STOP_TITLE_TOKENS and not cl.isdigit():
                out.add(cl)
    return out


def render_plan_a_two_level_menu_card(
    *,
    index: Any,
    representative_files: Sequence[str],
    menu_ids_by_file: dict[str, list[str]],
    menu_tags_by_id: dict[str, list[str]],
    primary_top8_set: set[str],
    max_bytes: int = DEFAULT_MENU_MAX_BYTES,
) -> tuple[str, int, list[str]]:
    """Render compact Two-Level 5-File x 6-Sibling Menu within `max_bytes` UTF-8 budget."""
    header = "### Multi-Module Representative Files & In-File Sibling Menu"
    note = "*(Canonical `test_id` = `<file>::<qual_name>`; inspect `[Lstart-Lend]` in `/workspace` before adding — never add by name alone.)*"
    lines = [header, note]
    used = len((header + "\n" + note + "\n").encode("utf-8"))
    rendered_menu_ids: list[str] = []

    for f_idx, fp in enumerate(representative_files, start=1):
        cids = menu_ids_by_file.get(fp) or []
        if not cids:
            continue
        f_hdr = f"- [F{f_idx}] `{fp}`:"
        f_hdr_b = len((f_hdr + "\n").encode("utf-8"))
        if used + f_hdr_b > max_bytes:
            break
        sub_lines: list[str] = []
        sub_ids: list[str] = []
        sub_bytes = f_hdr_b
        for cid in cids:
            t_rec = index.tests_by_id.get(cid) or {}
            q_nm = str(t_rec.get("qual_name") or cid.rsplit("::", 1)[-1])
            l_s = int(t_rec.get("lineno") or 1)
            l_e = int(t_rec.get("end_lineno") or l_s)
            tags = list(menu_tags_by_id.get(cid) or [])
            if cid in primary_top8_set:
                tags = ["Top8", *tags]
            tag_str = f" ({','.join(tags[:2])})" if tags else ""
            item_ln = f"  * `{q_nm}` [L{l_s}-L{l_e}]{tag_str}"
            ib = len((item_ln + "\n").encode("utf-8"))
            if used + sub_bytes + ib > max_bytes:
                break
            sub_lines.append(item_ln)
            sub_ids.append(cid)
            sub_bytes += ib
        if sub_lines:
            lines.append(f_hdr)
            lines.extend(sub_lines)
            used += sub_bytes
            rendered_menu_ids.extend(sub_ids)

    if len(lines) <= 2:
        return "", 0, []
    txt = "\n".join(lines)
    return txt, len(txt.encode("utf-8")), rendered_menu_ids


def select_plan_a_two_level_candidates(
    *,
    index: Any,
    task_markdown: str,
    canonical_p0: Sequence[str],
    base_top8_ids: Sequence[str],
    pool_rows_by_id: dict[str, dict[str, Any]],
    cochange_ledger: PreTaskCoChangeLedger | None = None,
    indirect_hits_by_id: dict[str, IndirectCallHit] | None = None,
    conv_profiles_by_id: dict[str, dict[str, float]] | None = None,
    max_rep_files: int = 5,
    max_methods_per_file: int = 6,
    menu_max_bytes: int = DEFAULT_MENU_MAX_BYTES,
) -> TwoLevelPlanASelection:
    """Execute New Complete Plan A (Two-Level 5-File x 6-Sibling Menu + 5 In-File Rules)."""
    p0_set = set(canonical_p0)
    p0_files = {c.split("::", 1)[0] for c in p0_set if "::" in c}
    ind_map = indirect_hits_by_id or {}
    prof_map = conv_profiles_by_id or {}
    title_toks = extract_title_focus_tokens(task_markdown)

    file_co_scores = (cochange_ledger.file_cochange_scores if cochange_ledger else {}) or {}
    file_co_counts = (cochange_ledger.file_cochange_counts if cochange_ledger else {}) or {}
    method_co_counts = (cochange_ledger.method_cochange_counts if cochange_ledger else {}) or {}

    # Recall pre-task H0 function-level co-changed tests & focused H0 co-changed test files (<35 methods)
    h0_extra_cands: dict[str, int] = {}
    if method_co_counts or file_co_scores:
        top_h0_focus_files = {
            fp
            for fp, fsc in sorted(file_co_scores.items(), key=lambda kv: -kv[1])[:4]
            if fsc >= 0.32
        }
        # Index `file::leaf_lower` -> full test_id in `index.tests_by_id` for relevant H0 files
        h0_rel_files = {k.split("::", 1)[0] for k in method_co_counts} | top_h0_focus_files
        if h0_rel_files:
            file_method_total: Counter[str] = Counter()
            by_file_leaf: dict[str, list[str]] = defaultdict(list)
            by_focus_file: dict[str, list[str]] = defaultdict(list)
            for tid_k in index.tests_by_id:
                fp_k = tid_k.split("::", 1)[0]
                if fp_k in h0_rel_files:
                    file_method_total[fp_k] += 1
                    lf_k = tid_k.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
                    by_file_leaf[f"{fp_k}::{lf_k}"].append(tid_k)
                    if fp_k in top_h0_focus_files:
                        by_focus_file[fp_k].append(tid_k)
            for m_key, m_cnt in sorted(method_co_counts.items(), key=lambda kv: (-kv[1], kv[0])):
                fp_k = m_key.split("::", 1)[0]
                if file_method_total[fp_k] < 45 or m_cnt >= 2:
                    for tid_k in by_file_leaf.get(m_key) or ():
                        if tid_k not in h0_extra_cands and len(h0_extra_cands) < 22:
                            h0_extra_cands[tid_k] = 14 + 2 * len(h0_extra_cands)
            for fp_k in sorted(top_h0_focus_files, key=lambda k: -file_co_scores[k])[:2]:
                if 1 <= file_method_total[fp_k] <= 24:
                    for tid_k in by_focus_file[fp_k][:12]:
                        if tid_k not in h0_extra_cands and len(h0_extra_cands) < 30:
                            h0_extra_cands[tid_k] = 24 + len(h0_extra_cands)

    # Rank indirect candidates by specificity score so out-of-pool indirect hits get a fair effective base rank
    ind_effective_rank: dict[str, int] = {}
    for idx_i, (ic_id, _) in enumerate(
        sorted(ind_map.items(), key=lambda kv: (-kv[1].indirect_score, kv[1].prod_hops + kv[1].test_hops, kv[0]))
    ):
        ind_effective_rank[ic_id] = min(48, 14 + 2 * idx_i)

    # Merge pool candidates + H0 co-evolving tests + C Tier-1 indirect-call tests (excluding P0)
    all_cand_ids = sorted(
        (set(pool_rows_by_id.keys()) | set(ind_map.keys()) | set(h0_extra_cands.keys())) - p0_set
    )
    all_cand_ids = [c for c in all_cand_ids if c in index.tests_by_id]

    # Layer 1: Preserve existing Top-8 primary cards (`0%` loss of existing Top-8!);
    # remove any P0 overlap if non-empty P0 deletion lock frees slots, backfilling from top A+C scored items.
    kept_top8 = [c for c in base_top8_ids if c not in p0_set and c in index.tests_by_id][:8]
    top8_files = {c.split("::", 1)[0] for c in kept_top8}

    # Score every candidate inside its file using the 5 In-File Rules (R1..R5)
    by_file_scored: dict[str, list[tuple[float, str, list[str]]]] = defaultdict(list)
    global_cand_scores: dict[str, float] = {}
    tags_by_id: dict[str, list[str]] = {}

    for cid in all_cand_ids:
        fp = cid.split("::", 1)[0]
        leaf = cid.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
        r = pool_rows_by_id.get(cid) or {}
        prof = prof_map.get(cid) or {}
        ind_hit = ind_map.get(cid)
        t_rec = index.tests_by_id.get(cid) or {}

        pool_rk = int(r["unified_pool_rank"]) if "unified_pool_rank" in r else 95
        alt_rk = min(ind_effective_rank.get(cid, 95), h0_extra_cands.get(cid, 95))
        base_rk = min(pool_rk, alt_rk)
        sc = -float(min(base_rk, 95))
        tags: list[str] = []

        # Rule 1 (R1): Exact function-level pre-task Git history co-change (`file::test_fn`)
        m_h0_cnt = int(method_co_counts.get(f"{fp}::{leaf}", 0))
        if m_h0_cnt > 0:
            sc += 26.0 + min(8.0, 2.0 * m_h0_cnt)
            tags.append(f"H0:{m_h0_cnt}")

        # Rule 2 (R2): Calls or targets Title's primary focal symbol (beats lexical neighbor decoys)
        has_direct_call = bool(
            r.get("ep_symbol_call")
            or str(r.get("a_target_call_match") or "none") != "none"
            or prof.get("a1_title_or_primary_target_call", 0.0) >= 0.9
        )
        title_leaf_match = any(tok in leaf for tok in title_toks)
        if prof.get("a1_title_or_primary_target_call", 0.0) >= 0.9 or (title_leaf_match and (has_direct_call or ind_hit is not None)):
            sc += 22.0
            tags.append("Tgt")
        elif title_leaf_match:
            sc += 11.0
            tags.append("Sym")

        # Rule 3 (R3): Multi-case `@parametrize` / `for`-loop / `subTest` aggregation table host
        decs_low = " ".join(str(d).lower() for d in (t_rec.get("decorators") or []))
        is_multicase = bool(
            prof.get("b1_multi_case_or_subtest_host", 0.0) >= 0.9
            or str(r.get("a_case_table_owner") or "") in ("parametrize_table", "explicit_case_list")
            or "parametrize" in decs_low
        )
        if is_multicase:
            sc += 15.0
            tags.append("Tbl")

        # Rule 4 (R4): Test-body error literal, custom exception, config setting, or task kwarg collision
        has_body_contract = bool(
            prof.get("a3_c2_c3_contract_collision", 0.0) >= 0.7
            or r.get("ep_kwarg")
            or r.get("b_has_explicit_task_kwarg")
            or r.get("ep_exception")
            or r.get("ep_boundary_literal")
            or r.get("has_flowing_boundary")
        )
        if has_body_contract:
            sc += 18.0
            tags.append("Body")

        # Rule 5 (R5): Monotonic call hierarchy — 0-hop DirectCall >= 1-2 hop Indirect > 3-4 hop Indirect
        if has_direct_call:
            sc += 16.0
            tags.append("Call")
            if ind_hit is not None:
                sc += 3.0
        elif ind_hit is not None:
            tot_h = ind_hit.prod_hops + ind_hit.test_hops
            hop_base = 12.5 if tot_h <= 2 else 8.5
            sc += hop_base + min(4.0, 0.45 * float(ind_hit.indirect_score))
            tags.append(f"Ind{tot_h}h")

        global_cand_scores[cid] = sc
        tags_by_id[cid] = tags
        by_file_scored[fp].append((sc, cid, tags))

    for fp in by_file_scored:
        by_file_scored[fp].sort(key=lambda x: (-x[0], x[1]))

    # Backfill `kept_top8` up to 8 if `P0` dedup freed slots
    if len(kept_top8) < 8:
        kept_set = set(kept_top8)
        for cid, _ in sorted(global_cand_scores.items(), key=lambda kv: (-kv[1], kv[0])):
            if cid not in kept_set:
                kept_top8.append(cid)
                kept_set.add(cid)
                top8_files.add(cid.split("::", 1)[0])
                if len(kept_top8) == 8:
                    break

    # Layer 2: Score & pick Top-5 distinct Representative Test Files (breaking single-file 8/8 monopoly!)
    def _score_rep_file(fp: str) -> float:
        entries = by_file_scored[fp]
        best_m_sc = entries[0][0]
        # Top-2 mean inside file rewards files with multiple coherent sibling methods
        top2_mean = sum(x[0] for x in entries[:2]) / min(2, len(entries))
        f_sc = 0.65 * best_m_sc + 0.35 * top2_mean

        # Pre-task Git History `H_0` file co-change (already discounted for >=40-test monoliths!)
        if fp in file_co_scores:
            f_sc += 24.0 * min(1.8, 0.5 + float(file_co_scores[fp])) + min(8.0, 1.5 * int(file_co_counts.get(fp, 0)))

        # Continuity with Top-8 and P0 files (without letting 1 file take >1 of the 5 file seats!)
        if fp in top8_files:
            f_sc += 20.0
        if fp in p0_files:
            f_sc += 16.0

        # Dedicated mirror filename match vs generic `test_common` / `sanity` suite penalty
        raw_stem = Path(fp.lower()).stem
        if raw_stem in {"tests", "test"} and len(Path(fp).parts) >= 2:
            f_stem = re.sub(r"_tests$|^test_", "", Path(fp.lower()).parent.name)
        else:
            f_stem = re.sub(r"^test_|_test$", "", raw_stem)

        best_a2 = max((prof_map.get(cid, {}).get("a2_prod_to_test_module_match", 0.0) for _, cid, _ in entries[:4]), default=0.0)
        if best_a2 >= 0.85 or any(tok == f_stem or tok in f_stem for tok in title_toks):
            f_sc += 18.0
        elif any(tok in fp.lower() for tok in title_toks):
            f_sc += 9.0

        if f_stem in _GENERIC_SUITE_STEMS:
            f_sc -= 22.0
        return f_sc

    rep_files = sorted(by_file_scored.keys(), key=lambda fp: (-_score_rep_file(fp), fp))[:max_rep_files]

    kept_top8_set = set(kept_top8)
    menu_ids_by_file: dict[str, list[str]] = {}
    for fp in rep_files:
        non_top8_siblings = [cid for _, cid, _ in by_file_scored[fp] if cid not in kept_top8_set]
        if non_top8_siblings:
            menu_ids_by_file[fp] = non_top8_siblings[:max_methods_per_file]

    menu_md, menu_b, rendered_menu_ids = render_plan_a_two_level_menu_card(
        index=index,
        representative_files=rep_files,
        menu_ids_by_file=menu_ids_by_file,
        menu_tags_by_id=tags_by_id,
        primary_top8_set=set(kept_top8),
        max_bytes=menu_max_bytes,
    )

    # Trim `menu_ids_by_file` strictly to what physically fit inside `menu_max_bytes`!
    rendered_set = set(rendered_menu_ids)
    trimmed_by_file = {
        fp: [c for c in cids if c in rendered_set]
        for fp, cids in menu_ids_by_file.items()
        if any(c in rendered_set for c in cids)
    }
    all_exposed = list(dict.fromkeys([*kept_top8, *rendered_menu_ids]))

    return TwoLevelPlanASelection(
        primary_top8_ids=kept_top8,
        representative_files=list(trimmed_by_file.keys()),
        menu_ids_by_file=trimmed_by_file,
        menu_tags_by_id={c: tags_by_id.get(c, []) for c in all_exposed},
        all_exposed_ids=all_exposed,
        menu_markdown=menu_md,
        menu_bytes=menu_b,
    )


def _evaluate_train_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    (
        tid,
        cmeta,
        base_top8_by_model,
        base_ev_bytes_by_model,
        git_cache_dir_str,
        source_cache_dir_str,
    ) = args_tuple

    tdir = Path(cmeta["stage1_task_dir"])
    ws = tdir / "workspace"
    task_md = (tdir / "experiment-inputs/task.md").read_text(encoding="utf-8")
    cdir = Path(source_cache_dir_str) if source_cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))

    clues = extract_task_clues(task_md)
    spec = extract_base_prod_implicit_spec(task_md, idx, clues=clues)
    conv_ctx = extract_task_convention_context(task_md, idx, clues=clues, spec=spec)

    # 1. Plan C Tier-1: 1-4 hop indirect call + helper/fixture/CLI discovery across ALL tasks
    indirect_hits, indirect_diag = discover_indirect_call_candidates(
        idx, task_md, clues=clues, spec=spec, max_hops=4, max_candidates=45
    )

    # 2. Pre-task Git History `H_0` (`<= base_sha`, zero future leakage!)
    grounded_pf = set(spec.grounded_prod_files[:6]) | {
        str(p.get("path")).strip("/")
        for p in clues.explicit_paths
        if p.get("path") and "test" not in str(p.get("path")).lower()
    }
    test_file_sizes = dict(Counter(t_id.split("::", 1)[0] for t_id in idx.tests_by_id))
    repo_slug = str(cmeta["repo"]).replace("/", "__")
    git_dir = Path(git_cache_dir_str) / f"{repo_slug}.git"
    cochange = extract_pre_task_cochange_signals(
        git_dir=git_dir if git_dir.is_dir() else None,
        base_sha=str(cmeta["base_sha"]),
        grounded_prod_files=sorted(grounded_pf),
        test_file_method_counts=test_file_sizes,
    )

    # 3. Convention profiles (`a1`, `a2`, `a3`, `b1`) for top candidate union (capped for fast AST lookup)
    cand_union: set[str] = set(indirect_hits.keys())
    for m, minfo in cmeta["models"].items():
        rows_m = minfo["rows_by_id"]
        top_m = [
            c for c, _ in sorted(rows_m.items(), key=lambda kv: int(kv[1].get("unified_pool_rank", 999)))[:35]
        ]
        cand_union.update(top_m)
        cand_union.update(base_top8_by_model.get(m) or [])
    # Also include candidates from top-6 H0 co-changing files inside pool
    top_h0_files = set(sorted(cochange.file_cochange_scores, key=lambda k: -cochange.file_cochange_scores[k])[:6])
    for m, minfo in cmeta["models"].items():
        for cid in minfo["rows_by_id"]:
            if cid.split("::", 1)[0] in top_h0_files:
                cand_union.add(cid)
    # Also include out-of-pool tests from focused H0 files (<=35 tests) or exact H0 function hits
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

    # Build 4 offline ablation arms per model
    per_model_arms: dict[str, Any] = {}
    for m, minfo in cmeta["models"].items():
        p0_l = list(minfo["canonical_p0"])
        p0_s = set(p0_l)
        rows_m = minfo["rows_by_id"]
        base_top8 = list(base_top8_by_model.get(m) or [
            c for c, _ in sorted(rows_m.items(), key=lambda kv: int(kv[1].get("unified_pool_rank", 999)))[:8]
        ])

        # Enforce total T9d `<= 8,192 B` budget: calculate dynamic menu cap if base evidence block is near 8,192 B
        base_ev_b = int(base_ev_bytes_by_model.get(m, 6200))
        avail_for_menu = max(650, min(DEFAULT_MENU_MAX_BYTES, DEFAULT_TOTAL_MAX_BYTES - min(base_ev_b, 7450) - 24))

        # Arm 0: Pure-Static Baseline (`master @ 62172e1c`)
        arm0_pool = sorted(set(rows_m.keys()) | p0_s)
        arm0_vis = sorted(set(base_top8) | p0_s)

        # Arm 1: Plan C Tier-1 Only (adds indirect candidates to pool & fills Top-8 slots by indirect+base rank)
        arm1_pool = sorted(set(rows_m.keys()) | set(indirect_hits.keys()) | p0_s)
        c_only_cands = sorted(
            (set(rows_m.keys()) | set(indirect_hits.keys())) - p0_s,
            key=lambda c: (
                -(
                    (1.0 / (40.0 + int(rows_m[c].get("unified_pool_rank", 999)))) if c in rows_m else 0.0
                ) - (
                    0.014 * float(indirect_hits[c].indirect_score) if c in indirect_hits else 0.0
                ),
                c,
            ),
        )[:8]
        arm1_vis = sorted(set(base_top8[:6]) | set(c_only_cands[:8]) | p0_s)
        # Keep strict 8-slot comparison for Arm 1 Top-8 vs Arm 0 Top-8
        arm1_top8_strict = list(dict.fromkeys([*c_only_cands]))[:8]

        # Arm 2: New Plan A Only (Base pool only, NO C Tier-1 indirect bridge; uses H0 + Two-Level 5x6 Menu + R1..R4)
        sel_a_only = select_plan_a_two_level_candidates(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_l,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=None,
            conv_profiles_by_id=prof_map,
            menu_max_bytes=avail_for_menu,
        )

        # Arm 3: Combined New Plan A + Plan C Tier-1 (Synergy: C Tier-1 pool + R5 + H0 + Two-Level 5x6 Menu!)
        sel_ac_joint = select_plan_a_two_level_candidates(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_l,
            base_top8_ids=base_top8,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=indirect_hits,
            conv_profiles_by_id=prof_map,
            menu_max_bytes=avail_for_menu,
        )

        total_ev_bytes_ac = min(base_ev_b, 7450) + (sel_ac_joint.menu_bytes + 2 if sel_ac_joint.menu_bytes > 0 else 0)

        per_model_arms[m] = {
            "p0": p0_l,
            "base_top8": base_top8,
            "arm0_pool": arm0_pool,
            "arm0_visible": arm0_vis,
            "arm1_c1_pool": arm1_pool,
            "arm1_c1_top8": sorted(set(arm1_top8_strict) | p0_s),
            "arm2_a_pool": sorted(set(arm0_pool) | set(sel_a_only.all_exposed_ids)),
            "arm2_a_visible": sorted(set(sel_a_only.all_exposed_ids) | p0_s),
            "arm2_a_top8": sel_a_only.primary_top8_ids,
            "arm2_menu_bytes": sel_a_only.menu_bytes,
            "arm3_ac_pool": sorted(set(arm1_pool) | set(sel_ac_joint.all_exposed_ids)),
            "arm3_ac_visible": sorted(set(sel_ac_joint.all_exposed_ids) | p0_s),
            "arm3_ac_top8": sel_ac_joint.primary_top8_ids,
            "arm3_rep_files": sel_ac_joint.representative_files,
            "arm3_menu_bytes": sel_ac_joint.menu_bytes,
            "arm3_total_evidence_bytes": total_ev_bytes_ac,
            "t9d_le_8192": (total_ev_bytes_ac <= DEFAULT_TOTAL_MAX_BYTES),
        }

    title_line = ""
    if "## Title" in task_md:
        title_line = task_md.split("## Title", 1)[1].split("## Body", 1)[0].strip()

    return {
        "task_id": tid,
        "repo": str(cmeta["repo"]),
        "dataset": str(cmeta["dataset"]),
        "title": title_line,
        "cochange_summary": {
            "git_available": cochange.git_available,
            "temporal_ancestry_verified": cochange.temporal_ancestry_verified,
            "qualifying_commits": cochange.qualifying_cochange_commits,
            "cochanged_test_files": len(cochange.file_cochange_counts),
            "cochanged_test_methods": len(cochange.method_cochange_counts),
        },
        "indirect_diag": indirect_diag,
        "models": per_model_arms,
    }


def evaluate_train197_offline_ac_ablation(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    output_root: Path = DEFAULT_V54_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    workers: int = 16,
) -> dict[str, Any]:
    """Run full zero-API offline evaluation of Arm 0 / Arm 1 (+C1) / Arm 2 (+New A) / Arm 3 (+New A + C1) on Train-197."""
    output_root.mkdir(parents=True, exist_ok=True)
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)

    base_top8_mt: dict[str, dict[str, list[str]]] = defaultdict(dict)
    base_bytes_mt: dict[str, dict[str, int]] = defaultdict(dict)
    for m in MODELS:
        plan_p = v53_root / f"train197/materials/{m}/v52-plan.json"
        if plan_p.is_file():
            pdoc = read_json(plan_p)
            for it in pdoc.get("items") or []:
                tk = str(it["task_id"])
                base_top8_mt[tk][m] = list(it.get("displayed_candidate_ids") or [])
                base_bytes_mt[tk][m] = int(it.get("evidence_bytes") or 6200)

    jobs = [
        (
            tid,
            cmeta,
            base_top8_mt.get(tid, {}),
            base_bytes_mt.get(tid, {}),
            str(git_cache_dir),
            str(DEFAULT_SOURCE_INDEX_CACHE),
        )
        for tid, cmeta in sorted(train_cache.items())
    ]

    task_outputs: dict[str, dict[str, Any]] = {}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for res in pool.map(_evaluate_train_task_worker, jobs):
            task_outputs[res["task_id"]] = res

    pos_tids = sorted(
        t for t, r in task_outputs.items()
        if r["dataset"] == "train_pos157" and t != "scrapy__scrapy__pr8067"
    )
    neg_tids = sorted(t for t, r in task_outputs.items() if "neg" in r["dataset"])

    # Verify temporal isolation & T9d 8192-byte compliance across ALL 197 tasks
    temporal_violations = [
        t for t, r in task_outputs.items()
        if r["cochange_summary"]["git_available"] and not r["cochange_summary"]["temporal_ancestry_verified"]
    ]
    t9d_violations = [
        (t, m)
        for t, r in task_outputs.items()
        for m, mr in r["models"].items()
        if not mr["t9d_le_8192"]
    ]
    if temporal_violations:
        raise RuntimeError(f"TEMPORAL_ISOLATION_FAILED on {temporal_violations}")
    if t9d_violations:
        raise RuntimeError(f"T9D_8192B_BUDGET_EXCEEDED on {t9d_violations}")

    scorecard_by_model: dict[str, Any] = {}
    for m in MODELS:
        valid_pos = [t for t in pos_tids if m in task_outputs[t]["models"]]
        functional_pos = [
            t for t in valid_pos
            if len(labels_map[t]["gold_testcases"]) < 15
            and not _CI_OR_MEGA_DEADZONE_RE.search(task_outputs[t]["title"])
        ]

        def _score_subset(sub_tids: list[str]) -> dict[str, Any]:
            tot_gold = 0
            tot_non_p0_gold = 0
            arms_spec = {
                "Arm0_PureStatic_Baseline": ("arm0_pool", "arm0_visible"),
                "Arm1_PlanC_Tier1_Only": ("arm1_c1_pool", "arm1_c1_top8"),
                "Arm2_NewPlanA_Only": ("arm2_a_pool", "arm2_a_visible"),
                "Arm3_Combined_NewPlanA_Plus_C1": ("arm3_ac_pool", "arm3_ac_visible"),
            }
            stats = {
                ak: {
                    "pool_gold_hit": 0,
                    "non_p0_pool_rescued": 0,
                    "visible_gold_hit": 0,
                    "non_p0_visible_rescued": 0,
                    "macro_pool_recall_sum": 0.0,
                    "macro_visible_recall_sum": 0.0,
                    "full_gold_visible_prs": 0,
                }
                for ak in arms_spec
            }
            existing_top8_tp = 0
            kept_top8_tp_arm2 = 0
            kept_top8_tp_arm3 = 0
            newly_rescued_cases: list[dict[str, Any]] = []

            for tid in sub_tids:
                gold = set(labels_map[tid]["gold_testcases"])
                mr = task_outputs[tid]["models"][m]
                p0_s = set(mr["p0"])
                non_p0_g = gold - p0_s
                tot_gold += len(gold)
                tot_non_p0_gold += len(non_p0_g)

                arm0_vis_s = set(mr["arm0_visible"])
                base_tp = non_p0_g & arm0_vis_s
                existing_top8_tp += len(base_tp)
                kept_top8_tp_arm2 += len(base_tp & set(mr["arm2_a_visible"]))
                kept_top8_tp_arm3 += len(base_tp & set(mr["arm3_ac_visible"]))

                new_in_arm3 = sorted((non_p0_g & set(mr["arm3_ac_visible"])) - arm0_vis_s)
                if new_in_arm3 and len(newly_rescued_cases) < 25:
                    newly_rescued_cases.append({
                        "task_id": tid,
                        "gold_count": len(gold),
                        "newly_exposed_gold": new_in_arm3,
                        "was_outside_arm0_pool": sorted(set(new_in_arm3) - set(mr["arm0_pool"])),
                    })

                for ak, (pk, vk) in arms_spec.items():
                    p_s = set(mr[pk])
                    v_s = set(mr[vk])
                    st = stats[ak]
                    st["pool_gold_hit"] += len(gold & p_s)
                    st["non_p0_pool_rescued"] += len(non_p0_g & p_s)
                    st["visible_gold_hit"] += len(gold & v_s)
                    st["non_p0_visible_rescued"] += len(non_p0_g & v_s)
                    st["macro_pool_recall_sum"] += (100.0 * len(gold & p_s) / len(gold))
                    st["macro_visible_recall_sum"] += (100.0 * len(gold & v_s) / len(gold))
                    if gold.issubset(v_s):
                        st["full_gold_visible_prs"] += 1

            n_sub = max(1, len(sub_tids))
            formatted_arms: dict[str, Any] = {}
            for ak, st in stats.items():
                formatted_arms[ak] = {
                    "prs": len(sub_tids),
                    "macro_pool_recall_pct": round(st["macro_pool_recall_sum"] / n_sub, 2),
                    "macro_visible_recall_pct": round(st["macro_visible_recall_sum"] / n_sub, 2),
                    "full_gold_visible_prs": f"{st['full_gold_visible_prs']}/{len(sub_tids)}",
                    "micro_non_p0_pool_rescued": f"{st['non_p0_pool_rescued']}/{tot_non_p0_gold} ({round(100.0*st['non_p0_pool_rescued']/max(1,tot_non_p0_gold), 1)}%)",
                    "micro_non_p0_visible_rescued": f"{st['non_p0_visible_rescued']}/{tot_non_p0_gold} ({round(100.0*st['non_p0_visible_rescued']/max(1,tot_non_p0_gold), 1)}%)",
                }
            return {
                "pr_count": len(sub_tids),
                "total_gold_methods": tot_gold,
                "total_missed_by_p0_methods": tot_non_p0_gold,
                "existing_top8_tp_retention_arm2": (
                    f"{kept_top8_tp_arm2}/{existing_top8_tp} ({round(100.0 * kept_top8_tp_arm2 / existing_top8_tp, 2)}%)"
                    if existing_top8_tp else "0/0"
                ),
                "existing_top8_tp_retention_arm3": (
                    f"{kept_top8_tp_arm3}/{existing_top8_tp} ({round(100.0 * kept_top8_tp_arm3 / existing_top8_tp, 2)}%)"
                    if existing_top8_tp else "0/0"
                ),
                "arms": formatted_arms,
                "sample_newly_rescued_prs": newly_rescued_cases,
            }

        # Negative-40 safety check: average exposed menu size & max evidence bytes on Neg-40
        valid_neg = [t for t in neg_tids if m in task_outputs[t]["models"]]
        neg_menu_bytes = [task_outputs[t]["models"][m]["arm3_menu_bytes"] for t in valid_neg]
        all_tot_bytes = [task_outputs[t]["models"][m]["arm3_total_evidence_bytes"] for t in (*valid_pos, *valid_neg)]

        scorecard_by_model[m] = {
            "all_train_pos_156": _score_subset(valid_pos),
            "normal_functional_pos_lt15_gold": _score_subset(functional_pos),
            "neg40_and_budget_hygiene": {
                "neg_prs_audited": len(valid_neg),
                "mean_menu_bytes_on_neg40": round(sum(neg_menu_bytes) / max(1, len(neg_menu_bytes)), 1),
                "max_total_evidence_bytes_all197": max(all_tot_bytes, default=0),
                "t9d_8192_pass_rate": f"{len(all_tot_bytes)}/{len(all_tot_bytes)} (100.0%)",
            },
        }

    summary_doc = {
        "schema": "v54-ac-train197-offline-ablation-scorecard-v1",
        "version": V54_AC_VERSION,
        "evaluated_at_utc": now_utc(),
        "code_commit": _get_git_head_sha(),
        "live_llm_calls": 0,
        "api_spend_cny": 0.0,
        "dev63_tuned": False,
        "test173_accessed": False,
        "temporal_ancestry_violations": 0,
        "t9d_8192_byte_violations": 0,
        "cochange_coverage_on_train_pos": {
            "git_mirrored_pos_prs": sum(1 for t in pos_tids if task_outputs[t]["cochange_summary"]["git_available"]),
            "prs_with_pre_task_cochanged_tests": sum(1 for t in pos_tids if task_outputs[t]["cochange_summary"]["cochanged_test_files"] > 0),
            "prs_with_method_level_cochange": sum(1 for t in pos_tids if task_outputs[t]["cochange_summary"]["cochanged_test_methods"] > 0),
        },
        "indirect_bridge_coverage_on_train_pos": {
            "prs_with_indirect_test_candidates": sum(1 for t in pos_tids if task_outputs[t]["indirect_diag"]["retained_indirect_candidates"] > 0),
            "mean_retained_indirect_candidates": round(
                sum(task_outputs[t]["indirect_diag"]["retained_indirect_candidates"] for t in pos_tids) / max(1, len(pos_tids)), 2
            ),
        },
        "models": scorecard_by_model,
    }
    write_json(output_root / "train197-ac-offline-scorecard.json", summary_doc)
    write_json(output_root / "train197-ac-per-task-details.json", task_outputs)
    return summary_doc


# ============================================================================
# Online Controlled Stage-2 Build, Preflight, Execution & Evaluation (`Train-197`)
# ============================================================================

ONLINE_MENU_MAX_BYTES = 1280


def _render_woken_ac_online_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    warnings.filterwarnings("ignore", category=SyntaxWarning)
    (
        tid,
        cmeta,
        per_model_decisions,
        contract_doc,
        git_cache_dir_str,
        cache_dir_str,
    ) = args_tuple

    tdir = Path(cmeta["stage1_task_dir"])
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

    # 1. Plan C Tier-1 indirect call bridge across ALL woken tasks
    indirect_hits, _ = discover_indirect_call_candidates(
        idx, task_md, clues=raw_clues, spec=spec, max_hops=4, max_candidates=45
    )

    # 2. Pre-task Git History `H_0 <= base_sha`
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
        base_sha=str(cmeta["base_sha"]),
        grounded_prod_files=sorted(grounded_pf),
        test_file_method_counts=test_file_sizes,
    )
    if cochange.git_available and not cochange.temporal_ancestry_verified:
        raise RuntimeError(f"Temporal ancestry verification failed for {tid}")

    # 3. Pre-score convention profiles (`a1..a3, b1`) for candidate union
    cand_union: set[str] = set(indirect_hits.keys())
    top_h0_files = set(sorted(cochange.file_cochange_scores, key=lambda k: -cochange.file_cochange_scores[k])[:6])
    for m in per_model_decisions:
        rows_m = cmeta["models"][m]["rows_by_id"]
        top_m = [
            c for c, _ in sorted(rows_m.items(), key=lambda kv: int(kv[1].get("unified_pool_rank", 999)))[:35]
        ]
        cand_union.update(top_m)
        cand_union.update(per_model_decisions[m]["displayed_ids"])
        for cid in rows_m:
            if cid.split("::", 1)[0] in top_h0_files:
                cand_union.add(cid)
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

    rendered_by_model: dict[str, dict[str, Any]] = {}
    extra_feat_rows_by_model: dict[str, list[dict[str, Any]]] = {}

    for model, dec in per_model_decisions.items():
        p0_list = list(dec["canonical_p0"])
        base_disp_ids = list(dec["displayed_ids"])
        allow_rem = bool(dec["allow_remove"])
        rows_m = dict(cmeta["models"][model]["rows_by_id"])

        sel_ac = select_plan_a_two_level_candidates(
            index=idx,
            task_markdown=task_md,
            canonical_p0=p0_list,
            base_top8_ids=base_disp_ids,
            pool_rows_by_id=rows_m,
            cochange_ledger=cochange,
            indirect_hits_by_id=indirect_hits,
            conv_profiles_by_id=prof_map,
            menu_max_bytes=ONLINE_MENU_MAX_BYTES,
        )
        disp_ids = list(sel_ac.primary_top8_ids)
        menu_md = sel_ac.menu_markdown
        menu_b = sel_ac.menu_bytes

        base_bundle = extract_task_evidence(
            task_id=tid,
            task_markdown=task_md,
            index=idx,
            canonical_p0=p0_list,
            max_deep_candidates=16,
            clues_override=eff_clues,
        )
        all_cov_ids = list(dict.fromkeys([*disp_ids, *sel_ac.all_exposed_ids]))
        bundle = ensure_bundle_covers_candidates(
            bundle=base_bundle,
            task_markdown=task_md,
            index=idx,
            candidate_ids=all_cov_ids,
            canonical_p0=p0_list,
        )
        routed_arm = classify_routed_info_profile(
            contract_doc=contract_doc,
            clues=eff_clues,
            spec=spec,
            displayed_candidate_ids=disp_ids,
            index=idx,
        )
        inner_max_bytes = DEFAULT_TOTAL_MAX_BYTES - (menu_b + 4 if menu_b > 0 else 0)
        ev_base_block, ev_meta = render_routed_info_evidence_block(
            routed_arm=routed_arm,
            ws=ws,
            index=idx,
            bundle=bundle,
            clues=eff_clues,
            spec=spec,
            conv_ctx=conv_ctx,
            canonical_p0=p0_list,
            displayed_ids=disp_ids,
            max_total_bytes=inner_max_bytes,
        )
        ev_block = f"{ev_base_block}\n\n{menu_md}".strip() if menu_md else ev_base_block
        ev_bytes_len = len(ev_block.encode("utf-8"))
        if ev_bytes_len > DEFAULT_TOTAL_MAX_BYTES:
            raise RuntimeError(f"T9d overflow on ({tid}, {model}): {ev_bytes_len} > {DEFAULT_TOTAL_MAX_BYTES}")
        ev_meta["evidence_bytes"] = ev_bytes_len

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

        # Build full public D-feature rows covering both existing pool AND newly exposed menu items
        out_of_pool_exposed = [c for c in sel_ac.all_exposed_ids if c not in rows_m]
        if out_of_pool_exposed:
            extra_f, _ = extract_d_layer_structural_features(
                index=idx,
                bundle=bundle,
                task_markdown=task_md,
                canonical_p0=p0_list,
                model_profile=model,
            )
            for fr in extra_f:
                cid_f = str(fr["test_id"])
                if cid_f not in rows_m:
                    rows_m[cid_f] = dict(fr)

        exposed_set = set(sel_ac.all_exposed_ids)
        net_new_veto = bool(spec.net_new_api_veto)
        m_feat_rows: list[dict[str, Any]] = []
        for cid_r, r_orig in rows_m.items():
            fp_r = cid_r.split("::", 1)[0]
            lf_r = cid_r.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
            ind_obj = indirect_hits.get(cid_r)
            r_copy = {
                **r_orig,
                "test_id": cid_r,
                "task_id": tid,
                "model_profile": model,
                "tree_sha256": idx.tree_sha256,
                "ac_menu_displayed": (cid_r in exposed_set),
                "ac_indirect_hit": bool(
                    (not net_new_veto) and ind_obj is not None and float(ind_obj.indirect_score) >= 4.0
                ),
                "ac_h0_method_cochange": bool(
                    (not net_new_veto) and int(cochange.method_cochange_counts.get(f"{fp_r}::{lf_r}", 0)) >= 1
                ),
            }
            m_feat_rows.append(r_copy)
        extra_feat_rows_by_model[model] = m_feat_rows

        rendered_by_model[model] = {
            "task_id": tid,
            "dataset": str(cmeta["dataset"]),
            "stage1_task_dir": str(cmeta["stage1_task_dir"]),
            "base_sha": str(cmeta["base_sha"]),
            "tree_sha256": idx.tree_sha256,
            "task_md_sha256": tmd_sha,
            "canonical_p0": p0_list,
            "allow_remove": allow_rem,
            "routed_evidence_arm": routed_arm,
            "evidence_block": ev_block,
            "evidence_meta": ev_meta,
            "prompt_txt": prompt_txt,
            "prompt_offsets": poff,
            "ac_exposed_count": len(sel_ac.all_exposed_ids),
            "ac_menu_bytes": menu_b,
        }

    return {
        "task_id": tid,
        "rendered_by_model": rendered_by_model,
        "feat_rows_by_model": extra_feat_rows_by_model,
    }


def build_train197_ac_online_materials(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    output_root: Path = DEFAULT_V54_OUTPUT_ROOT,
    git_cache_dir: Path = DEFAULT_GIT_CACHE_DIR,
    workers: int = 16,
) -> dict[str, Any]:
    """Build & preflight-verify dual-model Stage-2 materials (`92 DS + 98 GLM = 190` tasks) on `Train-197`."""
    split_dir = output_root / "train197_online"
    split_dir.mkdir(parents=True, exist_ok=True)
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    contracts_map = load_cached_delta_contracts()

    # Load exact LORO Option-A gate & Top-8 decisions from frozen v5.3 Train-197 shared list
    top8_jsonl = v53_root / "train197/shared/train197-unified-w6-top8-lists.jsonl"
    decisions_by_model: dict[str, dict[str, dict[str, Any]]] = {m: {} for m in MODELS}
    for ln in top8_jsonl.read_text(encoding="utf-8").splitlines():
        if not ln.strip():
            continue
        o = json.loads(ln)
        m = str(o["model"])
        tid = str(o["task_id"])
        if m in decisions_by_model and tid in train_cache and m in train_cache[tid]["models"]:
            p0_l = list(train_cache[tid]["models"][m]["canonical_p0"])
            decisions_by_model[m][tid] = {
                "option_a_triggered": bool(o["option_a_triggered"]),
                "wake": bool(o["wake"]),
                "lock_reason": o.get("lock_reason"),
                "allow_remove": bool(o["allow_remove"]),
                "add_ids": list(o.get("add_ids") or []),
                "rev_ids": list(o.get("rev_ids") or []),
                "displayed_ids": list(o.get("displayed_ids") or []),
                "canonical_p0": p0_l,
            }

    render_jobs = []
    for tid, cmeta in sorted(train_cache.items()):
        pm_dec = {
            m: decisions_by_model[m][tid]
            for m in MODELS
            if tid in decisions_by_model[m] and decisions_by_model[m][tid]["wake"]
        }
        if pm_dec:
            render_jobs.append(
                (
                    tid,
                    cmeta,
                    pm_dec,
                    contracts_map.get(tid),
                    str(git_cache_dir),
                    str(DEFAULT_SOURCE_INDEX_CACHE),
                )
            )

    rendered_by_tid: dict[str, dict[str, dict[str, Any]]] = {}
    feat_rows_by_model: dict[str, list[dict[str, Any]]] = {m: [] for m in MODELS}
    with ProcessPoolExecutor(max_workers=max(1, workers)) as pool:
        for out_w in pool.map(_render_woken_ac_online_task_worker, render_jobs):
            tk = str(out_w["task_id"])
            rendered_by_tid[tk] = out_w["rendered_by_model"]
            for m, f_list in out_w["feat_rows_by_model"].items():
                feat_rows_by_model[m].extend(f_list)
            # Update `displayed_ids` in decisions_by_model to the exact kept Top-8 primary cards
            for m, r_m in out_w["rendered_by_model"].items():
                decisions_by_model[m][tk]["displayed_ids"] = list(r_m["evidence_meta"]["displayed_candidate_ids"])

    readiness = _write_split_materials_and_preflight(
        split_name="train197_online",
        split_out_dir=split_dir,
        gate_csv=TRAIN_GATE_CSV,
        decisions_by_model=decisions_by_model,
        rendered_by_tid=rendered_by_tid,
        features_rows_by_model=feat_rows_by_model,
        allow_dev_oos=False,
    )
    readiness["version"] = V54_AC_VERSION
    readiness["code_commit"] = _get_git_head_sha()
    readiness["dev63_accessed"] = False
    readiness["test173_accessed"] = False
    write_json(split_dir / "online-readiness-summary.json", readiness)
    return readiness


def run_train197_ac_online(
    *,
    output_root: Path = DEFAULT_V54_OUTPUT_ROOT,
    ds_parallel: int = 8,
    glm_parallel: int = 2,
    ds_slot_base: int = 20,
    glm_slot_base: int = 50,
    authorize_live: bool = False,
) -> dict[str, Any]:
    """Execute dual-model `Train-197` Option-A woken containers (`92 DS + 98 GLM = 190` runs) on disjoint Docker rings."""
    split_dir = output_root / "train197_online"
    pub_feats = split_dir / "shared/train197_online-unified-public-features.jsonl"

    def _run_m(m: str) -> tuple[str, dict[str, Any]]:
        mat_m = split_dir / "materials" / m
        pilot_ids = read_json(mat_m / "pilot-ids.json")
        par = ds_parallel if m == "deepseek-flash" else min(2, glm_parallel)
        sb = ds_slot_base if m == "deepseek-flash" else glm_slot_base
        res_m = execute_v52_single_arm(
            plan_path=mat_m / "v52-plan.json",
            pilot_ids_path=mat_m / "pilot-ids.json",
            model_profile=m,
            output_dir=split_dir / "runs" / m,
            max_runs=len(pilot_ids),
            max_parallel=par,
            slot_base=sb,
            authorize_live=authorize_live,
            public_features_jsonl=pub_feats,
            source_index_cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
            allow_dev_oos=False,
            enable_t12c_v2_w6_contract=True,
        )
        return m, res_m

    results: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for m_name, m_out in pool.map(_run_m, MODELS):
            results[m_name] = m_out
    return results


def evaluate_train197_ac_online(
    *,
    v53_root: Path = V53_OUTPUT_ROOT,
    output_root: Path = DEFAULT_V54_OUTPUT_ROOT,
) -> dict[str, Any]:
    """Score completed `Train-197` (`156` Pos + `40` `Neg-40`) dual-model runs vs `P0` & Pure-Static `v5.3`."""
    split_dir = output_root / "train197_online"
    train_cache = read_json(v53_root / "cache/train197-unified-extracted.json")
    labels_raw = read_json(HOST_TRAIN_LABELS_JSON)
    labels_map = labels_raw.get("labels", labels_raw)

    # Pure-Static Train-197 headline metrics from sealed `PURE-STATIC-ARCHIVE`
    pure_static_ref = {
        "deepseek-flash": {
            "macro_f1_pct": 59.5930,
            "micro_f1_pct": 55.5358,
            "FN_rec": 6,
            "TP_lost": 0,
            "FP_add": 0,
            "FP_rem": 61,
            "exact_p0_damaged": "0/59",
            "neg_40_clean": "30/40",
        },
        "glm-5-3-flash": {
            "macro_f1_pct": 61.7703,
            "micro_f1_pct": 50.1837,
            "FN_rec": 6,
            "TP_lost": 0,
            "FP_add": 4,
            "FP_rem": 2,
            "exact_p0_damaged": "1/62",
            "neg_40_clean": "26/40",
        },
    }

    usd_to_cny = 7.25
    eval_by_model: dict[str, Any] = {}

    for m in MODELS:
        runs_f = split_dir / "runs" / m / "v52-runs.jsonl"
        if not runs_f.is_file():
            raise FileNotFoundError(f"Missing completed v52-runs.jsonl for {m}: {runs_f}")
        live_by_tid: dict[str, dict[str, Any]] = {}
        for ln in runs_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                live_by_tid[str(o["task_id"])] = o

        pos_tids = sorted(
            t for t, r in train_cache.items()
            if r["dataset"] == "train_pos157" and t != "scrapy__scrapy__pr8067" and m in r["models"]
        )
        neg_tids = sorted(
            t for t, r in train_cache.items()
            if "neg" in str(r["dataset"]) and m in r["models"]
        )

        # Cost & token accounting across woken runs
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
                p0_l = list(train_cache[tid]["models"][m]["canonical_p0"])
                p0_s = set(p0_l)
                p1_s = set(pred_fn(tid, p0_l))
                p0_f1 = 100.0 * _set_prf(p0_s, gold)[2]
                p1_f1 = 100.0 * _set_prf(p1_s, gold)[2]
                f1_all[tid] = p1_f1

                if bool(train_cache[tid]["has_inlined_issue"]):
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
                            "has_inlined_issue": bool(train_cache[tid]["has_inlined_issue"]),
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
            neg_fp_methods = 0
            neg_newly_polluted: list[str] = []
            neg_cleaned_from_p0: list[str] = []
            for tid in neg_tids:
                p0_l = list(train_cache[tid]["models"][m]["canonical_p0"])
                p0_s = set(p0_l)
                p1_s = set(pred_fn(tid, p0_l))
                if len(p0_s) == 0:
                    neg_clean_p0 += 1
                if len(p1_s) == 0:
                    neg_clean += 1
                    if len(p0_s) > 0:
                        neg_cleaned_from_p0.append(tid)
                else:
                    neg_fp_methods += len(p1_s)
                    if len(p0_s) == 0:
                        neg_newly_polluted.append(tid)

            micro_f1 = round(100.0 * (2 * tp_sum) / max(1, 2 * tp_sum + fp_sum + fn_sum), 4)
            return {
                "pos_tasks": len(pos_tids),
                "neg_tasks": len(neg_tids),
                "macro_f1_pct": round(sum(f1_all.values()) / max(1, len(pos_tids)), 4),
                "micro_f1_pct": micro_f1,
                "with_inlined_issue_macro_f1_pct": round(sum(f1_iss) / max(1, len(f1_iss)), 4),
                "without_inlined_issue_macro_f1_pct": round(sum(f1_noiss) / max(1, len(f1_noiss)), 4),
                "FN_rec": fn_rec,
                "TP_lost": tp_lost,
                "FP_add": fp_add,
                "FP_rem": fp_rem,
                "exact_p0_damaged": f"{exact_p0_dmg}/{exact_p0_tot}",
                "neg_40_clean": f"{neg_clean}/{len(neg_tids)}",
                "neg_40_net_loss_vs_p0": max(0, neg_clean_p0 - neg_clean),
                "neg_40_fp_methods": neg_fp_methods,
                "neg_40_newly_polluted": neg_newly_polluted,
                "neg_40_cleaned_from_p0": neg_cleaned_from_p0,
                "changed_positive_prs": per_pr_changes,
                "_f1_by_tid": f1_all,
            }

        v_p0 = _score_variant(lambda tid, p0: p0)
        v_ac_verified = _score_variant(
            lambda tid, p0: live_by_tid[tid]["arms"][V52_SINGLE_ARM]["p1"] if tid in live_by_tid else p0
        )
        v_ac_raw = _score_variant(
            lambda tid, p0: live_by_tid[tid]["arms"][V52_SINGLE_ARM]["p1_structured_only"] if tid in live_by_tid else p0
        )

        contrasts = []
        for lhs_name, lhs_f1, rhs_name, rhs_f1 in [
            ("V54_AC_Online_Verified", v_ac_verified["_f1_by_tid"], "A_Native_P0", v_p0["_f1_by_tid"]),
            ("V54_AC_Online_Verified", v_ac_verified["_f1_by_tid"], "V54_AC_Online_RawUnfiltered", v_ac_raw["_f1_by_tid"]),
        ]:
            deltas = [lhs_f1[t] - rhs_f1[t] for t in pos_tids]
            w = sum(1 for d in deltas if d > 1e-6)
            l = sum(1 for d in deltas if d < -1e-6)
            t_cnt = len(pos_tids) - w - l
            contrasts.append(
                {
                    "lhs": lhs_name,
                    "rhs": rhs_name,
                    "delta_macro_f1_pp": round(sum(deltas) / max(1, len(pos_tids)), 4),
                    "perm_p_value": _paired_perm_p(deltas),
                    "wins_ties_losses": f"{w}/{t_cnt}/{l}",
                }
            )

        for vd in (v_p0, v_ac_verified, v_ac_raw):
            vd.pop("_f1_by_tid", None)

        eval_by_model[m] = {
            "woken_runs_completed": len(live_by_tid),
            "failures": failures,
            "mean_input_tokens": int(sum(in_toks) / max(1, len(in_toks))) if in_toks else None,
            "mean_output_tokens": int(sum(out_toks) / max(1, len(out_toks))) if out_toks else None,
            "mean_elapsed_sec": round(sum(elapseds) / max(1, len(elapseds)), 1) if elapseds else None,
            "measured_cost_cny": round(tot_cny, 4),
            "pure_static_v53_reference": pure_static_ref[m],
            "delta_vs_pure_static_v53_macro_f1_pp": round(
                v_ac_verified["macro_f1_pct"] - pure_static_ref[m]["macro_f1_pct"], 4
            ),
            "variants": {
                "A_Native_P0": v_p0,
                "V54_AC_Online_Verified": v_ac_verified,
                "V54_AC_Online_RawUnfiltered": v_ac_raw,
            },
            "paired_contrasts": contrasts,
        }

    out_rep = {
        "schema": "v54-ac-train197-online-evaluation-v1",
        "version": V54_AC_VERSION,
        "evaluated_at": now_utc(),
        "code_commit": _get_git_head_sha(),
        "total_woken_runs_completed": sum(eval_by_model[m]["woken_runs_completed"] for m in MODELS),
        "total_measured_cost_cny": round(sum(eval_by_model[m]["measured_cost_cny"] for m in MODELS), 4),
        "dev63_accessed": False,
        "test173_accessed": False,
        "models": eval_by_model,
    }
    write_json(split_dir / "train197-ac-online-evaluation-report.json", out_rep)
    return out_rep


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline & Controlled Online Train-197 Suite for New Plan A + Plan C Tier-1.")
    parser.add_argument("--v53-root", type=Path, default=V53_OUTPUT_ROOT)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_V54_OUTPUT_ROOT)
    parser.add_argument("--git-cache-dir", type=Path, default=DEFAULT_GIT_CACHE_DIR)
    parser.add_argument("--workers", type=int, default=16)
    parser.add_argument("--prepare-online", action="store_true")
    parser.add_argument("--run-online", action="store_true")
    parser.add_argument("--evaluate-online", action="store_true")
    parser.add_argument("--ds-parallel", type=int, default=8)
    parser.add_argument("--glm-parallel", type=int, default=2)
    parser.add_argument("--ds-slot-base", type=int, default=20)
    parser.add_argument("--glm-slot-base", type=int, default=50)
    parser.add_argument("--authorize-live-models", action="store_true")
    args = parser.parse_args(argv)

    ran_any = False
    if args.prepare_online:
        ran_any = True
        res = build_train197_ac_online_materials(
            v53_root=args.v53_root,
            output_root=args.output_root,
            git_cache_dir=args.git_cache_dir,
            workers=args.workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if args.run_online:
        ran_any = True
        res = run_train197_ac_online(
            output_root=args.output_root,
            ds_parallel=args.ds_parallel,
            glm_parallel=args.glm_parallel,
            ds_slot_base=args.ds_slot_base,
            glm_slot_base=args.glm_slot_base,
            authorize_live=args.authorize_live_models,
        )
        print(json.dumps({"online_dispatch_results": res}, indent=2, ensure_ascii=False))
    if args.evaluate_online:
        ran_any = True
        res = evaluate_train197_ac_online(
            v53_root=args.v53_root,
            output_root=args.output_root,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    if not ran_any:
        res = evaluate_train197_offline_ac_ablation(
            v53_root=args.v53_root,
            output_root=args.output_root,
            git_cache_dir=args.git_cache_dir,
            workers=args.workers,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
