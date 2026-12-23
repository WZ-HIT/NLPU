"""v5.3.2 Phase 3.1: Read-Only Phase 3 Re-Accounting, `P0`-State/Delta Audit, `V0` Attribution & `Pilot-32` Sampler.

Writes:
- Zero-label task ID list ONLY: `experiment-artifacts/analysis/v532-phase31/public/pilot-32-ids.json`
- Host-label-bearing audit reports strictly on host-only `/data2`:
  `/data2/wangzuohit/NLPU-experiments/v532-offline-analysis-20261223/host/`:
  - `phase3-reaccounted-audit.json`
  - `p0-state-and-delta-audit.json`
  - `v0-and-step2-root-cause.json`
  - `pilot-32-sampling-manifest.json`

Never mutates frozen Phase 2 / Phase 2.1 / Phase 3 experiment directories and never invokes live models.
"""
from __future__ import annotations

import argparse
import ast
from collections import Counter, defaultdict
import json
from pathlib import Path
import random
import sys
import tokenize
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
if str(BATCH_DIR) not in sys.path:
    sys.path.insert(0, str(BATCH_DIR))

from public_v53.identity import dotted_expr, is_valid_test_relpath  # type: ignore

from .multirepo_runner import now_utc, read_json, sha256_file, write_json
from .v53_factorial_runner import extract_v53_scratch_telemetry
from .v53_factorial_scoring import compute_method_set_metrics

DEFAULT_PHASE3_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v53-phase3-train197-ds-370k-20261223-v1")
DEFAULT_PHASE21_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v53-phase21-pilot16-ds-370k-20261223-v1")
DEFAULT_STAGE1_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v51-train-stage1-20261216-v1/deepseek-flash")
DEFAULT_T10B_PAIRED = Path(
    "/data2/wangzuohit/NLPU-experiments/v515-t10b-full-q9AwhXoR/handoff-full/sealed/deepseek-flash/paired-runs.jsonl"
)
DEFAULT_HOST_LABELS = Path(
    "/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1/host-only/HOST-ten-repo-labels.json"
)
DEFAULT_PILOT16_IDS = REPO_ROOT / "experiment-artifacts/analysis/v53-phase0/public/pilot-16-ids.json"
DEFAULT_PUBLIC_OUT = REPO_ROOT / "experiment-artifacts/analysis/v532-phase31/public"
DEFAULT_HOST_OUT = Path("/data2/wangzuohit/NLPU-experiments/v532-offline-analysis-20261223/host")

DS_RATES_PER_1M = (0.28, 0.028, 0.42)
PILOT32_SEED = "nlpu-v532-pilot32-stratified-20261223"


def _repo_of(task_id: str) -> str:
    parts = task_id.split("__")
    return f"{parts[0]}__{parts[1]}" if len(parts) >= 3 else parts[0]


def _find_scratch_dir(phase3_root: Path, phase21_root: Path, tid: str, arm: str) -> Path:
    p_main = phase3_root / "execution/runs" / tid / arm / "scratch"
    if p_main.is_dir():
        return p_main
    return phase21_root / "execution/runs" / tid / arm / "scratch"


def _load_latest_non_truncated_vr_and_vc(scratch_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if not scratch_dir.is_dir():
        return None, None
    latest_vr: dict[str, Any] | None = None
    latest_vc: dict[str, Any] | None = None
    for jf in sorted(scratch_dir.glob("*.json"), key=lambda p: (p.stat().st_mtime, p.name)):
        if not jf.is_file():
            continue
        try:
            doc = read_json(jf)
        except Exception:
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("truncated_stdout") is True:
            continue
        sch = str(doc.get("schema") or "")
        if sch.startswith("v53-machine-verification-report-") or ("pair_results" in doc and isinstance(doc.get("pair_results"), list)):
            latest_vr = doc
        elif sch.startswith("v53-local-contract-") or ("normalized_clauses" in doc and "quality_metrics" in doc):
            latest_vc = doc
    return latest_vr, latest_vc


def _classify_no_callsite_pair_cause(
    *,
    ws: Path,
    test_id: str,
    clause: dict[str, Any],
    ast_cache: dict[Path, ast.Module | None],
) -> str:
    """Classify a `2_drop_no_target_callsite` pair into exact root-cause buckets via read-only AST inspection."""
    anc = clause.get("target_anchor") or {}
    raw_sym = str(anc.get("symbol") or "").strip()
    target_fp = str(anc.get("file_path") or "").strip()
    if not raw_sym:
        return "indeterminate_dynamic_dispatch"

    # C / Cython / non-Python anchor
    if target_fp and not target_fp.endswith(".py"):
        return "genuine_parser_gap_non_python_or_c_extension_anchor"

    # Test-file anchor paired against another test method (Cartesian pair on maintenance/test clause)
    if target_fp and is_valid_test_relpath(ws, target_fp):
        if "::" in test_id:
            rel_t, sym_t = test_id.split("::", 1)
            if rel_t != target_fp or raw_sym.rsplit(".", 1)[-1] != sym_t.rsplit(".", 1)[-1]:
                return "unrelated_cartesian_or_non_target_test"

    if "::" not in test_id:
        return "unrelated_cartesian_or_non_target_test"
    rel_file, qual_sym = test_id.split("::", 1)
    full_t = ws / rel_file
    if not full_t.is_file():
        return "unrelated_cartesian_or_non_target_test"

    def _parse(fp: Path) -> ast.Module | None:
        if fp not in ast_cache:
            try:
                with tokenize.open(fp) as stream:
                    ast_cache[fp] = ast.parse(stream.read())
            except (OSError, UnicodeError, SyntaxError):
                ast_cache[fp] = None
        return ast_cache[fp]

    tree = _parse(full_t)
    if tree is None:
        return "indeterminate_dynamic_dispatch"

    norm_sym = raw_sym.replace("::", ".").strip(".")
    sym_parts = [p for p in norm_sym.split(".") if p]
    leaf = sym_parts[-1] if sym_parts else ""
    cls_part = sym_parts[-2] if len(sym_parts) >= 2 and sym_parts[-2][:1].isupper() else ""
    target_tokens = {t for t in (leaf, cls_part) if t and not t.startswith("__")}
    if not target_tokens:
        return "indeterminate_dynamic_dispatch"

    # Collect import aliases in test file
    import_aliases: dict[str, tuple[str, str]] = {}
    helper_imports: list[tuple[str, str]] = []
    for n in tree.body:
        if isinstance(n, ast.Import):
            for a in n.names:
                import_aliases[a.asname or a.name.split(".")[0]] = (a.name, "")
        elif isinstance(n, ast.ImportFrom):
            mod = n.module or ""
            for a in n.names:
                if a.name == "*":
                    continue
                import_aliases[a.asname or a.name] = (mod, a.name)
                if mod and ("test" in mod or "helper" in mod or "util" in mod or n.level):
                    helper_imports.append((mod, a.name))

    # Locate test function and enclosing class
    cls_node: ast.ClassDef | None = None
    fn_node: ast.FunctionDef | ast.AsyncFunctionDef | None = None
    parts = qual_sym.split(".")
    if len(parts) == 1:
        for top in tree.body:
            if isinstance(top, (ast.FunctionDef, ast.AsyncFunctionDef)) and top.name == parts[0]:
                fn_node = top
                break
    else:
        for n in tree.body:
            if isinstance(n, ast.ClassDef) and n.name == parts[0]:
                cls_node = n
                for item in n.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name == parts[-1]:
                        fn_node = item
                        break
                break
    if fn_node is None:
        return "unrelated_cartesian_or_non_target_test"

    # Check if alias shadows target leaf or module attribute
    for local_name, (mod_n, sym_n) in import_aliases.items():
        if sym_n in target_tokens and local_name != sym_n:
            return "genuine_parser_gap_import_alias_or_module_attr"
        if target_fp and mod_n and target_fp.replace("/", ".").removesuffix(".py").endswith(mod_n):
            return "genuine_parser_gap_import_alias_or_module_attr"

    # Check calls inside test body
    fn_params = {a.arg for a in fn_node.args.args if a.arg not in {"self", "cls"}}
    has_dynamic_call = False
    calls_helper_from_other_file = False
    uses_self_attr_call = False
    uses_param_method_call = False

    for sub in ast.walk(fn_node):
        if isinstance(sub, ast.Call):
            fn_e = sub.func
            if isinstance(fn_e, ast.Name) and fn_e.id in {"getattr", "eval", "exec", "import_module"}:
                has_dynamic_call = True
            elif isinstance(fn_e, ast.Attribute):
                d = dotted_expr(fn_e)
                if d.startswith("self.") and fn_e.attr in target_tokens:
                    uses_self_attr_call = True
                if isinstance(fn_e.value, ast.Name) and fn_e.value.id in fn_params and fn_e.attr in target_tokens:
                    uses_param_method_call = True
                if isinstance(fn_e.value, ast.Name) and fn_e.value.id in import_aliases and fn_e.attr in target_tokens:
                    return "genuine_parser_gap_import_alias_or_module_attr"
                if fn_e.attr in target_tokens and isinstance(fn_e.value, ast.Attribute):
                    return "genuine_parser_gap_import_alias_or_module_attr"
            elif isinstance(fn_e, ast.Name) and fn_e.id in import_aliases:
                _, orig_s = import_aliases[fn_e.id]
                if orig_s in target_tokens:
                    return "genuine_parser_gap_import_alias_or_module_attr"
                if any(fn_e.id == h_sym or orig_s == h_sym for _, h_sym in helper_imports):
                    calls_helper_from_other_file = True

    if uses_param_method_call or (fn_params and any(t.lower() in " ".join(fn_params).lower() for t in target_tokens)):
        return "genuine_parser_gap_pytest_fixture_return_or_yield"

    if cls_node is not None and cls_node.bases:
        if uses_self_attr_call:
            return "genuine_parser_gap_inherited_base_class_or_setup"
        # Check if setUp or base class references target
        for item in cls_node.body:
            if isinstance(item, ast.FunctionDef) and item.name in {"setUp", "setUpClass", "setUpTestData"}:
                src_seg = ast.unparse(item)
                if any(tok in src_seg for tok in target_tokens):
                    return "genuine_parser_gap_inherited_base_class_or_setup"

    if calls_helper_from_other_file:
        # Check if any imported helper file mentions target token
        for mod_n, sym_n in helper_imports:
            cand_rel = mod_n.replace(".", "/") + ".py"
            for base_prefix in ("", "tests/", "test/", "src/"):
                fp_h = ws / (base_prefix + cand_rel)
                if fp_h.is_file():
                    htree = _parse(fp_h)
                    if htree is not None and any(tok in ast.unparse(htree) for tok in target_tokens):
                        return "genuine_parser_gap_cross_file_1hop_helper"
                    break

    if has_dynamic_call:
        return "indeterminate_dynamic_dispatch"

    # Quick check: does the test file even mention any target token?
    try:
        raw_txt = full_t.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "indeterminate_dynamic_dispatch"
    if not any(tok in raw_txt for tok in target_tokens):
        return "unrelated_cartesian_or_non_target_test"
    if uses_self_attr_call:
        return "genuine_parser_gap_inherited_base_class_or_setup"
    if fn_params:
        return "genuine_parser_gap_pytest_fixture_return_or_yield"
    return "indeterminate_dynamic_dispatch"


def sample_stratified_pilot32(
    *,
    seals_by_tid: dict[str, dict[str, Any]],
    labels_by_tid: dict[str, set[str]],
    exclude_ids: set[str],
    seed: str = PILOT32_SEED,
    per_stratum: int = 8,
) -> dict[str, Any]:
    """Deterministic repository-balanced stratified sampler using ONLY `|P0|` cardinality & partition.

    Never reads scores, verifier witnesses, or failure modes.
    """
    pools: dict[str, list[str]] = {
        "pos_empty_p0": [],
        "pos_single_p0": [],
        "pos_multi_p0": [],
        "neg": [],
    }
    for tid in sorted(seals_by_tid.keys()):
        if tid in exclude_ids:
            continue
        sr = seals_by_tid[tid]
        is_neg = (str(sr.get("dataset")) == "train_neg40")
        if is_neg:
            pools["neg"].append(tid)
            continue
        gold = labels_by_tid.get(tid, set())
        if not gold:
            # Exclude zero-target positive partition task (e.g. scrapy__scrapy__pr8067)
            continue
        p0 = list(sr.get("canonical_p0") or [])
        if len(p0) == 0:
            pools["pos_empty_p0"].append(tid)
        elif len(p0) == 1:
            pools["pos_single_p0"].append(tid)
        else:
            pools["pos_multi_p0"].append(tid)

    selected_by_stratum: dict[str, list[str]] = {}
    repo_dist_by_stratum: dict[str, dict[str, int]] = {}
    all_selected: list[str] = []

    for st_name, cand_ids in pools.items():
        if len(cand_ids) < per_stratum:
            raise ValueError(f"Stratum {st_name!r} has only {len(cand_ids)} tasks < {per_stratum}")
        by_repo: dict[str, list[str]] = defaultdict(list)
        for tid in cand_ids:
            by_repo[_repo_of(tid)].append(tid)
        rng = random.Random(f"{seed}|{st_name}")
        repos = sorted(by_repo.keys())
        rng.shuffle(repos)
        for r in repos:
            rng.shuffle(by_repo[r])

        picked: list[str] = []
        while len(picked) < per_stratum:
            progressed = False
            for r in repos:
                if by_repo[r] and len(picked) < per_stratum:
                    picked.append(by_repo[r].pop(0))
                    progressed = True
            if not progressed:
                break
        picked.sort()
        selected_by_stratum[st_name] = picked
        repo_dist_by_stratum[st_name] = dict(sorted(Counter(_repo_of(t) for t in picked).items()))
        all_selected.extend(picked)

    all_selected.sort()
    assert len(all_selected) == len(set(all_selected)) == per_stratum * 4
    return {
        "schema": "v532-pilot32-sampling-manifest-v1",
        "seed": seed,
        "excluded_count": len(exclude_ids),
        "pool_sizes": {k: len(v) for k, v in pools.items()},
        "selected_by_stratum": selected_by_stratum,
        "repo_distribution_by_stratum": repo_dist_by_stratum,
        "pilot_32_task_ids": all_selected,
    }


def _reaccount_usage(rows_by_tid: dict[str, dict[str, Any]], pilot16_set: set[str]) -> dict[str, Any]:
    """Compute exact recorded-usage token & USD cost subtotal preserving missing usage as `None` (never 0)."""
    complete_all = 0
    complete_new = 0
    missing_runs: list[dict[str, Any]] = []
    new_usd = 0.0
    reused_usd = 0.0
    by_arm: dict[str, dict[str, Any]] = {}

    for arm in ("F0", "F0_plus", "F1", "F1_plus"):
        ac = 0
        am = 0
        a_new_usd = 0.0
        a_reused_usd = 0.0
        for tid in sorted(rows_by_tid.keys()):
            ar = rows_by_tid[tid]["arms"][arm]
            is_reused = tid in pilot16_set
            u = ar.get("usage") or {}
            if (
                u.get("usage_status") == "COMPLETE"
                and u.get("input_tokens") is not None
                and u.get("output_tokens") is not None
            ):
                ac += 1
                complete_all += 1
                if not is_reused:
                    complete_new += 1
                inp = int(u["input_tokens"])
                cached = int(u.get("cached_input_tokens") or 0)
                uncached = int(
                    u["uncached_input_tokens"] if u.get("uncached_input_tokens") is not None else (inp - cached)
                )
                out_t = int(u["output_tokens"])
                usd = (
                    (uncached / 1_000_000.0) * DS_RATES_PER_1M[0]
                    + (cached / 1_000_000.0) * DS_RATES_PER_1M[1]
                    + (out_t / 1_000_000.0) * DS_RATES_PER_1M[2]
                )
                if is_reused:
                    reused_usd += usd
                    a_reused_usd += usd
                else:
                    new_usd += usd
                    a_new_usd += usd
            else:
                am += 1
                missing_runs.append({
                    "task_id": tid,
                    "arm": arm,
                    "is_reused_pilot16": is_reused,
                    "status": ar.get("status"),
                    "failure_reason": ar.get("failure_reason"),
                    "usage_status": u.get("usage_status") or "MISSING",
                    "input_tokens": u.get("input_tokens"),
                    "output_tokens": u.get("output_tokens"),
                })
        by_arm[arm] = {
            "complete_usage_runs": ac,
            "missing_usage_runs": am,
            "recorded_new_cost_subtotal_usd": round(a_new_usd, 4),
            "recorded_reused_cost_subtotal_usd": round(a_reused_usd, 4),
            "recorded_total_cost_subtotal_usd": round(a_new_usd + a_reused_usd, 4),
        }

    return {
        "pricing_per_1m_usd": {
            "uncached_input": DS_RATES_PER_1M[0],
            "cached_input": DS_RATES_PER_1M[1],
            "output": DS_RATES_PER_1M[2],
        },
        "total_logical_arms": len(rows_by_tid) * 4,
        "complete_usage_runs_all": complete_all,
        "complete_usage_runs_new_724": complete_new,
        "missing_usage_runs": missing_runs,
        "recorded_new_cost_subtotal_usd": round(new_usd, 4),
        "recorded_reused_cost_subtotal_usd": round(reused_usd, 4),
        "recorded_total_cost_subtotal_usd": round(new_usd + reused_usd, 4),
        "by_arm": by_arm,
        "note": "Subtotals aggregate ONLY runs with COMPLETE token usage; missing runs stay None/MISSING (never zero-filled).",
    }


def run_phase31_audit(
    *,
    phase3_root: Path = DEFAULT_PHASE3_ROOT,
    phase21_root: Path = DEFAULT_PHASE21_ROOT,
    stage1_root: Path = DEFAULT_STAGE1_ROOT,
    t10b_paired_path: Path = DEFAULT_T10B_PAIRED,
    host_labels_path: Path = DEFAULT_HOST_LABELS,
    pilot16_ids_path: Path = DEFAULT_PILOT16_IDS,
    public_out_dir: Path = DEFAULT_PUBLIC_OUT,
    host_out_dir: Path = DEFAULT_HOST_OUT,
) -> dict[str, Any]:
    """Run complete offline read-only Phase 3.1 audit and emit `Pilot-32` stratified task IDs."""
    runs_jsonl = phase3_root / "execution/factorial-runs-all197.jsonl"
    plan_json = phase3_root / "materials/factorial-plan.json"
    plan = read_json(plan_json)
    ws_by_tid: dict[str, Path] = {
        str(it["task_id"]): Path(it["stage1_task_dir"]) / "workspace"
        for it in (plan.get("items") or [])
    }

    rows_by_tid = {
        str(r["task_id"]): r
        for r in (json.loads(ln) for ln in runs_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    seals_by_tid = {
        str(r["task_id"]): r
        for r in (
            json.loads(ln)
            for ln in (stage1_root / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        )
    }
    r_by_tid = {
        str(r["task_id"]): (r.get("arms") or {}).get("R") or {}
        for r in (json.loads(ln) for ln in t10b_paired_path.read_text(encoding="utf-8").splitlines() if ln.strip())
    }
    raw_lbl = read_json(host_labels_path)
    lbl_map = raw_lbl.get("labels", raw_lbl)
    labels_by_tid: dict[str, set[str]] = {}
    for tid, sr in seals_by_tid.items():
        if str(sr["dataset"]) == "train_neg40":
            labels_by_tid[tid] = set()
        else:
            ent = lbl_map.get(tid)
            labels_by_tid[tid] = set(ent.get("gold_testcases") or []) if isinstance(ent, dict) else set(ent or [])

    pilot16_ids = [str(x) for x in read_json(pilot16_ids_path)]
    pilot16_set = set(pilot16_ids)

    # 1. Re-account all 788 arms with `truncated_stdout` ignored
    unreconciled_after_fix: list[dict[str, Any]] = []
    truncated_ignored_runs: list[dict[str, Any]] = []
    evidence_backed_diffs: list[dict[str, Any]] = []
    total_truncated_ignored = 0

    for tid in sorted(rows_by_tid.keys()):
        for arm in ("F0", "F0_plus", "F1", "F1_plus"):
            ar = rows_by_tid[tid]["arms"][arm]
            sc = _find_scratch_dir(phase3_root, phase21_root, tid, arm)
            old_t = ar.get("telemetry") or {}
            new_t = extract_v53_scratch_telemetry(sc, list(ar.get("final_pred") or []))
            lr = new_t["ledger_reconciliation"]
            if new_t["truncated_stdout_summary_files_ignored"] > 0:
                total_truncated_ignored += int(new_t["truncated_stdout_summary_files_ignored"])
                truncated_ignored_runs.append({
                    "task_id": tid,
                    "arm": arm,
                    "old_reconciled": (old_t.get("ledger_reconciliation") or {}).get("reconciled"),
                    "new_reconciled": lr["reconciled"],
                    "truncated_stdout_summaries_ignored": new_t["truncated_stdout_summary_files_ignored"],
                })
            if not lr["reconciled"]:
                unreconciled_after_fix.append({"task_id": tid, "arm": arm, "ledger_reconciliation": lr})
            if old_t.get("final_evidence_backed_method_count") != new_t.get("final_evidence_backed_method_count"):
                evidence_backed_diffs.append({
                    "task_id": tid,
                    "arm": arm,
                    "old_final_evidence_backed": old_t.get("final_evidence_backed_method_count"),
                    "new_final_evidence_backed": new_t.get("final_evidence_backed_method_count"),
                })

    usage_audit = _reaccount_usage(rows_by_tid, pilot16_set)
    reaccounted_doc = {
        "schema": "v532-phase3-reaccounted-audit-v1",
        "audited_at": now_utc(),
        "source_runs_jsonl": str(runs_jsonl),
        "source_runs_jsonl_sha256": sha256_file(runs_jsonl),
        "total_logical_arms_rechecked": len(rows_by_tid) * 4,
        "truncated_stdout_summaries_ignored_total": total_truncated_ignored,
        "truncated_stdout_affected_runs": truncated_ignored_runs,
        "unreconciled_ledger_runs_after_fix": len(unreconciled_after_fix),
        "unreconciled_details": unreconciled_after_fix,
        "final_evidence_backed_count_changes": evidence_backed_diffs,
        "usage_and_cost_reaccounting": usage_audit,
    }

    # 2. P0-Cardinality & Delta Direction Audit
    def _p0_bucket(p0_list: list[str]) -> str:
        if len(p0_list) == 0:
            return "empty_p0"
        if len(p0_list) == 1:
            return "single_p0"
        return "multi_p0"

    pos_by_bucket: dict[str, list[str]] = {"empty_p0": [], "single_p0": [], "multi_p0": []}
    exact_match_p0_ids: list[str] = []
    neg_empty_p0_ids: list[str] = []
    neg_nonempty_p0_ids: list[str] = []
    for tid in sorted(rows_by_tid.keys()):
        p0 = list(seals_by_tid[tid].get("canonical_p0") or [])
        gold = labels_by_tid[tid]
        if str(seals_by_tid[tid]["dataset"]) == "train_neg40":
            (neg_empty_p0_ids if not p0 else neg_nonempty_p0_ids).append(tid)
        elif gold:
            pos_by_bucket[_p0_bucket(p0)].append(tid)
            if set(p0) == gold:
                exact_match_p0_ids.append(tid)

    def _score_bucket(tids: list[str], arm_key: str) -> dict[str, Any]:
        if not tids:
            return {"n": 0, "macro_f1": 0.0, "wins": 0, "ties": 0, "losses": 0}
        f1s = []
        wins = ties = losses = 0
        for tid in tids:
            gold = labels_by_tid[tid]
            p0_s = set(seals_by_tid[tid].get("canonical_p0") or [])
            if arm_key == "Native":
                pr_s = p0_s
            elif arm_key == "R":
                pr_s = set((r_by_tid.get(tid) or {}).get("p1") or [])
            else:
                pr_s = set(rows_by_tid[tid]["arms"][arm_key].get("final_pred") or [])
            m_p = compute_method_set_metrics(pr_s, gold)["f1"]
            m_0 = compute_method_set_metrics(p0_s, gold)["f1"]
            f1s.append(m_p)
            if m_p > m_0 + 1e-9:
                wins += 1
            elif m_p < m_0 - 1e-9:
                losses += 1
            else:
                ties += 1
        return {"n": len(tids), "macro_f1": round(sum(f1s) / len(tids), 6), "wins": wins, "ties": ties, "losses": losses}

    def _delta_dir_stats(tids: list[str], arm_key: str) -> dict[str, Any]:
        add_tp = add_fp = rem_tp = rem_fp = 0
        for tid in tids:
            gold = labels_by_tid[tid]
            p0_s = set(seals_by_tid[tid].get("canonical_p0") or [])
            p1_s = set(rows_by_tid[tid]["arms"][arm_key].get("final_pred") or [])
            added = p1_s - p0_s
            removed = p0_s - p1_s
            add_tp += len(added & gold)
            add_fp += len(added - gold)
            rem_tp += len(removed & gold)
            rem_fp += len(removed - gold)
        return {"add_tp": add_tp, "add_fp": add_fp, "remove_tp": rem_tp, "remove_fp": rem_fp}

    all_pos156 = pos_by_bucket["empty_p0"] + pos_by_bucket["single_p0"] + pos_by_bucket["multi_p0"]
    exact_match_damage: dict[str, Any] = {}
    for arm_k in ("F1", "F1_plus"):
        damaged_fp_counts = []
        removed_tp_tasks = 0
        for tid in exact_match_p0_ids:
            gold = labels_by_tid[tid]
            p1_s = set(rows_by_tid[tid]["arms"][arm_k].get("final_pred") or [])
            if p1_s != gold:
                damaged_fp_counts.append(len(p1_s - gold))
                if gold - p1_s:
                    removed_tp_tasks += 1
        exact_match_damage[arm_k] = {
            "exact_match_p0_total": len(exact_match_p0_ids),
            "damaged_tasks": len(damaged_fp_counts),
            "per_task_added_fp_sorted": sorted(damaged_fp_counts),
            "total_added_fp_methods": sum(damaged_fp_counts),
            "tasks_with_removed_tp": removed_tp_tasks,
        }

    neg_summary: dict[str, Any] = {}
    for arm_k in ("Native", "R", "F1", "F1_plus"):
        e_clean = e_bad = e_fp_m = n_clean = n_bad = 0
        for tid in neg_empty_p0_ids:
            pr = (
                set(seals_by_tid[tid].get("canonical_p0") or [])
                if arm_k == "Native"
                else set((r_by_tid.get(tid) or {}).get("p1") or [])
                if arm_k == "R"
                else set(rows_by_tid[tid]["arms"][arm_k].get("final_pred") or [])
            )
            if not pr:
                e_clean += 1
            else:
                e_bad += 1
                e_fp_m += len(pr)
        for tid in neg_nonempty_p0_ids:
            pr = (
                set(seals_by_tid[tid].get("canonical_p0") or [])
                if arm_k == "Native"
                else set((r_by_tid.get(tid) or {}).get("p1") or [])
                if arm_k == "R"
                else set(rows_by_tid[tid]["arms"][arm_k].get("final_pred") or [])
            )
            if not pr:
                n_clean += 1
            else:
                n_bad += 1
        neg_summary[arm_k] = {
            "empty_p0_clean": e_clean,
            "empty_p0_turned_fp": e_bad,
            "empty_p0_added_fp_methods": e_fp_m,
            "nonempty_p0_recovered_empty": n_clean,
            "nonempty_p0_still_fp": n_bad,
            "total_clean_empty": e_clean + n_clean,
        }

    p0_audit_doc = {
        "schema": "v532-p0-state-and-delta-audit-v1",
        "audited_at": now_utc(),
        "positive_by_p0_cardinality": {
            bname: {arm_k: _score_bucket(tids, arm_k) for arm_k in ("Native", "R", "F1", "F1_plus")}
            for bname, tids in {**pos_by_bucket, "all_pos156": all_pos156}.items()
        },
        "delta_direction_positive_156": {
            arm_k: _delta_dir_stats(all_pos156, arm_k) for arm_k in ("F1", "F1_plus")
        },
        "exact_match_p0_damage": exact_match_damage,
        "negative_40_breakdown": neg_summary,
    }

    # 3. Task-level V0 (F1_plus on pos156) & 84 Step-2 baseline inconsistency decomposition
    v0_buckets: Counter[str] = Counter()
    v0_tasks_by_bucket: dict[str, list[str]] = defaultdict(list)
    no_cs_all_causes: Counter[str] = Counter()
    no_cs_gold_causes: Counter[str] = Counter()
    no_cs_62_task_primary_cause: Counter[str] = Counter()
    step2_inconsistent_causes: Counter[str] = Counter()
    step2_inconsistent_in_gold = 0
    step2_inconsistent_total = 0
    ast_cache: dict[Path, ast.Module | None] = {}

    for tid in all_pos156:
        sc = _find_scratch_dir(phase3_root, phase21_root, tid, "F1_plus")
        vr, vc = _load_latest_non_truncated_vr_and_vc(sc)
        telem = rows_by_tid[tid]["arms"]["F1_plus"].get("telemetry") or {}
        dsum = telem.get("deduplicated_pair_summary") or {}
        has_v1_plus = (
            int(dsum.get("valid_weak_witness_count") or 0) > 0
            or int(dsum.get("proven_conflict_formal_count") or 0) > 0
            or int(dsum.get("finite_sample_conflict_witness_count") or 0) > 0
            or int(dsum.get("in_scope_pair_count") or 0) > 0
            or int(dsum.get("disjoint_scope_pair_count") or 0) > 0
        )
        if vr is None:
            if not has_v1_plus:
                v0_buckets["no_pairs_formed"] += 1
                v0_tasks_by_bucket["no_pairs_formed"].append(tid)
            continue

        prs = list(vr.get("pair_results") or [])
        clauses_by_id = {
            str(c.get("clause_id")): c for c in ((vc or {}).get("normalized_clauses") or [])
        }
        gold = labels_by_tid[tid]
        ws = ws_by_tid[tid]

        # Inspect Step-2 baseline inconsistencies across ALL pos156 F1_plus tasks
        for pr in prs:
            if pr.get("funnel_stage") == "5b_drop_old_baseline_inconsistent":
                step2_inconsistent_total += 1
                if str(pr.get("test_id")) in gold:
                    step2_inconsistent_in_gold += 1
                c_obj = clauses_by_id.get(str(pr.get("clause_id")) or "", {})
                okind = str((c_obj.get("old_behavior") or {}).get("kind") or "missing")
                nkind = str((c_obj.get("new_behavior") or {}).get("kind") or "missing")
                step2_inconsistent_causes[f"old={okind}|new={nkind}"] += 1

        if has_v1_plus:
            continue

        if not prs:
            v0_buckets["no_pairs_formed"] += 1
            v0_tasks_by_bucket["no_pairs_formed"].append(tid)
            continue

        stages = [str(p.get("funnel_stage") or "") for p in prs]
        if any(s in {"3_drop_dynamic_or_unknown_scope"} for s in stages):
            v0_buckets["callsite_found_but_scope_undecidable"] += 1
            v0_tasks_by_bucket["callsite_found_but_scope_undecidable"].append(tid)
        elif any(s in {"2_drop_no_target_callsite", "2_drop_ambiguous_target_binding"} for s in stages):
            v0_buckets["formalizable_pairs_no_resolved_callsite"] += 1
            v0_tasks_by_bucket["formalizable_pairs_no_resolved_callsite"].append(tid)
            t_causes: Counter[str] = Counter()
            for pr in prs:
                if pr.get("funnel_stage") == "2_drop_no_target_callsite":
                    c_obj = clauses_by_id.get(str(pr.get("clause_id")) or "", {})
                    cause = _classify_no_callsite_pair_cause(
                        ws=ws,
                        test_id=str(pr.get("test_id") or ""),
                        clause=c_obj,
                        ast_cache=ast_cache,
                    )
                    no_cs_all_causes[cause] += 1
                    t_causes[cause] += 1
                    if str(pr.get("test_id")) in gold:
                        no_cs_gold_causes[cause] += 1
            if t_causes:
                # Prefer genuine parser gaps over unrelated Cartesian pairs if present on a task
                genuine = {k: v for k, v in t_causes.items() if k.startswith("genuine_parser_gap_")}
                top_c = (
                    max(genuine.items(), key=lambda kv: (kv[1], kv[0]))[0]
                    if genuine
                    else max(t_causes.items(), key=lambda kv: (kv[1], kv[0]))[0]
                )
                no_cs_62_task_primary_cause[top_c] += 1
        else:
            v0_buckets["all_pairs_failed_formalizability_or_p2"] += 1
            v0_tasks_by_bucket["all_pairs_failed_formalizability_or_p2"].append(tid)

    v0_doc = {
        "schema": "v532-v0-and-step2-root-cause-v1",
        "audited_at": now_utc(),
        "f1_plus_v0_pos_task_count": sum(v0_buckets.values()),
        "v0_buckets": dict(v0_buckets),
        "v0_tasks_by_bucket": {k: sorted(v) for k, v in v0_tasks_by_bucket.items()},
        "no_callsite_pair_causes_in_v0_bucket": dict(sorted(no_cs_all_causes.items())),
        "no_callsite_gold_pair_causes_in_v0_bucket": dict(sorted(no_cs_gold_causes.items())),
        "no_callsite_v0_tasks_primary_cause": dict(sorted(no_cs_62_task_primary_cause.items())),
        "step2_baseline_inconsistent_audit_f1_plus_latest": {
            "total_pairs": step2_inconsistent_total,
            "in_gold_pairs": step2_inconsistent_in_gold,
            "non_gold_pairs": step2_inconsistent_total - step2_inconsistent_in_gold,
            "by_predicate_kind": dict(step2_inconsistent_causes.most_common(15)),
            "recommendation": "KEEP_STEP2_STRICTLY_UNRELAXED",
        },
    }

    # 4. Stratified Pilot-32 sampling (excluding Pilot-16 and zero-target positive task)
    zero_target_ids = {
        tid for tid, sr in seals_by_tid.items()
        if str(sr.get("dataset")) != "train_neg40" and not labels_by_tid.get(tid)
    }
    pilot32_manifest = sample_stratified_pilot32(
        seals_by_tid=seals_by_tid,
        labels_by_tid=labels_by_tid,
        exclude_ids=pilot16_set | zero_target_ids,
    )

    public_out_dir.mkdir(parents=True, exist_ok=True)
    host_out_dir.mkdir(parents=True, exist_ok=True)

    # Zero-label public ID list ONLY
    pilot32_ids_path = public_out_dir / "pilot-32-ids.json"
    write_json(pilot32_ids_path, pilot32_manifest["pilot_32_task_ids"])

    # Host-label-bearing outputs strictly on host-only `/data2`
    write_json(host_out_dir / "phase3-reaccounted-audit.json", reaccounted_doc)
    write_json(host_out_dir / "p0-state-and-delta-audit.json", p0_audit_doc)
    write_json(host_out_dir / "v0-and-step2-root-cause.json", v0_doc)
    write_json(host_out_dir / "pilot-32-sampling-manifest.json", pilot32_manifest)

    return {
        "pilot32_ids_path": str(pilot32_ids_path),
        "pilot32_ids_sha256": sha256_file(pilot32_ids_path),
        "unreconciled_ledger_runs_after_fix": len(unreconciled_after_fix),
        "truncated_stdout_summaries_ignored_total": total_truncated_ignored,
        "missing_usage_count": len(usage_audit["missing_usage_runs"]),
        "recorded_new_cost_subtotal_usd": usage_audit["recorded_new_cost_subtotal_usd"],
        "v0_buckets": dict(v0_buckets),
        "exact_match_p0_damage": exact_match_damage,
        "neg_summary_f1_plus": neg_summary["F1_plus"],
        "pilot32_pool_sizes": pilot32_manifest["pool_sizes"],
        "live_model_calls_made": 0,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--phase3-root", type=Path, default=DEFAULT_PHASE3_ROOT)
    ap.add_argument("--phase21-root", type=Path, default=DEFAULT_PHASE21_ROOT)
    ap.add_argument("--stage1-root", type=Path, default=DEFAULT_STAGE1_ROOT)
    ap.add_argument("--t10b-paired", type=Path, default=DEFAULT_T10B_PAIRED)
    ap.add_argument("--host-labels", type=Path, default=DEFAULT_HOST_LABELS)
    ap.add_argument("--pilot16-ids", type=Path, default=DEFAULT_PILOT16_IDS)
    ap.add_argument("--public-out", type=Path, default=DEFAULT_PUBLIC_OUT)
    ap.add_argument("--host-out", type=Path, default=DEFAULT_HOST_OUT)
    args = ap.parse_args()
    res = run_phase31_audit(
        phase3_root=args.phase3_root,
        phase21_root=args.phase21_root,
        stage1_root=args.stage1_root,
        t10b_paired_path=args.t10b_paired,
        host_labels_path=args.host_labels,
        pilot16_ids_path=args.pilot16_ids,
        public_out_dir=args.public_out,
        host_out_dir=args.host_out,
    )
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
