"""v5.2 Top-N Stage-2 Paired Material Builder, T9d Auditor & RQ-A/B/C Evaluator (`W6@8`, `W6@6`, `S+E4`).

Builds, T9d-audits, preflights, and evaluates the controlled single-variable Stage-2 comparison
on the exact frozen `T13c` Option-A routing (`92` DeepSeek + `98` GLM triggered tasks; `156` positive
policy denominator + `40` negative tasks):
- Reference `B0_8_S`: sealed `E_T13c_Live_v52_Full` (`/data2/wangzuohit/NLPU-experiments/v52-t13c-optionA-20261222-v1`)
- `W6_8_S` (`RQ-A`): `W6@8` ordered candidates + standard `S` relations (0 prompt contract changes)
- `W6_6_S` (`RQ-B`): `W6@6` ordered candidates + standard `S` relations (0 prompt contract changes)
- `W6_8_S_E4` / `W6_6_S_E4` (`RQ-C`): exact same `W6` candidate IDs & order + `05_PREP_FIXTURE_SCOPE` (`S+E4`)
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
import csv
import hashlib
import json
from pathlib import Path
import sys
from typing import Any

from .m6_final_suite import paired_significance
from .multirepo_runner import BENCH, now_utc, read_json, sha256_file, write_json
from .v51_t9d_audit import audit_single_config_bytes
from .v52_loro_eval import (
    DEFAULT_PHASE0_DIR,
    DEFAULT_TRAIN_LABELS,
    _paired_bootstrap_ci,
    _set_prf,
    _write_csv,
)
from .v52_single_arm_runner import RATES_PER_1M, load_cached_source_index_payload, preflight_v52_single_arm_run
from .v52_state_features import (
    DEFAULT_PROMPT_MANIFEST,
    DEFAULT_PUBLIC_FEATURES,
    DEFAULT_SEALED_DIR,
    DEFAULT_SOURCE_INDEX_CACHE,
    DEFAULT_STAGE1_ROOT,
)
from .v52_structured_contract import V52_SINGLE_ARM, parse_v52_structured_delta, prepare_v52_single_arm_materials

BATCH_DIR = BENCH / "batch"
for _p in (str(BATCH_DIR), str(BENCH)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    CONSTRAINT_RENDERER_VERSION,
    DEFAULT_BASE_S_MAX_BYTES,
    DEFAULT_MAX_QUESTIONS,
    DEFAULT_TOTAL_MAX_BYTES,
    build_or_load_source_index,
    build_task_candidate_comparisons,
    build_testing_heuristics,
    ensure_bundle_covers_candidates,
    extract_d_layer_structural_features,
    extract_task_clues,
    extract_task_evidence,
    extract_task_structural_facts,
    render_five_arm_evidence_blocks,
    render_location_pair,
    validate_comparison_and_heuristics,
    validate_location_relation_payload,
    verify_candidate_additions,
)

MODELS: tuple[str, str] = ("deepseek-flash", "glm-5-3-flash")
SEALED_W6_LISTS_JSONL = Path(
    "/data2/wangzuohit/NLPU-experiments/autoresearch-tn3-cache-v1/deliverables-tn3n-v1/sealed-topn-lists.jsonl"
)
EXPECTED_SEALED_W6_SHA256 = "ec741385973adb9602ef0460d6b5bbb624f52db21dce29bab51712b85fe0f3c2"
FROZEN_T13C_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-t13c-optionA-20261222-v1")
FROZEN_SANITIZED_GATE_CSV = FROZEN_T13C_ROOT / "materials/sanitized-v52-optionA-gate.csv"
EXPECTED_GATE_CSV_SHA256 = "9ecae516d2746a12446f8096b291d2c3c6504dd3622b2de651eb22e8b871dff4"
DEFAULT_W6_STAGE2_ROOT = Path("/data2/wangzuohit/NLPU-experiments/v52-w6-stage2-20261225-v1")
TOPN_ANALYSIS_DIR = Path("/home/wangzuohit/NLPU/experiment-artifacts/analysis/v52-top-n-20261223")

VARIANT_SPECS: tuple[tuple[str, str, int, bool], ...] = (
    ("W6_8_S", "W6_S", 8, False),
    ("W6_6_S", "W6_S", 6, False),
    ("W6_8_S_E4", "W6_S_E4", 8, True),
    ("W6_6_S_E4", "W6_S_E4", 6, True),
)


def _render_task_all_w6_variants_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    tid, task_dir_str, base_sha, per_model_cfg, cache_dir_str = args_tuple
    tdir = Path(task_dir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    tmd_sha = sha256_file(tmd_path)
    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))

    manifests_out: list[dict[str, Any]] = []
    arms_out: list[dict[str, Any]] = []
    fact_refs_out: dict[str, dict[str, Any]] = {}
    extra_d_features_out: list[dict[str, Any]] = []
    audit_stats: list[dict[str, Any]] = []
    errors_out: list[str] = []

    for model, mcfg in per_model_cfg.items():
        p0: list[str] = mcfg["canonical_p0"]
        p0_sha: str = mcfg["p0_sha256"]
        lists_by_k: dict[int, list[str]] = mcfg["lists_by_k"]

        base_bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)
        orig_d_ids = {g.test_id for g in base_bundle.groups}
        union_w6_ids = list(dict.fromkeys([*lists_by_k[8], *lists_by_k[6]]))

        ext_bundle = ensure_bundle_covers_candidates(
            bundle=base_bundle,
            task_markdown=task_md,
            index=idx,
            candidate_ids=union_w6_ids,
            canonical_p0=p0,
        )

        # Extract structural features for any out-of-D W6 candidate so T12c has 100% coverage
        if any(cid not in orig_d_ids for cid in union_w6_ids):
            f_rows, _ = extract_d_layer_structural_features(
                index=idx,
                bundle=ext_bundle,
                task_markdown=task_md,
                canonical_p0=p0,
                model_profile=model,
            )
            for fr in f_rows:
                if str(fr["test_id"]) not in orig_d_ids:
                    extra_d_features_out.append({**fr, "task_id": tid, "tree_sha256": idx.tree_sha256})

        # Extract T8 structural facts & refs across all union W6 candidates
        sf_rows, sf_refs = extract_task_structural_facts(
            workspace_dir=ws,
            model_profile=model,
            task_id=tid,
            base_sha=base_sha,
            candidate_test_ids=union_w6_ids,
        )
        sf_by_id = {str(r["test_id"]): r for r in sf_rows}
        refs_by_id = {str(r["ref_id"]): r for r in sf_refs}
        fact_refs_out.update(refs_by_id)

        for var_tag, ranker_name, k_val, inc_e4 in VARIANT_SPECS:
            req_ids = lists_by_k[k_val]
            lpair = render_location_pair(
                index=idx,
                bundle=ext_bundle,
                canonical_p0=p0,
                max_groups=max(k_val, len(req_ids), 1),
                max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                ordered_candidate_ids=req_ids,
                include_prep_fixture_scope=inc_e4,
            )
            if lpair.audit_errors:
                errors_out.append(f"{var_tag}:{model}:{tid}:lpair_audit:{lpair.audit_errors[:2]}")
            l_val_errs = validate_location_relation_payload(
                json.loads(lpair.l_json),
                json.loads(lpair.s_json),
                ws,
                max_groups=max(k_val, 1),
            )
            if l_val_errs:
                errors_out.append(f"{var_tag}:{model}:{tid}:schema_val:{l_val_errs[:2]}")

            disp_ids = list(lpair.displayed_candidate_ids)
            cmp_b = build_task_candidate_comparisons(
                model=model,
                task_id=tid,
                base_sha=base_sha,
                displayed_candidate_ids=disp_ids,
                facts_by_test_id=sf_by_id,
                fact_refs_by_id=refs_by_id,
            )
            heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
            val_errs = validate_comparison_and_heuristics(
                comparison_bundle=cmp_b,
                heuristics_bundle=heur_b,
                displayed_count=len(disp_ids),
                expected_base_sha=base_sha,
                fact_refs_by_id=refs_by_id,
                expected_model=model,
                expected_task_id=tid,
                displayed_candidate_ids=disp_ids,
            )
            if val_errs:
                errors_out.append(f"{var_tag}:{model}:{tid}:t9a2_val:{val_errs[:2]}")

            cmp_bundle = {
                **cmp_b,
                "ranker": ranker_name,
                "k": k_val,
                "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                "locations_sha256": lpair.locations_sha256,
            }
            heur_bundle = {
                **heur_b,
                "ranker": ranker_name,
                "k": k_val,
                "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                "locations_sha256": lpair.locations_sha256,
            }

            five_res = render_five_arm_evidence_blocks(
                model=model,
                task_id=tid,
                ranker=ranker_name,
                k=k_val,
                locations=list(lpair.locations),
                base_relations=list(lpair.relations),
                comparison_bundle=cmp_bundle,
                heuristics_bundle=heur_bundle,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
                max_questions=DEFAULT_MAX_QUESTIONS,
            )
            if five_res.audit_errors:
                errors_out.append(f"{var_tag}:{model}:{tid}:five_arm:{five_res.audit_errors[:2]}")

            t9d_chk = audit_single_config_bytes(
                arm_texts=five_res.arm_texts,
                expected_locations=list(lpair.locations),
                expected_locations_sha256=lpair.locations_sha256,
                displayed_candidate_ids=disp_ids,
                base_relations=list(lpair.relations),
                comparison_bundle=cmp_bundle,
                heuristics_bundle=heur_bundle,
                fact_refs_by_id=refs_by_id,
                model=model,
                task_id=tid,
                ranker=ranker_name,
                k=k_val,
                total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
                max_questions=DEFAULT_MAX_QUESTIONS,
            )
            if t9d_chk["errors"]:
                errors_out.append(f"{var_tag}:{model}:{tid}:t9d:{t9d_chk['errors'][:2]}")

            # Inspect actually packed relations inside `five_res.arm_texts["S"]` (`<= 5,120 B` base S block)
            s_packed_rels: list[dict[str, Any]] = []
            if five_res.arm_texts["S"]:
                s_json_str = five_res.arm_texts["S"].split("```json\n", 1)[1].split("\n```", 1)[0]
                s_packed_rels = list(json.loads(s_json_str).get("relations") or [])

            prep_packed = [r for r in s_packed_rels if r.get("category") == "05_PREP_FIXTURE_SCOPE"]
            cross_conftest = sum(
                1
                for r in prep_packed
                if r.get("prep_kind") == "fixture_definition" and "conftest.py" in str(r["refs"][0]["path"])
            )
            audit_stats.append(
                {
                    "variant": var_tag,
                    "model": model,
                    "task_id": tid,
                    "displayed_count": len(disp_ids),
                    "s_bytes": five_res.arm_bytes["S"],
                    "s_repo_bytes": five_res.arm_bytes["S+Repo"],
                    "s_repo_cs_bytes": five_res.arm_bytes["S+Repo+CS"],
                    "packed_01_02_count": sum(
                        1 for r in s_packed_rels if r.get("category") in ("01_CALL_ARGS", "02_RESULT_ASSERTION")
                    ),
                    "packed_05_prep_count": len(prep_packed),
                    "packed_05_fixture_count": sum(1 for r in prep_packed if r.get("prep_kind") == "fixture_definition"),
                    "packed_05_conftest_count": cross_conftest,
                    "packed_05_setup_count": sum(1 for r in prep_packed if r.get("prep_kind") == "class_setup"),
                    "packed_05_mock_count": sum(1 for r in prep_packed if r.get("prep_kind") == "mock_target"),
                }
            )

            manifests_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "renderer_version": CONSTRAINT_RENDERER_VERSION,
                        "model": model,
                        "task_id": tid,
                        "ranker": ranker_name,
                        "k": k_val,
                        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                        "base_s_max_bytes": DEFAULT_BASE_S_MAX_BYTES,
                        "base_sha": base_sha,
                        "tree_sha256": idx.tree_sha256,
                        "task_md_sha256": tmd_sha,
                        "p0_sha256": p0_sha,
                        "locations_sha256": five_res.locations_sha256,
                        "base_relations_sha256": five_res.base_relations_sha256,
                        "displayed_candidate_ids": disp_ids,
                        "arm_bytes": five_res.arm_bytes,
                        "arm_sha256": five_res.arm_sha256,
                        "section_offsets": five_res.section_offsets,
                        "rendered_repo_facts": five_res.rendered_repo_facts,
                        "rendered_cs_questions": five_res.rendered_cs_questions,
                        "audit_errors": five_res.audit_errors,
                    },
                }
            )
            arms_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "model": model,
                        "task_id": tid,
                        "ranker": ranker_name,
                        "k": k_val,
                        "arm_texts": five_res.arm_texts,
                        "arm_sha256": five_res.arm_sha256,
                    },
                }
            )

    return {
        "task_id": tid,
        "manifests": manifests_out,
        "arms": arms_out,
        "fact_refs": fact_refs_out,
        "extra_d_features": extra_d_features_out,
        "audit_stats": audit_stats,
        "errors": errors_out,
    }


def prepare_all_w6_stage2_bundles(
    *,
    output_root: Path = DEFAULT_W6_STAGE2_ROOT,
    workers: int = 16,
) -> dict[str, Any]:
    """Build & T9d-audit all 4 W6 Stage-2 material bundles (`W6_8_S`, `W6_6_S`, `W6_8_S_E4`, `W6_6_S_E4`) offline (`0` LLM calls)."""
    if sha256_file(SEALED_W6_LISTS_JSONL) != EXPECTED_SEALED_W6_SHA256:
        raise RuntimeError("Sealed W6 Top-N lists SHA-256 mismatch!")
    if sha256_file(FROZEN_SANITIZED_GATE_CSV) != EXPECTED_GATE_CSV_SHA256:
        raise RuntimeError("Frozen sanitized T13c gate CSV SHA-256 mismatch!")

    w6_lists: dict[tuple[str, str, int], list[str]] = {}
    for ln in SEALED_W6_LISTS_JSONL.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            kv = int(r["n_budget"])
            if kv in (6, 8):
                dedup: list[str] = []
                seen: set[str] = set()
                for cid in list(r["displayed_ids"]):
                    if cid not in seen:
                        seen.add(cid)
                        dedup.append(cid)
                w6_lists[(str(r["model"]), str(r["task_id"]), kv)] = dedup

    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    tdir_by_tid: dict[str, Path] = {}
    bsha_by_tid: dict[str, str] = {}
    splits_by_tid: dict[str, str] = {}
    for m in MODELS:
        m_s1 = DEFAULT_STAGE1_ROOT / m
        seals_by_m[m] = {
            str(r["task_id"]): r
            for r in (
                json.loads(ln)
                for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            )
        }
        for sub, sname in (("train157__A_stage1", "train_pos157"), ("train_neg40__A_stage1", "train_neg40")):
            for tgt in read_json(m_s1 / sub / "plan.json").get("targets") or []:
                tid = str(tgt["task_id"])
                tdir_by_tid.setdefault(tid, Path(tgt["task_dir"]))
                splits_by_tid.setdefault(tid, sname)
                if not bsha_by_tid.get(tid):
                    srec = seals_by_m[m].get(tid) or {}
                    bsha_by_tid[tid] = str(srec.get("base_sha") or tgt.get("base_sha") or "")

    jobs = []
    for tid in sorted(tdir_by_tid.keys()):
        pm_cfg: dict[str, Any] = {}
        for m in MODELS:
            srec = seals_by_m[m].get(tid)
            if not srec or not srec.get("sealed"):
                continue
            p0 = list(srec.get("canonical_p0") or [])
            p0_sha = hashlib.sha256(json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            pm_cfg[m] = {
                "canonical_p0": p0,
                "p0_sha256": p0_sha,
                "lists_by_k": {
                    8: w6_lists[(m, tid, 8)],
                    6: w6_lists[(m, tid, 6)],
                },
            }
        if pm_cfg:
            jobs.append((tid, str(tdir_by_tid[tid]), bsha_by_tid[tid], pm_cfg, str(DEFAULT_SOURCE_INDEX_CACHE)))

    with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        worker_outs = list(pool.map(_render_task_all_w6_variants_worker, jobs))

    all_errors = [e for wo in worker_outs for e in wo["errors"]]
    if all_errors:
        raise RuntimeError(f"W6 five-arm + T9d render audit failed ({len(all_errors)} errors): {all_errors[:5]}")

    shared_dir = output_root / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)

    # 1. Write merged `fact-refs.jsonl` and augmented `w6-public-features.jsonl`
    all_refs: dict[str, dict[str, Any]] = {}
    extra_feats: list[dict[str, Any]] = []
    for wo in worker_outs:
        all_refs.update(wo["fact_refs"])
        extra_feats.extend(wo["extra_d_features"])

    fact_refs_path = shared_dir / "fact-refs.jsonl"
    with fact_refs_path.open("w", encoding="utf-8") as fh:
        for rid in sorted(all_refs.keys()):
            fh.write(json.dumps(all_refs[rid], ensure_ascii=False, sort_keys=True) + "\n")

    w6_pub_feats_path = shared_dir / "w6-public-features.jsonl"
    seen_feat_keys: set[tuple[str, str, str]] = set()
    with w6_pub_feats_path.open("w", encoding="utf-8") as out_f:
        with DEFAULT_PUBLIC_FEATURES.open("r", encoding="utf-8") as in_f:
            for ln in in_f:
                if ln.strip():
                    o = json.loads(ln)
                    seen_feat_keys.add((str(o["model_profile"]), str(o["task_id"]), str(o["test_id"])))
                    out_f.write(ln if ln.endswith("\n") else (ln + "\n"))
        added_extra_feats = 0
        for fr in extra_feats:
            fk = (str(fr["model_profile"]), str(fr["task_id"]), str(fr["test_id"]))
            if fk not in seen_feat_keys:
                seen_feat_keys.add(fk)
                added_extra_feats += 1
                out_f.write(json.dumps(fr, ensure_ascii=False, sort_keys=True) + "\n")

    # 2. Summarize `S` vs `S+E4` (`05_PREP_FIXTURE_SCOPE`) render audit across all 393 records
    stats_by_var: dict[str, list[dict[str, Any]]] = defaultdict(list)
    s_01_02_map: dict[tuple[str, str, int], int] = {}
    for wo in worker_outs:
        for st in wo["audit_stats"]:
            stats_by_var[st["variant"]].append(st)
            if st["variant"] in ("W6_8_S", "W6_6_S"):
                kv = 8 if "8" in st["variant"] else 6
                s_01_02_map[(st["model"], st["task_id"], kv)] = st["packed_01_02_count"]

    var_audit_summary: dict[str, Any] = {}
    for var_tag, _, k_val, inc_e4 in VARIANT_SPECS:
        rows_v = stats_by_var[var_tag]
        crowded_01_02 = 0
        if inc_e4:
            for r in rows_v:
                base_c = s_01_02_map.get((r["model"], r["task_id"], k_val), 0)
                if r["packed_01_02_count"] < base_c:
                    crowded_01_02 += 1
        var_audit_summary[var_tag] = {
            "records": len(rows_v),
            "avg_s_bytes": round(sum(r["s_bytes"] for r in rows_v) / len(rows_v), 1),
            "avg_s_repo_cs_bytes": round(sum(r["s_repo_cs_bytes"] for r in rows_v) / len(rows_v), 1),
            "max_s_repo_cs_bytes": max(r["s_repo_cs_bytes"] for r in rows_v),
            "total_packed_01_02_relations": sum(r["packed_01_02_count"] for r in rows_v),
            "crowded_out_01_02_tasks": crowded_01_02,
            "tasks_with_05_prep": sum(1 for r in rows_v if r["packed_05_prep_count"] > 0),
            "total_05_prep_relations": sum(r["packed_05_prep_count"] for r in rows_v),
            "total_05_fixture_definitions": sum(r["packed_05_fixture_count"] for r in rows_v),
            "total_05_cross_conftest_fixtures": sum(r["packed_05_conftest_count"] for r in rows_v),
            "total_05_class_setups": sum(r["packed_05_setup_count"] for r in rows_v),
            "total_05_mock_targets": sum(r["packed_05_mock_count"] for r in rows_v),
        }

    # 3. Assemble & preflight `v52-plan.json` per `(variant, model)` + deterministic 4-task (`2 pos + 2 neg`) smoke set
    gate_trig_by_m: dict[str, list[str]] = defaultdict(list)
    with FROZEN_SANITIZED_GATE_CSV.open("r", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row["triggered"] == "True":
                gate_trig_by_m[row["model"]].append(row["task_id"])

    # Pick 2 triggered pos + 2 triggered neg shared by DS & GLM that carry cross-file conftest E4 pointers
    common_trig = sorted(set(gate_trig_by_m["deepseek-flash"]) & set(gate_trig_by_m["glm-5-3-flash"]))
    e4_conftest_by_tid = Counter()
    for r in stats_by_var["W6_8_S_E4"]:
        if r["packed_05_conftest_count"] > 0:
            e4_conftest_by_tid[r["task_id"]] += r["packed_05_conftest_count"]

    common_pos = sorted(
        [t for t in common_trig if splits_by_tid.get(t) == "train_pos157"],
        key=lambda t: (-e4_conftest_by_tid[t], t),
    )
    common_neg = sorted(
        [t for t in common_trig if splits_by_tid.get(t) == "train_neg40"],
        key=lambda t: (-e4_conftest_by_tid[t], t),
    )
    smoke_4_ids = common_pos[:2] + common_neg[:2]
    smoke_ids_path = shared_dir / "smoke-4-pilot-ids.json"
    write_json(smoke_ids_path, smoke_4_ids)

    preflight_by_variant: dict[str, Any] = {}
    for var_tag, ranker_name, k_val, inc_e4 in VARIANT_SPECS:
        v_dir = output_root / "materials" / var_tag
        v_dir.mkdir(parents=True, exist_ok=True)
        man_p = v_dir / "prompt-manifest.jsonl"
        arms_p = v_dir / "arms-text.jsonl"
        with man_p.open("w", encoding="utf-8") as fm, arms_p.open("w", encoding="utf-8") as fa:
            for wo in worker_outs:
                for m_entry in wo["manifests"]:
                    if m_entry["variant"] == var_tag:
                        fm.write(json.dumps(m_entry["record"], ensure_ascii=False, sort_keys=True) + "\n")
                for a_entry in wo["arms"]:
                    if a_entry["variant"] == var_tag:
                        fa.write(json.dumps(a_entry["record"], ensure_ascii=False, sort_keys=True) + "\n")

        t9d_p = v_dir / "delivery-audit-v3.json"
        write_json(
            t9d_p,
            {
                "schema": "v515-t9d-delivery-audit-v3",
                "created_at": now_utc(),
                "variant": var_tag,
                "ranker": ranker_name,
                "k": k_val,
                "include_prep_fixture_scope": inc_e4,
                "passed": True,
                "audited_configs": len(stats_by_var[var_tag]),
                "failed_configs": 0,
                "arms_text_sha256": sha256_file(arms_p),
                "prompt_manifest_sha256": sha256_file(man_p),
            },
        )

        preflight_by_variant[var_tag] = {}
        for m in MODELS:
            m_mat_dir = v_dir / m
            prepare_v52_single_arm_materials(
                stage1_model_root=DEFAULT_STAGE1_ROOT / m,
                prompt_manifest_jsonl=man_p,
                arms_text_jsonl=arms_p,
                t9d_audit_json=t9d_p,
                sanitized_v52_gate_csv=FROZEN_SANITIZED_GATE_CSV,
                output_dir=m_mat_dir,
                model_profile=m,
                fact_refs_jsonl=fact_refs_path,
                ranker=ranker_name,
                k=k_val,
                include_prep_fixture_scope_hint=inc_e4,
            )
            pre_full = preflight_v52_single_arm_run(
                plan_path=m_mat_dir / "v52-plan.json",
                pilot_ids_path=m_mat_dir / "pilot-ids.json",
                model_profile=m,
                max_runs=110,
                max_parallel=4,
                slot_base=(10 if m == "deepseek-flash" else 30),
                require_credentials=True,
            )
            pre_smoke = preflight_v52_single_arm_run(
                plan_path=m_mat_dir / "v52-plan.json",
                pilot_ids_path=smoke_ids_path,
                model_profile=m,
                max_runs=10,
                max_parallel=2,
                slot_base=(10 if m == "deepseek-flash" else 30),
                require_credentials=True,
            )
            preflight_by_variant[var_tag][m] = {
                "plan_path": str(m_mat_dir / "v52-plan.json"),
                "plan_sha256": pre_full["plan_sha256"],
                "pilot_ids_path": str(m_mat_dir / "pilot-ids.json"),
                "pilot_ids_sha256": pre_full["pilot_ids_sha256"],
                "planned_runs": pre_full["planned_unique_physical_runs"],
                "full_preflight": pre_full["status"],
                "smoke_preflight": pre_smoke["status"],
            }

    audit_report = {
        "schema": "v52-w6-s-e4-render-and-preflight-audit-v1",
        "created_at": now_utc(),
        "overall_status": "PASS",
        "live_model_calls_made": 0,
        "five_arm_configs_audited": sum(len(v) for v in stats_by_var.values()),
        "t9d_failed_configs": 0,
        "extra_out_of_d_structural_features_added": added_extra_feats,
        "w6_public_features_jsonl": str(w6_pub_feats_path),
        "smoke_4_pilot_ids": smoke_4_ids,
        "smoke_4_pilot_ids_path": str(smoke_ids_path),
        "variant_render_summary": var_audit_summary,
        "preflight_by_variant": preflight_by_variant,
    }
    write_json(output_root / "w6-stage2-preflight-audit.json", audit_report)
    write_json(TOPN_ANALYSIS_DIR / "w6-s-e4-render-audit.json", audit_report)
    return audit_report


def evaluate_w6_stage2_suite(
    *,
    stage2_root: Path = DEFAULT_W6_STAGE2_ROOT,
    variants_to_eval: list[str] | None = None,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Evaluate completed `W6` Stage-2 variants against `A_Native_P0` and sealed `B0_8_S` (`E_T13c_Live_v52_Full`)."""
    out_dir = output_dir or (TOPN_ANALYSIS_DIR / "stage2-live-eval")
    out_dir.mkdir(parents=True, exist_ok=True)

    raw_labels = read_json(DEFAULT_TRAIN_LABELS)
    labels_map = raw_labels.get("labels", raw_labels)
    with (DEFAULT_PHASE0_DIR / "v52-diag-metadata.csv").open("r", encoding="utf-8") as fh:
        diag_by_mt = {(r["model"], r["task_id"]): r for r in csv.DictReader(fh)}

    t10b_by_mt: dict[tuple[str, str], dict[str, Any]] = {}
    for m in MODELS:
        with (DEFAULT_SEALED_DIR / m / "paired-runs.jsonl").open("r", encoding="utf-8") as fh:
            for ln in fh:
                if ln.strip():
                    o = json.loads(ln)
                    t10b_by_mt[(m, o["task_id"])] = o

    # Load sealed historical B0@8 (`E_T13c_Live_v52_Full`)
    runs_by_sys_mt: dict[str, dict[tuple[str, str], dict[str, Any]]] = {"B0_8_S": {}}
    for m in MODELS:
        b0_rf = FROZEN_T13C_ROOT / "runs" / m / "v52-runs.jsonl"
        for ln in b0_rf.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                runs_by_sys_mt["B0_8_S"][(m, o["task_id"])] = o

    cand_vars = variants_to_eval or [
        *[v[0] for v in VARIANT_SPECS],
        "W6_8_S_E4_ND",
        "W6_6_S_E4_ND",
    ]
    active_variants: list[str] = []
    for vtag in cand_vars:
        if all((stage2_root / "runs" / vtag / m / "v52-runs.jsonl").is_file() for m in MODELS):
            active_variants.append(vtag)
            runs_by_sys_mt[vtag] = {}
            for m in MODELS:
                rf = stage2_root / "runs" / vtag / m / "v52-runs.jsonl"
                for ln in rf.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        runs_by_sys_mt[vtag][(m, o["task_id"])] = o

    systems = ["A_Native_P0", "B_SameTrigger_R", "B0_8_S", *active_variants]
    t12c_v2_targets = [v for v in ("B0_8_S", "W6_8_S", "W6_8_S_E4_ND", "W6_6_S_E4_ND") if v in ("B0_8_S", *active_variants)]
    w6_pub_f = stage2_root / "shared" / "w6-public-features.jsonl"
    if t12c_v2_targets and w6_pub_f.is_file():
        d_feats_mt: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
        tree_tid: dict[str, str] = {}
        for ln in w6_pub_f.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                o = json.loads(ln)
                d_feats_mt[(str(o["model_profile"]), str(o["task_id"]))][str(o["test_id"])] = o
                if o.get("tree_sha256"):
                    tree_tid[str(o["task_id"])] = str(o["tree_sha256"])

        tdirs_map: dict[str, Path] = {}
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            for tgt in read_json(DEFAULT_STAGE1_ROOT / "deepseek-flash" / sub / "plan.json").get("targets") or []:
                tdirs_map[str(tgt["task_id"])] = Path(tgt["task_dir"])

        man_by_v_mt: dict[str, dict[tuple[str, str], dict[str, Any]]] = defaultdict(dict)
        if DEFAULT_PROMPT_MANIFEST.is_file():
            for ln in DEFAULT_PROMPT_MANIFEST.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    o = json.loads(ln)
                    if o.get("ranker") == "B0" and int(o.get("k") or 0) == 8:
                        man_by_v_mt["B0_8_S"][(str(o["model"]), str(o["task_id"]))] = o
        for vtag in active_variants:
            mp = stage2_root / "materials" / vtag / "prompt-manifest.jsonl"
            if mp.is_file():
                for ln in mp.read_text(encoding="utf-8").splitlines():
                    if ln.strip():
                        o = json.loads(ln)
                        man_by_v_mt[vtag][(str(o["model"]), str(o["task_id"]))] = o

        for base_v in t12c_v2_targets:
            v2_tag = f"{base_v}_T12cV2"
            runs_by_sys_mt[v2_tag] = {}
            for (m_k, tid_k), r_orig in runs_by_sys_mt[base_v].items():
                p0_l = list(r_orig["canonical_p0"])
                p0_s = set(p0_l)
                a_rec = r_orig["arms"][V52_SINGLE_ARM]
                v_add = list(a_rec.get("valid_add_structured_only") or [])
                v_rem = list(a_rec.get("valid_remove") or [])
                s_adds = list(a_rec.get("structured_add") or [])
                s_rems = list(a_rec.get("structured_remove") or [])
                if a_rec.get("failure_reason") and "json_parse_error" in str(a_rec.get("failure_reason")):
                    for cand_f in (
                        stage2_root / "runs-delta" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        stage2_root / "runs" / base_v / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        stage2_root / "runs/W6_8_S" / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                        FROZEN_T13C_ROOT / "runs" / m_k / "runs" / tid_k / f"arm_{V52_SINGLE_ARM}/output/final-response.txt",
                    ):
                        if cand_f.is_file():
                            doc, err = parse_v52_structured_delta(cand_f.read_text(encoding="utf-8", errors="replace"))
                            if doc and not err:
                                s_adds = doc["structured_add"]
                                s_rems = doc["structured_remove"]
                                v_add = [x for x in doc["add"] if x not in p0_s]
                                v_rem = [x for x in doc["remove"] if x in p0_s]
                                break
                man_rec = man_by_v_mt[base_v].get((m_k, tid_k)) or {}
                disp_ids = list(man_rec.get("displayed_candidate_ids") or [])
                disp_set = set(disp_ids)
                kept_adds: set[str] = set()
                if v_add and tid_k in tdirs_map:
                    tdir_k = tdirs_map[tid_k]
                    tmd_k = (tdir_k / "experiment-inputs/task.md").read_text(encoding="utf-8")
                    s_idx_k = load_cached_source_index_payload(
                        tree_sha256=tree_tid.get(tid_k, ""),
                        workspace_dir=tdir_k / "workspace",
                        cache_dir=DEFAULT_SOURCE_INDEX_CACHE,
                    )
                    _, vds = verify_candidate_additions(
                        canonical_p0=p0_l,
                        valid_add=v_add,
                        task_clues=extract_task_clues(tmd_k),
                        d_features_by_id=d_feats_mt[(m_k, tid_k)],
                        displayed_candidate_ids=disp_ids,
                        rendered_repo_facts=list(man_rec.get("rendered_repo_facts") or []),
                        source_index=s_idx_k,
                        batch_threshold=1,
                        same_file_cluster_min=2,
                    )
                    rt_map = {str(x["test_id"]): str(x["reason_type"]) for x in s_adds}
                    for vd in vds:
                        if not vd.direct_target_binding:
                            continue
                        if rt_map.get(vd.test_id) == "test_or_env_maintenance":
                            continue
                        if len(p0_s) > 0 and (not vd.specific_contract_coupling or not (vd.in_top8_displayed or vd.in_d_pool)):
                            continue
                        if vd.redundant_same_file_sibling and not vd.in_top8_displayed:
                            continue
                        kept_adds.add(vd.test_id)
                raw_rems = set(v_rem) & p0_s
                ct_map = {str(x["test_id"]): str(x.get("counterevidence_type") or "") for x in s_rems}
                if len(raw_rems) == len(p0_s) and len(p0_s) >= 10:
                    kept_rems = raw_rems
                else:
                    kept_rems = {
                        cid
                        for cid in raw_rems
                        if cid in disp_set
                        and not (
                            ct_map.get(cid) == "scope_or_target_mismatch"
                            and bool(d_feats_mt[(m_k, tid_k)].get(cid, {}).get("ep_symbol_call"))
                        )
                    }
                p1_v2 = sorted((p0_s - kept_rems) | kept_adds)
                runs_by_sys_mt[v2_tag][(m_k, tid_k)] = {
                    **r_orig,
                    "arms": {V52_SINGLE_ARM: {**a_rec, "p1": p1_v2}},
                }
            systems.append(v2_tag)
    main_rows: list[dict[str, Any]] = []
    contrast_rows: list[dict[str, Any]] = []
    eng_by_var_model: dict[str, Any] = {}

    for vtag in ["B0_8_S", *active_variants]:
        eng_by_var_model[vtag] = {}
        for m in MODELS:
            in_tok = cached_tok = out_tok = turns = parse_ok = t12c_rej = 0
            fails: Counter[str] = Counter()
            elapsed_sum = 0.0
            v_map = runs_by_sys_mt[vtag]
            m_items = [row for (mm, _), row in v_map.items() if mm == m]
            for row in m_items:
                rec = row["arms"][V52_SINGLE_ARM]
                if rec.get("failure_reason"):
                    fails[str(rec["failure_reason"])] += 1
                else:
                    parse_ok += 1
                t12c_rej += len(rec.get("t12c_rejected_add") or [])
                elapsed_sum += float(rec.get("elapsed_seconds") or 0.0)
                u = rec.get("usage") or {}
                if u.get("usage_status") == "COMPLETE":
                    in_tok += int(u["input_tokens"])
                    cached_tok += int(u["cached_input_tokens"])
                    out_tok += int(u["output_tokens"])
                    turns += int(u.get("turn_count") or 0)
            r_in, r_cache, r_out = RATES_PER_1M[m]
            est_usd = ((in_tok - cached_tok) * r_in + cached_tok * r_cache + out_tok * r_out) / 1_000_000.0
            eng_by_var_model[vtag][m] = {
                "runs": len(m_items),
                "parse_ok": parse_ok,
                "failures": dict(fails),
                "t12c_rejected_add": t12c_rej,
                "turns_total": turns,
                "input_tokens": in_tok,
                "cached_input_tokens": cached_tok,
                "output_tokens": out_tok,
                "est_usd_reference": round(est_usd, 4),
                "mean_elapsed_sec": round(elapsed_sum / max(1, len(m_items)), 2),
            }

    for m in MODELS:
        ds_pos_tids = {
            tid_d
            for (md, tid_d), dgd in diag_by_mt.items()
            if md == "deepseek-flash" and dgd["dataset"] == "train_pos157" and dgd["is_zero_target_pos"] != "True"
        }

        def _pred_for(sname: str, tid: str) -> tuple[set[str], bool]:
            p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
            is_trig = (m, tid) in runs_by_sys_mt["B0_8_S"]
            if sname == "A_Native_P0":
                return p0_s, False
            if sname == "B_SameTrigger_R":
                return (set(t10b_by_mt[(m, tid)]["arms"]["R"]["p1"]) if is_trig else p0_s), is_trig
            rmap = runs_by_sys_mt[sname]
            if (m, tid) not in rmap:
                return p0_s, False
            return set(rmap[(m, tid)]["arms"][V52_SINGLE_ARM]["p1"]), True

        f1_by_sys: dict[str, dict[str, float]] = {}
        for sname in systems:
            f1_sum = f2_sum = p_sum = r_sum = 0.0
            tp_tot = fp_tot = fn_tot = 0
            fn_rec = tp_lost = fp_add = fp_rem = max_fp_add = 0
            exact_p0 = exact_dmg = 0
            neg_tot = neg_clean = neg_dmg = 0
            woken_cnt = eval_cnt = 0
            per_tid_f1: dict[str, float] = {}

            for (mm, tid), dg in sorted(diag_by_mt.items()):
                if mm != m or dg["is_zero_target_pos"] == "True":
                    continue
                is_neg = dg["dataset"] == "train_neg40"
                p0_s = set(t10b_by_mt[(m, tid)].get("canonical_p0") or [])
                p1_s, woken = _pred_for(sname, tid)
                eval_cnt += 1
                if woken:
                    woken_cnt += 1

                if is_neg:
                    neg_tot += 1
                    if len(p1_s) == 0:
                        neg_clean += 1
                    if len(p0_s) == 0 and len(p1_s) > 0:
                        neg_dmg += 1
                    continue

                lv = labels_map[tid]
                g_s = set(lv["gold_testcases"] if isinstance(lv, dict) else lv)
                _, _, p0_f1, _, _, _, _ = _set_prf(p0_s, g_s)
                p1_p, p1_r, p1_f1, p1_f2, tp, fp, fn = _set_prf(p1_s, g_s)
                f1_sum += p1_f1
                f2_sum += p1_f2
                p_sum += p1_p
                r_sum += p1_r
                tp_tot += tp
                fp_tot += fp
                fn_tot += fn
                added = p1_s - p0_s
                removed = p0_s - p1_s
                a_tp = len(added & g_s)
                a_fp = len(added - g_s)
                fn_rec += a_tp
                fp_add += a_fp
                tp_lost += len(removed & g_s)
                fp_rem += len(removed - g_s)
                if a_fp > max_fp_add:
                    max_fp_add = a_fp
                if p0_f1 >= 1.0 - 1e-9:
                    exact_p0 += 1
                    if p1_f1 < 1.0 - 1e-9:
                        exact_dmg += 1
                per_tid_f1[tid] = 100.0 * p1_f1

            if m == "glm-5-3-flash":
                for miss_tid in sorted(ds_pos_tids - set(per_tid_f1.keys())):
                    lv_m = labels_map[miss_tid]
                    g_m = set(lv_m["gold_testcases"] if isinstance(lv_m, dict) else lv_m)
                    fn_tot += len(g_m)
                    per_tid_f1[miss_tid] = 0.0

            f1_by_sys[sname] = per_tid_f1
            pos_denom = 156
            micro_f1 = (200.0 * tp_tot / (2 * tp_tot + fp_tot + fn_tot)) if (2 * tp_tot + fp_tot + fn_tot) else 0.0
            add_tot = fn_rec + fp_add
            p0_neg_base = 30 if m == "deepseek-flash" else 27
            neg_net_loss_vs_p0 = p0_neg_base - neg_clean
            dmg_pct = round(100.0 * exact_dmg / max(1, exact_p0), 2)
            main_rows.append(
                {
                    "model": m,
                    "system": sname,
                    "pos_denom": pos_denom,
                    "woken_tasks": woken_cnt,
                    "macro_f1_pct": round(100.0 * f1_sum / pos_denom, 4),
                    "micro_f1_pct": round(micro_f1, 4),
                    "macro_f2_pct": round(100.0 * f2_sum / pos_denom, 4),
                    "macro_prec_pct": round(100.0 * p_sum / pos_denom, 4),
                    "macro_rec_pct": round(100.0 * r_sum / pos_denom, 4),
                    "TP": tp_tot,
                    "FP": fp_tot,
                    "FN": fn_tot,
                    "FN_rec": fn_rec,
                    "TP_lost": tp_lost,
                    "FP_add": fp_add,
                    "FP_rem": fp_rem,
                    "added_precision_pct": round(100.0 * fn_rec / add_tot, 2) if add_tot > 0 else 0.0,
                    "exact_p0_damaged": f"{exact_dmg}/{exact_p0}",
                    "damage_rate_pct": dmg_pct,
                    "neg_clean": f"{neg_clean}/{neg_tot}",
                    "neg_net_loss_vs_p0": neg_net_loss_vs_p0,
                    "passes_damage_le_2pct": dmg_pct <= 2.0,
                    "passes_neg_net_loss_le_1": neg_net_loss_vs_p0 <= 1,
                }
            )

        # Pairwise contrasts with 10,000-resample permutation p-value, no_scrapy, and drop_max_pr
        pairs_to_test: list[tuple[str, str]] = []
        for vtag in active_variants:
            pairs_to_test.append((vtag, "B0_8_S"))
            pairs_to_test.append((vtag, "A_Native_P0"))
        if "W6_8_S" in active_variants and "W6_6_S" in active_variants:
            pairs_to_test.append(("W6_8_S", "W6_6_S"))
        if "W6_8_S_E4" in active_variants and "W6_8_S" in active_variants:
            pairs_to_test.append(("W6_8_S_E4", "W6_8_S"))
        if "W6_6_S_E4" in active_variants and "W6_6_S" in active_variants:
            pairs_to_test.append(("W6_6_S_E4", "W6_6_S"))
        if "W6_8_S_E4_ND" in active_variants and "W6_8_S" in active_variants:
            pairs_to_test.append(("W6_8_S_E4_ND", "W6_8_S"))
        if "W6_6_S_E4_ND" in active_variants and "W6_6_S" in active_variants:
            pairs_to_test.append(("W6_6_S_E4_ND", "W6_6_S"))
        if "W6_8_S_E4_ND" in active_variants and "W6_8_S_E4" in active_variants:
            pairs_to_test.append(("W6_8_S_E4_ND", "W6_8_S_E4"))
        if "W6_8_S_E4_ND_T12cV2" in systems:
            for rhs_v2 in ("A_Native_P0", "B0_8_S", "B0_8_S_T12cV2", "W6_8_S_T12cV2", "W6_8_S_E4_ND"):
                if rhs_v2 in systems:
                    pairs_to_test.append(("W6_8_S_E4_ND_T12cV2", rhs_v2))

        for lhs, rhs in pairs_to_test:
            m_l = f1_by_sys[lhs]
            m_r = f1_by_sys[rhs]
            tids_all = sorted(m_l.keys())
            deltas = [m_l[t] - m_r[t] for t in tids_all]
            sig = paired_significance([m_l[t] / 100.0 for t in tids_all], [m_r[t] / 100.0 for t in tids_all])
            ci_lo, ci_hi = _paired_bootstrap_ci(deltas)
            no_scrapy_d = [m_l[t] - m_r[t] for t in tids_all if not t.startswith("scrapy__scrapy__")]
            sorted_d = sorted(deltas)
            drop_max_d = sorted_d[:-1] if len(sorted_d) > 1 else sorted_d
            wtl = sig["wins_ties_losses"]
            contrast_rows.append(
                {
                    "model": m,
                    "lhs": lhs,
                    "rhs": rhs,
                    "tasks": len(tids_all),
                    "delta_macro_f1_pp": round(sum(deltas) / len(deltas), 4),
                    "ci95_lo_pp": round(ci_lo, 4),
                    "ci95_hi_pp": round(ci_hi, 4),
                    "perm_p_two_sided": round(float(sig["paired_permutation_p_two_sided"]), 4),
                    "no_scrapy_delta_pp": round(sum(no_scrapy_d) / max(1, len(no_scrapy_d)), 4),
                    "drop_max_pr_delta_pp": round(sum(drop_max_d) / max(1, len(drop_max_d)), 4),
                    "wins": wtl["wins"],
                    "ties": wtl["ties"],
                    "losses": wtl["losses"],
                }
            )

    _write_csv(out_dir / "w6-stage2-main-metrics.csv", main_rows)
    if contrast_rows:
        _write_csv(out_dir / "w6-stage2-paired-contrasts.csv", contrast_rows)
    summary_doc = {
        "schema": "v52-w6-stage2-live-evaluation-v1",
        "evaluated_at": now_utc(),
        "active_variants": active_variants,
        "engineering_and_cost": eng_by_var_model,
        "main_metrics_policy_156": main_rows,
        "paired_contrasts": contrast_rows,
    }
    write_json(out_dir / "w6-stage2-summary.json", summary_doc)
    return summary_doc


ND_VARIANT_SPECS: tuple[tuple[str, str, int, str], ...] = (
    ("W6_8_S_E4_ND", "W6_S_E4_ND", 8, "W6_8_S"),
    ("W6_6_S_E4_ND", "W6_S_E4_ND", 6, "W6_6_S"),
)


def _render_nd_task_worker(args_tuple: tuple[Any, ...]) -> dict[str, Any]:
    tid, task_dir_str, base_sha, per_model_cfg, cache_dir_str = args_tuple
    tdir = Path(task_dir_str)
    ws = tdir / "workspace"
    tmd_path = tdir / "experiment-inputs/task.md"
    task_md = tmd_path.read_text(encoding="utf-8")
    tmd_sha = sha256_file(tmd_path)
    cdir = Path(cache_dir_str) if cache_dir_str else None
    idx = build_or_load_source_index(ws, cache_dir=cdir, use_disk_cache=(cdir is not None))

    manifests_out: list[dict[str, Any]] = []
    arms_out: list[dict[str, Any]] = []
    audit_stats: list[dict[str, Any]] = []
    errors_out: list[str] = []

    for model, mcfg in per_model_cfg.items():
        p0: list[str] = mcfg["canonical_p0"]
        p0_sha: str = mcfg["p0_sha256"]
        lists_by_k: dict[int, list[str]] = mcfg["lists_by_k"]

        base_bundle = extract_task_evidence(task_id=tid, task_markdown=task_md, index=idx, canonical_p0=p0)
        union_w6_ids = list(dict.fromkeys([*lists_by_k[8], *lists_by_k[6]]))
        ext_bundle = ensure_bundle_covers_candidates(
            bundle=base_bundle,
            task_markdown=task_md,
            index=idx,
            candidate_ids=union_w6_ids,
            canonical_p0=p0,
        )
        sf_rows, sf_refs = extract_task_structural_facts(
            workspace_dir=ws,
            model_profile=model,
            task_id=tid,
            base_sha=base_sha,
            candidate_test_ids=union_w6_ids,
        )
        sf_by_id = {str(r["test_id"]): r for r in sf_rows}
        refs_by_id = {str(r["ref_id"]): r for r in sf_refs}

        for var_tag, ranker_name, k_val, _base_var in ND_VARIANT_SPECS:
            req_ids = lists_by_k[k_val]
            lpair_base = render_location_pair(
                index=idx,
                bundle=ext_bundle,
                canonical_p0=p0,
                max_groups=max(k_val, len(req_ids), 1),
                max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                ordered_candidate_ids=req_ids,
                include_prep_fixture_scope=False,
            )
            lpair_e4 = render_location_pair(
                index=idx,
                bundle=ext_bundle,
                canonical_p0=p0,
                max_groups=max(k_val, len(req_ids), 1),
                max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                ordered_candidate_ids=req_ids,
                include_prep_fixture_scope=True,
            )
            disp_ids = list(lpair_e4.displayed_candidate_ids)
            cmp_b = build_task_candidate_comparisons(
                model=model,
                task_id=tid,
                base_sha=base_sha,
                displayed_candidate_ids=disp_ids,
                facts_by_test_id=sf_by_id,
                fact_refs_by_id=refs_by_id,
            )
            heur_b = build_testing_heuristics(comparison_bundle=cmp_b, fact_refs_by_id=refs_by_id)
            cmp_bundle = {
                **cmp_b,
                "ranker": ranker_name,
                "k": k_val,
                "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                "locations_sha256": lpair_e4.locations_sha256,
            }
            heur_bundle = {
                **heur_b,
                "ranker": ranker_name,
                "k": k_val,
                "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                "locations_sha256": lpair_e4.locations_sha256,
            }
            five_base = render_five_arm_evidence_blocks(
                model=model,
                task_id=tid,
                ranker=ranker_name,
                k=k_val,
                locations=list(lpair_base.locations),
                base_relations=list(lpair_base.relations),
                comparison_bundle=cmp_bundle,
                heuristics_bundle=heur_bundle,
                fact_refs_by_id=refs_by_id,
                total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                base_s_max_bytes=DEFAULT_BASE_S_MAX_BYTES,
                max_questions=DEFAULT_MAX_QUESTIONS,
            )
            base_s_packed: list[dict[str, Any]] = []
            if five_base.arm_texts["S"]:
                base_s_json_str = five_base.arm_texts["S"].split("```json\n", 1)[1].split("\n```", 1)[0]
                base_s_packed = list(json.loads(base_s_json_str).get("relations") or [])
            only_05_prep = [r for r in lpair_e4.relations if r.get("category") == "05_PREP_FIXTURE_SCOPE"]
            nd_base_relations = [*base_s_packed, *only_05_prep]

            base_repo_cnt = len(five_base.rendered_repo_facts)
            base_cs_cnt = len(five_base.rendered_cs_questions)
            slack = max(0, DEFAULT_TOTAL_MAX_BYTES - five_base.arm_bytes["S+Repo+CS"])
            eff_base_s = (
                min(DEFAULT_TOTAL_MAX_BYTES, DEFAULT_BASE_S_MAX_BYTES + slack)
                if only_05_prep
                else DEFAULT_BASE_S_MAX_BYTES
            )

            while True:
                five_res = render_five_arm_evidence_blocks(
                    model=model,
                    task_id=tid,
                    ranker=ranker_name,
                    k=k_val,
                    locations=list(lpair_e4.locations),
                    base_relations=nd_base_relations,
                    comparison_bundle=cmp_bundle,
                    heuristics_bundle=heur_bundle,
                    fact_refs_by_id=refs_by_id,
                    total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                    base_s_max_bytes=eff_base_s,
                    max_questions=DEFAULT_MAX_QUESTIONS,
                )
                if (
                    not five_res.audit_errors
                    and len(five_res.rendered_repo_facts) >= base_repo_cnt
                    and len(five_res.rendered_cs_questions) >= base_cs_cnt
                ):
                    break
                if eff_base_s <= DEFAULT_BASE_S_MAX_BYTES:
                    break
                eff_base_s = max(DEFAULT_BASE_S_MAX_BYTES, eff_base_s - 64)

            t9d_chk = audit_single_config_bytes(
                arm_texts=five_res.arm_texts,
                expected_locations=list(lpair_e4.locations),
                expected_locations_sha256=lpair_e4.locations_sha256,
                displayed_candidate_ids=disp_ids,
                base_relations=nd_base_relations,
                comparison_bundle=cmp_bundle,
                heuristics_bundle=heur_bundle,
                fact_refs_by_id=refs_by_id,
                model=model,
                task_id=tid,
                ranker=ranker_name,
                k=k_val,
                total_max_bytes=DEFAULT_TOTAL_MAX_BYTES,
                base_s_max_bytes=eff_base_s,
                max_questions=DEFAULT_MAX_QUESTIONS,
            )
            if t9d_chk["errors"]:
                errors_out.append(f"{var_tag}:{model}:{tid}:t9d:{t9d_chk['errors'][:2]}")

            s_packed_rels: list[dict[str, Any]] = []
            if five_res.arm_texts["S"]:
                s_json_str = five_res.arm_texts["S"].split("```json\n", 1)[1].split("\n```", 1)[0]
                s_packed_rels = list(json.loads(s_json_str).get("relations") or [])
            prep_packed = [r for r in s_packed_rels if r.get("category") == "05_PREP_FIXTURE_SCOPE"]
            audit_stats.append(
                {
                    "variant": var_tag,
                    "model": model,
                    "task_id": tid,
                    "eff_base_s_max_bytes": eff_base_s,
                    "s_bytes": five_res.arm_bytes["S"],
                    "s_repo_cs_bytes": five_res.arm_bytes["S+Repo+CS"],
                    "packed_05_prep_count": len(prep_packed),
                }
            )
            manifests_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "renderer_version": CONSTRAINT_RENDERER_VERSION,
                        "model": model,
                        "task_id": tid,
                        "ranker": ranker_name,
                        "k": k_val,
                        "max_bytes": DEFAULT_TOTAL_MAX_BYTES,
                        "base_s_max_bytes": eff_base_s,
                        "base_sha": base_sha,
                        "tree_sha256": idx.tree_sha256,
                        "task_md_sha256": tmd_sha,
                        "p0_sha256": p0_sha,
                        "locations_sha256": five_res.locations_sha256,
                        "base_relations_sha256": five_res.base_relations_sha256,
                        "displayed_candidate_ids": disp_ids,
                        "arm_bytes": five_res.arm_bytes,
                        "arm_sha256": five_res.arm_sha256,
                        "section_offsets": five_res.section_offsets,
                        "rendered_repo_facts": five_res.rendered_repo_facts,
                        "rendered_cs_questions": five_res.rendered_cs_questions,
                        "audit_errors": five_res.audit_errors,
                    },
                }
            )
            arms_out.append(
                {
                    "variant": var_tag,
                    "record": {
                        "model": model,
                        "task_id": tid,
                        "ranker": ranker_name,
                        "k": k_val,
                        "arm_texts": five_res.arm_texts,
                        "arm_sha256": five_res.arm_sha256,
                    },
                }
            )

    return {"task_id": tid, "manifests": manifests_out, "arms": arms_out, "audit_stats": audit_stats, "errors": errors_out}


def prepare_nd_w6_stage2_bundles(
    *,
    output_root: Path = DEFAULT_W6_STAGE2_ROOT,
    workers: int = 16,
) -> dict[str, Any]:
    """Prepare strict `no_delta_reuse` + leftover-slack `W6_{8,6}_S_E4_ND` materials without touching `shared/` or base materials."""
    w6_lists: dict[tuple[str, str, int], list[str]] = {}
    for ln in SEALED_W6_LISTS_JSONL.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            r = json.loads(ln)
            kv = int(r["n_budget"])
            if kv in (6, 8):
                w6_lists[(str(r["model"]), str(r["task_id"]), kv)] = list(dict.fromkeys(r["displayed_ids"]))

    seals_by_m: dict[str, dict[str, dict[str, Any]]] = {}
    tdir_by_tid: dict[str, Path] = {}
    bsha_by_tid: dict[str, str] = {}
    for m in MODELS:
        m_s1 = DEFAULT_STAGE1_ROOT / m
        seals_by_m[m] = {
            str(r["task_id"]): r
            for r in (
                json.loads(ln)
                for ln in (m_s1 / "native-train-seals.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            )
        }
        for sub in ("train157__A_stage1", "train_neg40__A_stage1"):
            for tgt in read_json(m_s1 / sub / "plan.json").get("targets") or []:
                tid = str(tgt["task_id"])
                tdir_by_tid.setdefault(tid, Path(tgt["task_dir"]))
                if not bsha_by_tid.get(tid):
                    srec = seals_by_m[m].get(tid) or {}
                    bsha_by_tid[tid] = str(srec.get("base_sha") or tgt.get("base_sha") or "")

    jobs = []
    for tid in sorted(tdir_by_tid.keys()):
        pm_cfg: dict[str, Any] = {}
        for m in MODELS:
            srec = seals_by_m[m].get(tid)
            if not srec or not srec.get("sealed"):
                continue
            p0 = list(srec.get("canonical_p0") or [])
            p0_sha = hashlib.sha256(json.dumps(p0, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            pm_cfg[m] = {"canonical_p0": p0, "p0_sha256": p0_sha, "lists_by_k": {8: w6_lists[(m, tid, 8)], 6: w6_lists[(m, tid, 6)]}}
        if pm_cfg:
            jobs.append((tid, str(tdir_by_tid[tid]), bsha_by_tid[tid], pm_cfg, str(DEFAULT_SOURCE_INDEX_CACHE)))

    with ProcessPoolExecutor(max_workers=min(workers, len(jobs))) as pool:
        worker_outs = list(pool.map(_render_nd_task_worker, jobs))

    all_errors = [e for wo in worker_outs for e in wo["errors"]]
    if all_errors:
        raise RuntimeError(f"ND render + T9d audit failed ({len(all_errors)} errors): {all_errors[:5]}")

    fact_refs_path = output_root / "shared" / "fact-refs.jsonl"
    out_summary: dict[str, Any] = {"schema": "v52-w6-s-e4-nd-preflight-v1", "created_at": now_utc(), "variants": {}}

    for var_tag, ranker_name, k_val, base_var in ND_VARIANT_SPECS:
        v_dir = output_root / "materials" / var_tag
        v_dir.mkdir(parents=True, exist_ok=True)
        man_p = v_dir / "prompt-manifest.jsonl"
        arms_p = v_dir / "arms-text.jsonl"
        with man_p.open("w", encoding="utf-8") as fm, arms_p.open("w", encoding="utf-8") as fa:
            for wo in worker_outs:
                for m_entry in wo["manifests"]:
                    if m_entry["variant"] == var_tag:
                        fm.write(json.dumps(m_entry["record"], ensure_ascii=False, sort_keys=True) + "\n")
                for a_entry in wo["arms"]:
                    if a_entry["variant"] == var_tag:
                        fa.write(json.dumps(a_entry["record"], ensure_ascii=False, sort_keys=True) + "\n")

        v_stats = [st for wo in worker_outs for st in wo["audit_stats"] if st["variant"] == var_tag]
        t9d_p = v_dir / "delivery-audit-v3.json"
        write_json(
            t9d_p,
            {
                "schema": "v515-t9d-delivery-audit-v3",
                "created_at": now_utc(),
                "variant": var_tag,
                "ranker": ranker_name,
                "k": k_val,
                "include_prep_fixture_scope": True,
                "no_delta_reuse": True,
                "passed": True,
                "audited_configs": len(v_stats),
                "failed_configs": 0,
                "arms_text_sha256": sha256_file(arms_p),
                "prompt_manifest_sha256": sha256_file(man_p),
            },
        )

        out_summary["variants"][var_tag] = {
            "tasks_with_05_prep_all": sum(1 for st in v_stats if st["packed_05_prep_count"] > 0),
            "total_05_prep_relations_all": sum(st["packed_05_prep_count"] for st in v_stats),
            "models": {},
        }
        for m in MODELS:
            m_mat_dir = v_dir / m
            nd_plan = prepare_v52_single_arm_materials(
                stage1_model_root=DEFAULT_STAGE1_ROOT / m,
                prompt_manifest_jsonl=man_p,
                arms_text_jsonl=arms_p,
                t9d_audit_json=t9d_p,
                sanitized_v52_gate_csv=FROZEN_SANITIZED_GATE_CSV,
                output_dir=m_mat_dir,
                model_profile=m,
                fact_refs_jsonl=fact_refs_path,
                ranker=ranker_name,
                k=k_val,
                include_prep_fixture_scope_hint=True,
                prep_fixture_scope_no_delta_reuse=True,
            )
            base_plan = read_json(output_root / "materials" / base_var / m / "v52-plan.json")
            base_sha_by_tid = {it["task_id"]: it["prompt_sha256_by_arm"][V52_SINGLE_ARM] for it in base_plan["items"]}
            delta_tids: list[str] = []
            reused_tids: list[str] = []
            for it in nd_plan["items"]:
                tid = it["task_id"]
                if it["prompt_sha256_by_arm"][V52_SINGLE_ARM] != base_sha_by_tid[tid]:
                    delta_tids.append(tid)
                else:
                    reused_tids.append(tid)
            delta_ids_p = m_mat_dir / "delta-pilot-ids.json"
            write_json(delta_ids_p, delta_tids)
            pre_delta = preflight_v52_single_arm_run(
                plan_path=m_mat_dir / "v52-plan.json",
                pilot_ids_path=delta_ids_p,
                model_profile=m,
                max_runs=110,
                max_parallel=2,
                slot_base=(10 if m == "deepseek-flash" else 30),
                require_credentials=True,
            )
            out_summary["variants"][var_tag]["models"][m] = {
                "total_triggered": len(nd_plan["items"]),
                "delta_e4_tasks_to_run": len(delta_tids),
                "byte_identical_no_delta_reused": len(reused_tids),
                "delta_pilot_ids": delta_tids,
                "delta_preflight": pre_delta["status"],
            }
    return out_summary


def compose_nd_w6_stage2_runs(
    *,
    stage2_root: Path = DEFAULT_W6_STAGE2_ROOT,
    variant: str,
    model_profile: str,
) -> dict[str, Any]:
    """Compose complete triggered `v52-runs.jsonl` for `W6_{8,6}_S_E4_ND` from live delta runs + SHA-verified `no_delta_reuse` base runs."""
    spec_map = {v[0]: v[3] for v in ND_VARIANT_SPECS}
    if variant not in spec_map:
        raise ValueError(f"Unknown ND variant: {variant}")
    base_var = spec_map[variant]
    nd_plan = read_json(stage2_root / "materials" / variant / model_profile / "v52-plan.json")
    delta_tids = set(read_json(stage2_root / "materials" / variant / model_profile / "delta-pilot-ids.json"))

    base_runs = {
        json.loads(ln)["task_id"]: json.loads(ln)
        for ln in (stage2_root / "runs" / base_var / model_profile / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }
    delta_runs = {
        json.loads(ln)["task_id"]: json.loads(ln)
        for ln in (stage2_root / "runs-delta" / variant / model_profile / "v52-runs.jsonl").read_text(encoding="utf-8").splitlines()
        if ln.strip()
    }

    out_dir = stage2_root / "runs" / variant / model_profile
    out_dir.mkdir(parents=True, exist_ok=True)
    out_f = out_dir / "v52-runs.jsonl"
    composed_rows: list[dict[str, Any]] = []
    for it in nd_plan["items"]:
        tid = it["task_id"]
        exp_sha = it["prompt_sha256_by_arm"][V52_SINGLE_ARM]
        if tid in delta_tids:
            row = delta_runs[tid]
        else:
            row = base_runs[tid]
        act_sha = row["arms"][V52_SINGLE_ARM]["prompt_sha256"]
        if act_sha != exp_sha:
            raise RuntimeError(f"SHA-256 mismatch composing ({variant}, {model_profile}, {tid}): expected {exp_sha}, got {act_sha}")
        composed_rows.append(row)

    with out_f.open("w", encoding="utf-8") as fh:
        for r in composed_rows:
            fh.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")

    return {
        "variant": variant,
        "model_profile": model_profile,
        "total_composed": len(composed_rows),
        "live_delta_runs": len(delta_tids),
        "sha_verified_no_delta_reused": len(composed_rows) - len(delta_tids),
        "output_jsonl": str(out_f),
    }


def _main() -> int:
    ap = argparse.ArgumentParser(description="v5.2 W6 & S+E4 Stage-2 material builder, auditor, and evaluator")
    ap.add_argument("cmd", choices=("prepare", "prepare-nd", "compose-nd", "evaluate"))
    ap.add_argument("--stage2-root", type=Path, default=DEFAULT_W6_STAGE2_ROOT)
    ap.add_argument("--workers", type=int, default=16)
    ap.add_argument("--output-dir", type=Path, default=None)
    ap.add_argument("--variant", default=None)
    ap.add_argument("--model-profile", default=None)
    args = ap.parse_args()

    if args.cmd == "prepare":
        rep = prepare_all_w6_stage2_bundles(output_root=args.stage2_root, workers=args.workers)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "prepare-nd":
        rep = prepare_nd_w6_stage2_bundles(output_root=args.stage2_root, workers=args.workers)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0
    if args.cmd == "compose-nd":
        if not args.variant or not args.model_profile:
            ap.error("--variant and --model-profile are required for compose-nd")
        rep = compose_nd_w6_stage2_runs(stage2_root=args.stage2_root, variant=args.variant, model_profile=args.model_profile)
        print(json.dumps(rep, indent=2, ensure_ascii=False))
        return 0

    rep = evaluate_w6_stage2_suite(stage2_root=args.stage2_root, output_dir=args.output_dir)
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
