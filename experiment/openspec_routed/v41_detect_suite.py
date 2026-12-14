"""OpenSpec-Routed v4.1 (Detect-Dedicated) Orchestrator & Paired Benchmark Suite.

Focuses 100% on `Detect` (localizing existing repository test functions/methods without diff):
1. `train-diagnostic`: 0-token offline verification of `v4.1` (`compile-spec-card` exact-phrase needle scan,
   `caller_role` sibling matrix without `cap=1`, and `resolve-draft` cross-file `Base*` MRO auto-resolution)
   on `Full-Train` hard blind-spot cases.
2. `prepare-dev33` / `run-dev33` / `eval-dev33`: Gold-blind `Active Dev 33` preparation, 7-repo offline
   sandbox probes, execution, and paired F1 + F2 comparison against sealed `v2.4`, `v3-Full`, and `v4-Full`.
3. `freeze-and-prepare-blind93` / `run-blind93` / `eval-blind93`: Freezes `v4.1` after verifying `Dev-33`
   exceeds both `v3-Full` and `v4-Full`, runs paired `ID-Test (48)` + `OOD-Test (45)` (`Combined-93`),
   and evaluates Macro/Micro Precision, Recall, F1, F2, Empty Rate, Token Telemetry, and Paired Significance.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

from .m6_final_suite import _draft_to_set, _prf, paired_significance
from .model_profiles import CLI_MODEL_PROFILE_CHOICES, DEFAULT_MODEL_PROFILE
from .multirepo_runner import (
    BENCH,
    evaluate_aggregate,
    now_utc,
    read_json,
    sha256_file,
    write_json,
)
from .v4_flagship_suite import (
    DEFAULT_DATA_ROOT,
    DEFAULT_V4_DEV_ROOT,
    DEFAULT_V4_E1_E2_ROOT,
    DEV33_V24_SEALED,
    DEV33_V3_SEALED,
    FV_CLI,
    M6_SEALED_ROOT,
    TRAIN_HARD_DIAGNOSTIC_CASES,
    prepare_subrun_suite,
    run_subrun_suite,
)

DEFAULT_V41_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v41-detect-dev33-20261209-r2")
DEFAULT_V41_BLIND_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v41-detect-blind93-20261209-v1")
DEFAULT_V42_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v42-detect-dev33-20261209-v1")
DEFAULT_V42_GLM_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v42-detect-dev33-glm53flash-20261210-v1")
DEFAULT_V42_BLIND_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v42-detect-blind93-20261209-v1")
DEFAULT_V43_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v43-detect-dev33-20261211-v1")
DEFAULT_V43_BLIND_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v43-detect-blind93-20261211-v1")
DEFAULT_V44_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v44-detect-dev33-20261214-v1")
DEFAULT_V44_GLM_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v44-detect-dev33-glm53flash-20261214-v1")
DEFAULT_V44_BLIND_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v44-detect-blind93-20261214-v1")
DEFAULT_V45_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v45-detect-dev33-20261214-v1")
DEFAULT_V45_GLM_DEV_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v45-detect-dev33-glm53flash-20261214-v1")
DEFAULT_V45_BLIND_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v45-detect-blind93-20261214-v1")


def _clean_tag_and_group(spec_version: str) -> tuple[str, str]:
    clean = spec_version.lstrip("v")
    tag = f"v{clean.replace('.', '')}"
    grp = f"v{clean.replace('.', '_')}_detect"
    return tag, grp


def _make_dev33_specs(spec_version: str = "v4.3", skill_mode: str = "auto") -> list[dict[str, Any]]:
    tag, grp = _clean_tag_and_group(spec_version)
    return [
        {
            "key": f"dev_active__{tag}_detect",
            "split": "dev",
            "subset_mode": "active",
            "use_true_negative_data": False,
            "group": grp,
            "spec_version": spec_version,
            "skill_mode": skill_mode,
            "v4_spec_compiler": True,
            "v4_repo_graph": True,
            "v4_short_circuit": False,
        }
    ]


def _make_blind93_specs(spec_version: str = "v4.3", skill_mode: str = "auto") -> list[dict[str, Any]]:
    tag, grp = _clean_tag_and_group(spec_version)
    return [
        {
            "key": f"id_test__{tag}_detect",
            "split": "id_test",
            "subset_mode": "active",
            "use_true_negative_data": False,
            "group": grp,
            "spec_version": spec_version,
            "skill_mode": skill_mode,
            "v4_spec_compiler": True,
            "v4_repo_graph": True,
            "v4_short_circuit": False,
        },
        {
            "key": f"ood_test__{tag}_detect",
            "split": "ood_test",
            "subset_mode": "active",
            "use_true_negative_data": False,
            "group": grp,
            "spec_version": spec_version,
            "skill_mode": skill_mode,
            "v4_spec_compiler": True,
            "v4_repo_graph": True,
            "v4_short_circuit": False,
        },
    ]


V41_DEV33_SPECS = _make_dev33_specs("v4.1")
V41_BLIND93_SPECS = _make_blind93_specs("v4.1")


def _f2(p: float, r: float) -> float:
    return (5.0 * p * r / (4.0 * p + r)) if (4.0 * p + r) > 0 else 0.0


def _load_per_task_rows_f1_f2(output_dir: Path, host_labels: dict[str, Any]) -> list[dict[str, Any]]:
    plan = read_json(output_dir / "plan.json")
    all_targets = list(plan.get("reused_targets", [])) + list(plan.get("targets", []))
    rows: list[dict[str, Any]] = []
    for t in sorted(all_targets, key=lambda x: x["task_id"]):
        tid = t["task_id"]
        if "task_dir" in t:
            t_dir = Path(t["task_dir"])
            seal_file = t_dir / "seal.json"
            sealed = seal_file.is_file() and read_json(seal_file).get("state") == "DETECT_SEALED"
            draft_path = t_dir / "planning-artifacts/detection-draft.json"
        else:
            src_exp = Path(t["source_experiment"])
            matches = list(src_exp.glob(f"**/tasks/{tid}"))
            t_dir = matches[0]
            sealed = True
            draft_path = t_dir / "runs/openspec/detect/planning-artifacts/detection-draft.json"
            if not draft_path.is_file():
                draft_path = t_dir / "planning-artifacts/detection-draft.json"
        pred = _draft_to_set(draft_path, sealed)
        gold = set(host_labels[tid]["gold_testcases"])
        tp, fp, fn, p, r, f1 = _prf(pred, gold)
        f2 = _f2(p, r)
        rows.append({
            "task_id": tid,
            "tp": tp,
            "fp": fp,
            "fn": fn,
            "precision": p,
            "recall": r,
            "f1": f1,
            "f2": f2,
            "empty_prediction": (len(pred) == 0),
        })
    return rows


def run_v41_train_diagnostic(*, data_root: Path, output_path: Path) -> dict[str, Any]:
    """0-token offline verification of v4.1 compile-spec-card + resolve-draft MRO auto-resolution on Full-Train."""
    split_manifest = read_json(data_root / "split-manifest.json")
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)
    by_tid = {r["task_id"]: r for r in split_manifest["records"] if r["split"] == "train"}

    v3_hits = 0
    v41_must_audit_hits = 0
    v41_full_card_hits = 0
    cap_leak_count = 0
    mro_auto_resolve_checks: list[dict[str, Any]] = []
    case_reports: list[dict[str, Any]] = []

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for idx, case in enumerate(TRAIN_HARD_DIAGNOSTIC_CASES):
            tid = case["task_id"]
            row = by_tid[tid]
            snap = Path(row["base_snapshot_path"])
            gold_set = set(host_labels[tid]["gold_testcases"])

            # 1. v3 repo-constraints baseline
            p_v3 = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "repo-constraints",
                    "--repository", str(snap),
                    "--anchors", case["anchors"],
                    "--paths", case["paths"],
                    "--max-bytes", "8192",
                ],
                check=True, capture_output=True, text=True,
            )
            doc_v3 = json.loads(p_v3.stdout)
            v3_ids: set[str] = set()
            for x in doc_v3.get("marker_and_version_guards") or []:
                v3_ids.add(x["id"])
            for x in doc_v3.get("indirect_couplings") or []:
                v3_ids.add(x["id"])
            for fp in doc_v3.get("candidate_file_profiles") or []:
                for sm in fp.get("canonical_parametrized_homes") or []:
                    v3_ids.add(sm["id"])
            if gold_set & v3_ids:
                v3_hits += 1

            # 2. v4.1 compile-spec-card
            card_path = tmp_dir / f"card_{idx}.json"
            p_v41 = subprocess.run(
                [
                    sys.executable, str(FV_CLI), "compile-spec-card",
                    "--repository", str(snap),
                    "--prod-symbols", case["prod_symbols"],
                    "--planned-calls", case["planned_calls"],
                    "--anchors", case["anchors"],
                    "--paths", case["paths"],
                    "--out-card", str(card_path),
                ],
                check=True, capture_output=True, text=True,
            )
            stdout_v41 = json.loads(p_v41.stdout)
            card_doc = read_json(card_path)

            # Verify mode_b_cardinality_cap is 100% purged from v4.1 cards
            if "mode_b_cardinality_cap" in json.dumps(stdout_v41) or "mode_b_cardinality_cap" in json.dumps(card_doc):
                cap_leak_count += 1

            ma_ids = {m["test_id"] for m in (card_doc.get("must_audit_candidates") or [])}
            all_ids = set(ma_ids)
            for eph in card_doc.get("exact_phrase_hits") or []:
                all_ids.add(eph["id"])
            for cfb in card_doc.get("cross_file_base_suites") or []:
                all_ids.update(cfb.get("top_valid_base_test_ids") or [])
            for ih in card_doc.get("interception_hazards") or []:
                all_ids.add(ih["test_id"])
            for mh in card_doc.get("marker_and_version_guards") or []:
                all_ids.add(mh["id"])
            for ic in card_doc.get("indirect_couplings") or []:
                all_ids.add(ic["id"])
            for fp in card_doc.get("candidate_files_and_siblings") or []:
                for sm in fp.get("sibling_matrix") or []:
                    all_ids.add(sm["id"])

            hit_ma = bool(gold_set & ma_ids)
            hit_all = bool(gold_set & all_ids)
            if hit_ma:
                v41_must_audit_hits += 1
            if hit_all:
                v41_full_card_hits += 1

            # 3. On P2_CROSS_FILE_BASE_SUITE tasks, test resolve-draft MRO auto-correction on real repo!
            if case["category"] == "P2_CROSS_FILE_BASE_SUITE" and card_doc.get("cross_file_base_suites"):
                cfb0 = card_doc["cross_file_base_suites"][0]
                child_cls_key = cfb0["child_class"]  # ChildFile::ChildClass
                base_tid = cfb0["top_valid_base_test_ids"][0]  # BaseFile::BaseClass.test_x
                method_leaf = base_tid.split("::", 1)[1].rsplit(".", 1)[-1]
                child_file, child_cls = child_cls_key.split("::", 1)
                in_d = tmp_dir / f"in_mro_{idx}.json"
                out_d = tmp_dir / f"out_mro_{idx}.json"
                write_json(in_d, {
                    "candidates": [{"path": child_file, "symbols": [f"{child_cls}.{method_leaf}"], "reason": "mro test"}]
                })
                p_rd = subprocess.run(
                    [
                        sys.executable, str(FV_CLI), "resolve-draft",
                        "--repository", str(snap),
                        "--in-draft", str(in_d),
                        "--out-draft", str(out_d),
                    ],
                    check=True, capture_output=True, text=True,
                )
                rd_doc = json.loads(p_rd.stdout)
                mro_auto_resolve_checks.append({
                    "task_id": tid,
                    "input_inherited_id": f"{child_file}::{child_cls}.{method_leaf}",
                    "resolved_ok": rd_doc["ok"],
                    "auto_resolved": rd_doc["auto_resolved"],
                })

            case_reports.append({
                "task_id": tid,
                "category": case["category"],
                "gold_count": len(gold_set),
                "v3_hit": bool(gold_set & v3_ids),
                "v41_must_audit_hit": hit_ma,
                "v41_full_card_hit": hit_all,
                "elapsed_ms": card_doc["elapsed_ms"],
            })

    report = {
        "schema": "v4.1-train-offline-diagnostic-v1",
        "evaluated_at": now_utc(),
        "total_cases": len(TRAIN_HARD_DIAGNOSTIC_CASES),
        "v3_repo_constraints_hits": v3_hits,
        "v41_must_audit_top10_hits": v41_must_audit_hits,
        "v41_full_compiled_card_hits": v41_full_card_hits,
        "mode_b_cap_leak_count": cap_leak_count,
        "real_repo_mro_auto_resolve_checks": mro_auto_resolve_checks,
        "cases": case_reports,
    }
    write_json(output_path, report)
    return report


def evaluate_dev33_comparison(
    *,
    data_root: Path,
    suite_root: Path,
    spec_version: str = "v4.5",
    v4_dev_root: Path = DEFAULT_V4_DEV_ROOT,
    v41_sealed_dev_root: Path = DEFAULT_V41_DEV_ROOT,
    v42_sealed_dev_root: Path = DEFAULT_V42_DEV_ROOT,
    v42_glm_sealed_dev_root: Path = DEFAULT_V42_GLM_DEV_ROOT,
    v43_sealed_dev_root: Path = DEFAULT_V43_DEV_ROOT,
    v44_ds_sealed_dev_root: Path = DEFAULT_V44_DEV_ROOT,
    v44_glm_sealed_dev_root: Path = DEFAULT_V44_GLM_DEV_ROOT,
) -> dict[str, Any]:
    """Gold-blind aggregate comparison on Active Dev 33 across v2.4, v3-Full, v4-Full, v4.1-Detect, v4.2-Detect (DS & GLM), v4.3-Detect, v4.4-Detect (DS & GLM), and current candidate."""
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    tag, cand_grp = _clean_tag_and_group(spec_version)
    dirs: dict[str, Path] = {
        "v2_4": DEV33_V24_SEALED,
        "v3_full": DEV33_V3_SEALED,
        "v4_full": v4_dev_root / "dev_active__v4_full",
    }
    if spec_version != "v4.1" and (v41_sealed_dev_root / "dev_active__v41_detect/plan.json").is_file():
        dirs["v4_1_detect"] = v41_sealed_dev_root / "dev_active__v41_detect"
    if spec_version not in ("v4.1", "v4.2") and (v42_sealed_dev_root / "dev_active__v42_detect/plan.json").is_file():
        dirs["v4_2_detect"] = v42_sealed_dev_root / "dev_active__v42_detect"
    if (
        suite_root.resolve() != v42_glm_sealed_dev_root.resolve()
        and (v42_glm_sealed_dev_root / "dev_active__v42_detect/completion.json").is_file()
    ):
        dirs["v4_2_detect_glm"] = v42_glm_sealed_dev_root / "dev_active__v42_detect"
    if spec_version not in ("v4.1", "v4.2", "v4.3") and (v43_sealed_dev_root / "dev_active__v43_detect/plan.json").is_file():
        dirs["v4_3_detect"] = v43_sealed_dev_root / "dev_active__v43_detect"
    if (
        spec_version in ("v4.4", "v4.5")
        and suite_root.resolve() != v44_ds_sealed_dev_root.resolve()
        and (v44_ds_sealed_dev_root / "dev_active__v44_detect/completion.json").is_file()
    ):
        dirs["v4_4_detect_ds"] = v44_ds_sealed_dev_root / "dev_active__v44_detect"
    if (
        spec_version in ("v4.4", "v4.5")
        and suite_root.resolve() != v44_glm_sealed_dev_root.resolve()
        and (v44_glm_sealed_dev_root / "dev_active__v44_detect/completion.json").is_file()
    ):
        dirs["v4_4_detect_glm"] = v44_glm_sealed_dev_root / "dev_active__v44_detect"
    dirs[cand_grp] = suite_root / f"dev_active__{tag}_detect"

    aggs: dict[str, Any] = {}
    rows_map: dict[str, list[dict[str, Any]]] = {}
    for grp, d in dirs.items():
        aggs[grp] = evaluate_aggregate(data_root=data_root, output_dir=d)
        rows_map[grp] = _load_per_task_rows_f1_f2(d, host_labels)

    tids = sorted(r["task_id"] for r in rows_map[cand_grp])
    sig_f1 = {}
    sig_f2 = {}
    for base_grp in [g for g in dirs if g != cand_grp]:
        m_new_f1 = {r["task_id"]: r["f1"] for r in rows_map[cand_grp]}
        m_base_f1 = {r["task_id"]: r["f1"] for r in rows_map[base_grp]}
        m_new_f2 = {r["task_id"]: r["f2"] for r in rows_map[cand_grp]}
        m_base_f2 = {r["task_id"]: r["f2"] for r in rows_map[base_grp]}
        sig_f1[f"{cand_grp}_vs_{base_grp}"] = paired_significance([m_new_f1[t] for t in tids], [m_base_f1[t] for t in tids])
        sig_f2[f"{cand_grp}_vs_{base_grp}"] = paired_significance([m_new_f2[t] for t in tids], [m_base_f2[t] for t in tids])

    cand_f1 = aggs[cand_grp]["macro_positive"]["f1"]
    cand_f2 = aggs[cand_grp]["macro_positive"]["f2"]
    beats_v3_and_v4 = (
        cand_f1 > max(aggs["v3_full"]["macro_positive"]["f1"], aggs["v4_full"]["macro_positive"]["f1"])
        and cand_f2 > max(aggs["v3_full"]["macro_positive"]["f2"], aggs["v4_full"]["macro_positive"]["f2"])
    )

    cand_plan = read_json(dirs[cand_grp] / "plan.json")
    out = {
        "schema": f"{spec_version}-dev33-gold-blind-comparison-v1",
        "evaluated_at": now_utc(),
        "candidate_group": cand_grp,
        "candidate_model_profile": cand_plan.get("model_profile", DEFAULT_MODEL_PROFILE),
        "candidate_model_slug": cand_plan.get("model_slug"),
        "beats_v3_full_and_v4_full_on_f1_and_f2": beats_v3_and_v4,
        "groups": aggs,
        "paired_significance_macro_f1": sig_f1,
        "paired_significance_macro_f2": sig_f2,
    }
    write_json(suite_root / f"dev33-{tag}-comparison.json", out)
    return out


def evaluate_blind93_comparison(
    *,
    data_root: Path,
    suite_root: Path,
    spec_version: str = "v4.4",
    v41_sealed_blind_root: Path = DEFAULT_V41_BLIND_ROOT,
    v42_sealed_blind_root: Path = DEFAULT_V42_BLIND_ROOT,
    v43_sealed_blind_root: Path = DEFAULT_V43_BLIND_ROOT,
    v4_e1_root: Path = DEFAULT_V4_E1_E2_ROOT,
    m6_sealed_root: Path = M6_SEALED_ROOT,
) -> dict[str, Any]:
    """Complete paired evaluation on 93 Positive Blind PRs (48 ID-Test + 45 OOD-Test) with F1 & F2."""
    labels_doc = read_json(data_root / "host-only/HOST-ten-repo-labels.json")
    host_labels = labels_doc.get("labels", labels_doc)

    tag, cand_grp = _clean_tag_and_group(spec_version)
    base_groups = ["v2_4", "v3_norm_only", "v3_full", "v4_no_short_circuit", "v4_full"]
    if spec_version != "v4.1" and (v41_sealed_blind_root / "id_test__v41_detect/plan.json").is_file():
        base_groups.append("v4_1_detect")
    if spec_version not in ("v4.1", "v4.2") and (v42_sealed_blind_root / "id_test__v42_detect/plan.json").is_file():
        base_groups.append("v4_2_detect")
    if spec_version not in ("v4.1", "v4.2", "v4.3") and (v43_sealed_blind_root / "id_test__v43_detect/plan.json").is_file():
        base_groups.append("v4_3_detect")
    all_groups = tuple(base_groups + [cand_grp])

    dir_map: dict[tuple[str, str], Path] = {
        ("id_test", "v2_4"): m6_sealed_root / "id_test__v2_4",
        ("id_test", "v3_norm_only"): m6_sealed_root / "id_test__v3_norm_only",
        ("id_test", "v3_full"): m6_sealed_root / "id_test__v3_full",
        ("id_test", "v4_no_short_circuit"): v4_e1_root / "id_test__v4_no_short_circuit",
        ("id_test", "v4_full"): v4_e1_root / "id_test__v4_full",
        ("ood_test", "v2_4"): m6_sealed_root / "ood_test__v2_4",
        ("ood_test", "v3_norm_only"): m6_sealed_root / "ood_test__v3_norm_only",
        ("ood_test", "v3_full"): m6_sealed_root / "ood_test__v3_full",
        ("ood_test", "v4_no_short_circuit"): v4_e1_root / "ood_test__v4_no_short_circuit",
        ("ood_test", "v4_full"): v4_e1_root / "ood_test__v4_full",
    }
    if "v4_1_detect" in base_groups:
        dir_map[("id_test", "v4_1_detect")] = v41_sealed_blind_root / "id_test__v41_detect"
        dir_map[("ood_test", "v4_1_detect")] = v41_sealed_blind_root / "ood_test__v41_detect"
    if "v4_2_detect" in base_groups:
        dir_map[("id_test", "v4_2_detect")] = v42_sealed_blind_root / "id_test__v42_detect"
        dir_map[("ood_test", "v4_2_detect")] = v42_sealed_blind_root / "ood_test__v42_detect"
    if "v4_3_detect" in base_groups:
        dir_map[("id_test", "v4_3_detect")] = v43_sealed_blind_root / "id_test__v43_detect"
        dir_map[("ood_test", "v4_3_detect")] = v43_sealed_blind_root / "ood_test__v43_detect"
    dir_map[("id_test", cand_grp)] = suite_root / f"id_test__{tag}_detect"
    dir_map[("ood_test", cand_grp)] = suite_root / f"ood_test__{tag}_detect"

    per_split_agg: dict[tuple[str, str], dict[str, Any]] = {}
    per_split_rows: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for (sp, grp), sdir in dir_map.items():
        per_split_agg[(sp, grp)] = evaluate_aggregate(data_root=data_root, output_dir=sdir)
        per_split_rows[(sp, grp)] = _load_per_task_rows_f1_f2(sdir, host_labels)

    combined_93: dict[str, Any] = {}
    for grp in all_groups:
        rows = per_split_rows[("id_test", grp)] + per_split_rows[("ood_test", grp)]
        n = len(rows)
        tp = sum(r["tp"] for r in rows)
        fp = sum(r["fp"] for r in rows)
        fn = sum(r["fn"] for r in rows)
        mp = tp / (tp + fp) if (tp + fp) else 0.0
        mr = tp / (tp + fn) if (tp + fn) else 0.0
        mf1 = (2 * mp * mr / (mp + mr)) if (mp + mr) else 0.0
        mf2 = _f2(mp, mr)
        combined_93[grp] = {
            "total_tasks": n,
            "macro_precision": round(sum(r["precision"] for r in rows) / n, 4),
            "macro_recall": round(sum(r["recall"] for r in rows) / n, 4),
            "macro_f1": round(sum(r["f1"] for r in rows) / n, 4),
            "macro_f2": round(sum(r["f2"] for r in rows) / n, 4),
            "micro_precision": round(mp, 4),
            "micro_recall": round(mr, 4),
            "micro_f1": round(mf1, 4),
            "micro_f2": round(mf2, 4),
            "empty_prediction_count": sum(1 for r in rows if r["empty_prediction"]),
            "empty_prediction_rate": round(sum(1 for r in rows if r["empty_prediction"]) / n, 4),
            "tp": tp,
            "fp": fp,
            "fn": fn,
        }

    contrasts = [(f"{cand_grp}_vs_{bg}", cand_grp, bg) for bg in base_groups]
    sig_f1: dict[str, dict[str, Any]] = {}
    sig_f2: dict[str, dict[str, Any]] = {}
    for sp in ("id_test", "ood_test", "combined_93"):
        sig_f1[sp] = {}
        sig_f2[sp] = {}
        for cname, g_new, g_base in contrasts:
            if sp == "combined_93":
                rn = per_split_rows[("id_test", g_new)] + per_split_rows[("ood_test", g_new)]
                rb = per_split_rows[("id_test", g_base)] + per_split_rows[("ood_test", g_base)]
            else:
                rn = per_split_rows[(sp, g_new)]
                rb = per_split_rows[(sp, g_base)]
            mn1 = {r["task_id"]: r["f1"] for r in rn}
            mb1 = {r["task_id"]: r["f1"] for r in rb}
            mn2 = {r["task_id"]: r["f2"] for r in rn}
            mb2 = {r["task_id"]: r["f2"] for r in rb}
            tids = sorted(mn1.keys())
            sig_f1[sp][cname] = paired_significance([mn1[t] for t in tids], [mb1[t] for t in tids])
            sig_f2[sp][cname] = paired_significance([mn2[t] for t in tids], [mb2[t] for t in tids])

    cand_plan = read_json(dir_map[("id_test", cand_grp)] / "plan.json")
    out = {
        "schema": f"{spec_version}-detect-blind93-evaluation-v1",
        "evaluated_at": now_utc(),
        "candidate_group": cand_grp,
        "candidate_model_profile": cand_plan.get("model_profile", DEFAULT_MODEL_PROFILE),
        "candidate_model_slug": cand_plan.get("model_slug"),
        "id_test_48": {grp: per_split_agg[("id_test", grp)] for grp in all_groups},
        "ood_test_45": {grp: per_split_agg[("ood_test", grp)] for grp in all_groups},
        "combined_93": combined_93,
        "paired_significance_macro_f1": sig_f1,
        "paired_significance_macro_f2": sig_f2,
    }
    write_json(suite_root / f"{tag}-blind93-evaluation.json", out)
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)

    p_td = sub.add_parser("train-diagnostic")
    p_td.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_td.add_argument("--output", type=Path, default=Path("/data2/wangzuohit/NLPU-experiments/v41-train-offline-diagnostic-20261209.json"))

    p_pd = sub.add_parser("prepare-dev33")
    p_pd.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_pd.add_argument("--suite-root", type=Path, default=DEFAULT_V45_DEV_ROOT)
    p_pd.add_argument("--spec-version", default="v4.5", choices=("v4.1", "v4.2", "v4.3", "v4.4", "v4.5"))
    p_pd.add_argument("--skill-mode", default="auto", choices=("auto", "v4.5-detect", "v4.4-detect", "v4.3-detect", "vanilla"))
    p_pd.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_rd = sub.add_parser("run-dev33")
    p_rd.add_argument("--suite-root", type=Path, default=DEFAULT_V45_DEV_ROOT)
    p_rd.add_argument("--authorize-live-models", action="store_true")
    p_rd.add_argument("--max-parallel", type=int, default=6)

    p_ed = sub.add_parser("eval-dev33")
    p_ed.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_ed.add_argument("--suite-root", type=Path, default=DEFAULT_V45_DEV_ROOT)
    p_ed.add_argument("--spec-version", default="v4.5", choices=("v4.1", "v4.2", "v4.3", "v4.4", "v4.5"))

    p_pb = sub.add_parser("prepare-blind93")
    p_pb.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_pb.add_argument("--suite-root", type=Path, default=DEFAULT_V45_BLIND_ROOT)
    p_pb.add_argument("--spec-version", default="v4.5", choices=("v4.1", "v4.2", "v4.3", "v4.4", "v4.5"))
    p_pb.add_argument("--skill-mode", default="auto", choices=("auto", "v4.5-detect", "v4.4-detect", "v4.3-detect", "vanilla"))
    p_pb.add_argument("--model-profile", default=DEFAULT_MODEL_PROFILE, choices=CLI_MODEL_PROFILE_CHOICES)

    p_rb = sub.add_parser("run-blind93")
    p_rb.add_argument("--suite-root", type=Path, default=DEFAULT_V45_BLIND_ROOT)
    p_rb.add_argument("--authorize-live-models", action="store_true")
    p_rb.add_argument("--max-parallel", type=int, default=6)

    p_eb = sub.add_parser("eval-blind93")
    p_eb.add_argument("--data-root", type=Path, default=DEFAULT_DATA_ROOT)
    p_eb.add_argument("--suite-root", type=Path, default=DEFAULT_V45_BLIND_ROOT)
    p_eb.add_argument("--spec-version", default="v4.5", choices=("v4.1", "v4.2", "v4.3", "v4.4", "v4.5"))

    args = parser.parse_args()
    if args.action == "train-diagnostic":
        res = run_v41_train_diagnostic(data_root=args.data_root, output_path=args.output)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "prepare-dev33":
        res = prepare_subrun_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            specs=_make_dev33_specs(args.spec_version, skill_mode=args.skill_mode),
            schema_name=f"{args.spec_version}-detect-dev33-suite-v1",
            model_profile=args.model_profile,
        )
        print(json.dumps({
            "status": "PREPARED",
            "model_profile": res["model_profile"],
            "model_slug": res["model_slug"],
            "total_runs": res["total_runs"],
            "probes": res["total_offline_container_probes"],
        }))
        return 0
    if args.action == "run-dev33":
        res = run_subrun_suite(suite_root=args.suite_root, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "eval-dev33":
        res = evaluate_dev33_comparison(data_root=args.data_root, suite_root=args.suite_root, spec_version=args.spec_version)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "prepare-blind93":
        res = prepare_subrun_suite(
            data_root=args.data_root,
            suite_root=args.suite_root,
            specs=_make_blind93_specs(args.spec_version, skill_mode=args.skill_mode),
            schema_name=f"{args.spec_version}-detect-blind93-suite-v1",
            model_profile=args.model_profile,
        )
        print(json.dumps({
            "status": "PREPARED",
            "model_profile": res["model_profile"],
            "model_slug": res["model_slug"],
            "total_runs": res["total_runs"],
            "probes": res["total_offline_container_probes"],
        }))
        return 0
    if args.action == "run-blind93":
        res = run_subrun_suite(suite_root=args.suite_root, authorize_live=args.authorize_live_models, max_parallel=args.max_parallel)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    if args.action == "eval-blind93":
        res = evaluate_blind93_comparison(data_root=args.data_root, suite_root=args.suite_root, spec_version=args.spec_version)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
