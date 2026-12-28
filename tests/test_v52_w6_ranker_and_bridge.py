"""Offline regression tests for `v52_w6_ranker` (`W6@8` / `W6@6`) and out-of-`D` `StaticFact` render bridge."""
from __future__ import annotations

import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
BATCH_DIR = REPO_ROOT / "sdd-bench/scrapy-sdd/batch"
for _p in (str(REPO_ROOT), str(BATCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from experiment.openspec_routed.v52_w6_ranker import (
    W6_POLICY_NAME,
    build_w6_ordered_candidates,
    fit_w6_policy,
    is_pure_tp_conjunction,
    rank_tiered_review_candidates,
    select_w6_topn_for_width,
)
from public_static_evidence import (  # type: ignore
    build_or_load_source_index,
    ensure_bundle_covers_candidates,
    extract_task_evidence,
    render_location_pair,
    validate_location_relation_payload,
)


def _synthetic_task_entry(repo_fold: str, model_slot: str, fn_id: str) -> dict:
    cands = {
        "tests/test_core.py::test_in_d_hit": {
            "in_orig_d": True,
            "in_eqrrf_d": True,
            "in_p0": False,
            "raw_deep_rank": 1,
            "eqrrf_pool_rank": 2,
            "eqrrf_full_rank": 2,
            "eqrrf_score": 0.045,
            "eqrrf_channels_hit": 3,
            "ch_call_rank": 1,
            "ch_path_rank": 2,
            "ch_kwarg_rank": 999,
            "ch_guard_rank": 999,
            "ch_bm25_rank": 3,
            "b0_add_score": 0.32,
            "b0_rev_score": 0.0,
        },
        "tests/test_core.py::test_eqrrf_only_hit": {
            "in_orig_d": False,
            "in_eqrrf_d": True,
            "in_p0": False,
            "raw_deep_rank": 999,
            "eqrrf_pool_rank": 1,
            "eqrrf_full_rank": 1,
            "eqrrf_score": 0.062,
            "eqrrf_channels_hit": 4,
            "ch_call_rank": 1,
            "ch_path_rank": 1,
            "ch_kwarg_rank": 1,
            "ch_guard_rank": 999,
            "ch_bm25_rank": 2,
            "b0_add_score": 0.01,
            "b0_rev_score": 0.0,
        },
        "tests/test_core.py::test_dead_tail_noise": {
            "in_orig_d": True,
            "in_eqrrf_d": False,
            "in_p0": False,
            "raw_deep_rank": 40,
            "eqrrf_pool_rank": 999,
            "eqrrf_full_rank": 999,
            "eqrrf_score": 0.0,
            "eqrrf_channels_hit": 0,
            "ch_call_rank": 999,
            "ch_path_rank": 999,
            "ch_kwarg_rank": 999,
            "ch_guard_rank": 999,
            "ch_bm25_rank": 999,
            "b0_add_score": 0.0005,
            "b0_rev_score": 0.0,
        },
        "tests/test_core.py::test_p0_tier1_hook_fp": {
            "in_orig_d": True,
            "in_eqrrf_d": True,
            "in_p0": True,
            "qualified_review_hook": True,
            "raw_deep_rank": 3,
            "b0_add_score": 0.0,
            "b0_rev_score": 0.65,
            "a_target_call_match": "callee_leaf_match",
            "b_has_explicit_task_kwarg": False,
        },
        "tests/test_core.py::test_p0_tier2_isolated_fp": {
            "in_orig_d": False,
            "in_eqrrf_d": False,
            "in_p0": True,
            "qualified_review_hook": False,
            "ch_call_rank": 999,
            "raw_deep_rank": 999,
            "b0_add_score": 0.0,
            "b0_rev_score": 0.55,
            "a_target_call_match": "none",
            "b_has_explicit_task_kwarg": False,
        },
        "tests/test_core.py::test_p0_shielded_tp": {
            "in_orig_d": False,
            "in_eqrrf_d": False,
            "in_p0": True,
            "qualified_review_hook": False,
            "ch_call_rank": 999,
            "raw_deep_rank": 999,
            "b0_add_score": 0.0,
            "b0_rev_score": 0.90,
            "a_target_call_match": "exact_prod_binding",
            "b_has_explicit_task_kwarg": True,
        },
        "tests/test_core.py::test_p0_tier1_shielded_tp": {
            "in_orig_d": True,
            "in_eqrrf_d": True,
            "in_p0": True,
            "qualified_review_hook": True,
            "ch_call_rank": 1,
            "raw_deep_rank": 1,
            "b0_add_score": 0.0,
            "b0_rev_score": 0.95,
            "a_target_call_match": "exact_prod_binding",
            "b_has_explicit_task_kwarg": True,
        },
    }
    return {
        "repo_fold": repo_fold,
        "task": {
            "model_slot": model_slot,
            "orig_d_capacity": 4,
            "pr_weight": 0.5,
            "candidates": cands,
        },
        "target": {
            "is_positive": True,
            "fn_candidate_ids": [fn_id],
        },
    }


def test_w6_ranker_tiers_shield_and_width_invariants() -> None:
    fold_entries = [
        _synthetic_task_entry("repo_a", "M_DS", "tests/test_core.py::test_eqrrf_only_hit"),
        _synthetic_task_entry("repo_b", "M_GLM", "tests/test_core.py::test_in_d_hit"),
        _synthetic_task_entry("repo_c", "M_DS", "tests/test_core.py::test_eqrrf_only_hit"),
    ]
    state = fit_w6_policy(fold_entries, widths=(4, 6, 8, 12))
    assert state["name"] == W6_POLICY_NAME

    sample_task = fold_entries[0]["task"]
    assert is_pure_tp_conjunction(sample_task["candidates"]["tests/test_core.py::test_p0_shielded_tp"]) is True

    tiered_rev = rank_tiered_review_candidates(sample_task)
    assert tiered_rev == [
        "tests/test_core.py::test_p0_tier1_hook_fp",
        "tests/test_core.py::test_p0_tier2_isolated_fp",
    ]
    assert "tests/test_core.py::test_p0_shielded_tp" not in tiered_rev
    assert "tests/test_core.py::test_p0_tier1_shielded_tp" not in tiered_rev

    for n_w in (4, 6, 8, 12):
        add_ids, rev_ids = select_w6_topn_for_width(state, sample_task, n_budget=n_w)
        assert len(add_ids) + len(rev_ids) <= n_w
        assert set(add_ids).isdisjoint(set(rev_ids))
        assert "tests/test_core.py::test_p0_shielded_tp" not in rev_ids
        assert "tests/test_core.py::test_p0_tier1_shielded_tp" not in rev_ids
        ordered = build_w6_ordered_candidates(state, sample_task, n_budget=n_w)
        assert ordered == add_ids + rev_ids


def test_out_of_d_render_projection_bridge_preserves_t6a_and_projects_relations(tmp_path: Path) -> None:
    pkg = tmp_path / "mypkg"
    tests_dir = tmp_path / "tests"
    pkg.mkdir()
    tests_dir.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "formatter.py").write_text(
        "def format_record(name: str, strict: bool = False, limit: int = 10) -> str:\n"
        "    if strict and limit < 0:\n"
        "        raise ValueError('negative limit')\n"
        "    return f'{name}:{limit}'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_in_d.py").write_text(
        "from mypkg.formatter import format_record\n\n"
        "def test_format_record_strict_default():\n"
        "    assert format_record('alpha') == 'alpha:10'\n",
        encoding="utf-8",
    )
    (tests_dir / "test_out_of_d.py").write_text(
        "import pytest\n"
        "from mypkg.formatter import format_record\n\n"
        "def test_unrelated_wrapper_checks_negative():\n"
        "    with pytest.raises(ValueError):\n"
        "        format_record('beta', strict=True, limit=-1)\n",
        encoding="utf-8",
    )

    task_md = (
        "# Update `format_record` when `strict` is enabled\n\n"
        "Adjust `mypkg/formatter.py` `format_record` default handling in `tests/test_in_d.py`.\n"
    )
    p0 = ["tests/test_out_of_d.py::test_unrelated_wrapper_checks_negative"]
    idx = build_or_load_source_index(tmp_path, use_disk_cache=False)

    # Force `max_deep_candidates=1` so `test_out_of_d` falls outside `D` (`bundle.groups`)
    bundle = extract_task_evidence(
        task_id="synth__pr1",
        task_markdown=task_md,
        index=idx,
        canonical_p0=[],
        max_deep_candidates=1,
    )
    in_d_ids = {g.test_id for g in bundle.groups}
    assert "tests/test_in_d.py::test_format_record_strict_default" in in_d_ids
    assert "tests/test_out_of_d.py::test_unrelated_wrapper_checks_negative" not in in_d_ids

    ordered = [
        "tests/test_in_d.py::test_format_record_strict_default",
        "tests/test_out_of_d.py::test_unrelated_wrapper_checks_negative",
    ]

    # 1. Legacy T6a behavior (without bridge): flags `ordered_candidate_not_in_frozen_D`
    legacy_pair = render_location_pair(
        index=idx,
        bundle=bundle,
        canonical_p0=p0,
        max_groups=8,
        max_bytes=8192,
        ordered_candidate_ids=ordered,
    )
    assert any(e.get("error") == "ordered_candidate_not_in_frozen_D" for e in legacy_pair.audit_errors)

    # 2. Bridged behavior (`project_out_of_d_task_markdown=task_md` / `ensure_bundle_covers_candidates`):
    ext_bundle = ensure_bundle_covers_candidates(
        bundle=bundle,
        task_markdown=task_md,
        index=idx,
        candidate_ids=ordered,
        canonical_p0=p0,
    )
    assert ext_bundle.diagnostics.get("out_of_d_projected_count") == 1

    bridged_pair = render_location_pair(
        index=idx,
        bundle=bundle,
        canonical_p0=p0,
        max_groups=8,
        max_bytes=8192,
        ordered_candidate_ids=ordered,
        project_out_of_d_task_markdown=task_md,
    )
    assert bridged_pair.audit_errors == []
    assert bridged_pair.displayed_candidate_ids == ordered
    assert bridged_pair.s_bytes <= 8192
    l_obj = json.loads(bridged_pair.l_json)
    s_obj = json.loads(bridged_pair.s_json)
    assert validate_location_relation_payload(l_obj, s_obj, tmp_path, max_groups=8) == []
    # Out-of-D candidate (1-based index 2) projects verified static relations!
    assert any(r["candidate"] == 2 for r in bridged_pair.relations)


def test_prep_fixture_scope_switch_preserves_s_and_projects_conftest_setup_and_mock(tmp_path: Path) -> None:
    pkg = tmp_path / "mypkg"
    tests_dir = tmp_path / "tests"
    pkg.mkdir()
    tests_dir.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "service.py").write_text(
        "def send_alert(msg: str, dry_run: bool = False) -> bool:\n"
        "    return not dry_run\n",
        encoding="utf-8",
    )
    (tests_dir / "conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture(scope='module')\n"
        "def alert_client():\n"
        "    return {'endpoint': 'https://local'}\n",
        encoding="utf-8",
    )
    (tests_dir / "test_service.py").write_text(
        "from unittest.mock import patch\n"
        "from mypkg.service import send_alert\n\n"
        "class TestServiceAlerts:\n"
        "    def setUp(self):\n"
        "        self.prefix = 'WARN'\n\n"
        "    def test_send_alert_patched(self, alert_client):\n"
        "        with patch('mypkg.service.transport'):\n"
        "            assert send_alert('disk', dry_run=True) is False\n",
        encoding="utf-8",
    )

    task_md = "# Update `send_alert` `dry_run` handling in `mypkg/service.py`\n"
    idx = build_or_load_source_index(tmp_path, use_disk_cache=False)
    bundle = extract_task_evidence(
        task_id="synth__pr2",
        task_markdown=task_md,
        index=idx,
        canonical_p0=[],
    )
    ordered = ["tests/test_service.py::TestServiceAlerts.test_send_alert_patched"]

    pair_s = render_location_pair(
        index=idx,
        bundle=bundle,
        canonical_p0=[],
        max_groups=8,
        max_bytes=8192,
        ordered_candidate_ids=ordered,
        project_out_of_d_task_markdown=task_md,
        include_prep_fixture_scope=False,
    )
    assert not any(r["category"] == "05_PREP_FIXTURE_SCOPE" for r in pair_s.relations)

    pair_s_e4 = render_location_pair(
        index=idx,
        bundle=bundle,
        canonical_p0=[],
        max_groups=8,
        max_bytes=8192,
        ordered_candidate_ids=ordered,
        project_out_of_d_task_markdown=task_md,
        include_prep_fixture_scope=True,
    )
    assert pair_s_e4.audit_errors == []
    assert pair_s_e4.locations_sha256 == pair_s.locations_sha256
    assert validate_location_relation_payload(
        json.loads(pair_s_e4.l_json), json.loads(pair_s_e4.s_json), tmp_path, max_groups=8
    ) == []

    prep_rels = [r for r in pair_s_e4.relations if r["category"] == "05_PREP_FIXTURE_SCOPE"]
    kinds_by_sym = {(r["prep_kind"], r["symbol"]): r for r in prep_rels}
    assert ("fixture_definition", "alert_client") in kinds_by_sym
    assert kinds_by_sym[("fixture_definition", "alert_client")]["refs"][0]["path"] == "tests/conftest.py"
    assert kinds_by_sym[("fixture_definition", "alert_client")]["scope"] == "module"
    assert ("class_setup", "setUp") in kinds_by_sym
    assert ("mock_target", "mypkg.service.transport") in kinds_by_sym


def test_trailing_comma_repair_and_t12c_v2_w6_contract(tmp_path: Path) -> None:
    from experiment.openspec_routed.v52_structured_contract import (
        apply_v52_structured_delta,
        parse_v52_structured_delta,
    )

    pkg = tmp_path / "mypkg"
    tests_dir = tmp_path / "tests"
    pkg.mkdir()
    tests_dir.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "engine.py").write_text(
        "def run_job(mode: str = 'fast', strict: bool = False) -> str:\n"
        "    return mode\n\n"
        "def check_health() -> bool:\n"
        "    return True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_engine.py").write_text(
        "from mypkg.engine import check_health, run_job\n\n"
        "def test_run_job_p0_target():\n"
        "    assert run_job(mode='fast') == 'fast'\n\n"
        "def test_run_job_strict_kwarg():\n"
        "    assert run_job(mode='fast', strict=True) == 'fast'\n\n"
        "def test_run_job_env_only():\n"
        "    assert run_job() == 'fast'\n\n"
        "def test_check_health_uncoupled():\n"
        "    assert check_health() is True\n",
        encoding="utf-8",
    )
    (tests_dir / "test_mro.py").write_text(
        "from mypkg.engine import run_job\n\n"
        "class TestBaseEngine:\n"
        "    def test_base_strict_call(self):\n"
        "        assert run_job(mode='fast', strict=True) == 'fast'\n\n"
        "class TestSubEngine(TestBaseEngine):\n"
        "    pass\n",
        encoding="utf-8",
    )

    raw_with_trailing_commas = """```json
{
  "add": [
    {
      "test_id": "tests/test_engine.py::test_run_job_strict_kwarg",
      "reason_type": "direct_behavior_or_contract_conflict",
      "source_ref": "tests/test_engine.py:L7-L8",
      "evidence": "Binds strict=True, which changes contract, }",
    },
    {
      "test_id": "tests/test_engine.py::test_run_job_env_only",
      "reason_type": "test_or_env_maintenance",
      "source_ref": "tests/test_engine.py:L10-L11",
      "evidence": "Speculative maintenance touch.",
    },
  ],
  "remove": [
    {
      "test_id": "tests/test_engine.py::test_run_job_p0_target",
      "counterevidence_type": "scope_or_target_mismatch",
      "source_ref": "tests/test_engine.py:L4-L5",
      "counterevidence": "Claims target mismatch despite calling run_job.",
    },
  ],
  "notes": "done",
}
```"""
    doc, err = parse_v52_structured_delta(raw_with_trailing_commas)
    assert err is None and doc is not None
    assert doc["json_trailing_comma_repaired"] is True
    assert len(doc["structured_add"]) == 2
    assert len(doc["structured_remove"]) == 1

    task_md = "# Update `run_job` when `strict=True` is passed in `mypkg/engine.py`\n"
    p0 = ["tests/test_engine.py::test_run_job_p0_target"]
    displayed = [
        "tests/test_engine.py::test_run_job_strict_kwarg",
        "tests/test_engine.py::test_run_job_env_only",
        "tests/test_engine.py::test_run_job_p0_target",
    ]
    res_v2 = apply_v52_structured_delta(
        repo_root=tmp_path,
        canonical_p0=p0,
        delta=doc,
        task_markdown=task_md,
        displayed_candidate_ids=displayed,
        enable_t12c_verifier=True,
        enable_t12c_v2_w6_contract=True,
    )
    # T12c-v2 keeps contract-coupled addition, blocks test_or_env_maintenance, and protects AST target-calling P0 item
    assert res_v2["valid_add"] == ["tests/test_engine.py::test_run_job_strict_kwarg"]
    assert res_v2["t12c_rejected_add"] == ["tests/test_engine.py::test_run_job_env_only"]
    assert res_v2["valid_remove"] == []
    assert res_v2["t12c_rejected_remove"] == ["tests/test_engine.py::test_run_job_p0_target"]
    assert sorted(res_v2["p1"]) == [
        "tests/test_engine.py::test_run_job_p0_target",
        "tests/test_engine.py::test_run_job_strict_kwarg",
    ]

    # R1 invariant: ep_symbol_call == True P0 item is STILL protected when LLM reports `already_handles_behavior`
    doc_ahb = {
        **doc,
        "structured_remove": [
            {
                **doc["structured_remove"][0],
                "counterevidence_type": "already_handles_behavior",
            }
        ],
    }
    res_r1 = apply_v52_structured_delta(
        repo_root=tmp_path,
        canonical_p0=p0,
        delta=doc_ahb,
        task_markdown=task_md,
        displayed_candidate_ids=displayed,
        enable_t12c_verifier=True,
        enable_t12c_v2_w6_contract=True,
    )
    assert res_r1["valid_remove"] == []
    assert res_r1["t12c_rejected_remove"] == ["tests/test_engine.py::test_run_job_p0_target"]

    # Non-vacuous R2b differential test on empty P0 + MRO inherited test ID canonicalization:
    # Under a kwarg-free task_markdown ("output trimming", only `strict=True` is coupled when task names `strict`),
    # let's test `task_md_no_kw` where `test_run_job_env_only` directly calls `run_job()` (`direct_target_binding=True`)
    # and is referenced by shape-only `F_INPUT_STATIC_PARAM` (`specific_contract_coupling=True`), while lacking
    # any task kwarg/exception/parametrize host (`task_contract_coupling=False`, `true_param_or_shared_helper=False`),
    # contrasted against MRO-inherited `TestSubEngine.test_base_strict_call` under `task_md` (`strict=True`).
    task_md_no_kw = "# Fix `run_job` output trimming in `mypkg/engine.py`\n"
    diff_r2b_doc = {
        "add": ["tests/test_engine.py::test_run_job_env_only"],
        "remove": [],
        "structured_add": [
            {
                "test_id": "tests/test_engine.py::test_run_job_env_only",
                "reason_type": "in_place_case_or_param_extension",
                "source_ref": "tests/test_engine.py:L10-L11",
                "evidence": "Calls run_job() directly (`direct_target_binding=True`), attached only to shape repo fact.",
            },
        ],
        "structured_remove": [],
    }
    res_pre_audit = apply_v52_structured_delta(
        repo_root=tmp_path,
        canonical_p0=[],
        delta=diff_r2b_doc,
        task_markdown=task_md_no_kw,
        displayed_candidate_ids=["tests/test_engine.py::test_run_job_env_only"],
        rendered_repo_facts=[{"template_id": "F_INPUT_STATIC_PARAM", "candidate_indices": [1]}],
        enable_t12c_verifier=True,
        enable_t12c_v2_w6_contract=True,
        legacy_t12c_v2_pre_audit=True,
    )
    res_v21_r2b = apply_v52_structured_delta(
        repo_root=tmp_path,
        canonical_p0=[],
        delta=diff_r2b_doc,
        task_markdown=task_md_no_kw,
        displayed_candidate_ids=["tests/test_engine.py::test_run_job_env_only"],
        rendered_repo_facts=[{"template_id": "F_INPUT_STATIC_PARAM", "candidate_indices": [1]}],
        enable_t12c_verifier=True,
        enable_t12c_v2_w6_contract=True,
        legacy_t12c_v2_pre_audit=False,
    )
    assert res_pre_audit["t12c_verdicts"][0]["direct_target_binding"] is True
    assert res_pre_audit["t12c_verdicts"][0]["specific_contract_coupling"] is True
    assert res_pre_audit["valid_add"] == ["tests/test_engine.py::test_run_job_env_only"]
    assert res_v21_r2b["t12c_verdicts"][0]["task_contract_coupling"] is False
    assert res_v21_r2b["t12c_verdicts"][0]["true_param_or_shared_helper"] is False
    assert res_v21_r2b["valid_add"] == []
    assert res_v21_r2b["t12c_rejected_add"] == ["tests/test_engine.py::test_run_job_env_only"]

    # Also verify MRO subclass -> base canonicalization on empty P0 when task_contract_coupling=True
    mro_doc = {
        "add": ["tests/test_mro.py::TestSubEngine.test_base_strict_call"],
        "remove": [],
        "structured_add": [
            {
                "test_id": "tests/test_mro.py::TestSubEngine.test_base_strict_call",
                "reason_type": "direct_behavior_or_contract_conflict",
                "source_ref": "tests/test_mro.py:L4-L5",
                "evidence": "Inherited method binds strict=True directly.",
            },
        ],
        "structured_remove": [],
    }
    res_mro = apply_v52_structured_delta(
        repo_root=tmp_path,
        canonical_p0=[],
        delta=mro_doc,
        task_markdown=task_md,
        displayed_candidate_ids=["tests/test_mro.py::TestBaseEngine.test_base_strict_call"],
        enable_t12c_verifier=True,
        enable_t12c_v2_w6_contract=True,
    )
    assert res_mro["valid_add"] == ["tests/test_mro.py::TestBaseEngine.test_base_strict_call"]


import tempfile
import unittest


class TestW6RankerAndBridgeUnittest(unittest.TestCase):
    def test_all_w6_and_stage2_contracts(self) -> None:
        test_w6_ranker_tiers_shield_and_width_invariants()
        with tempfile.TemporaryDirectory() as td1:
            test_out_of_d_render_projection_bridge_preserves_t6a_and_projects_relations(Path(td1))
        with tempfile.TemporaryDirectory() as td2:
            test_prep_fixture_scope_switch_preserves_s_and_projects_conftest_setup_and_mock(Path(td2))
        with tempfile.TemporaryDirectory() as td3:
            test_trailing_comma_repair_and_t12c_v2_w6_contract(Path(td3))

    def test_unified_single_pool_retriever_and_origin_free_ranker(self) -> None:
        """Verify unified single-pool RRF + single L2 ranker eliminates D_old/EqRRF split & 999 rank bias."""
        from experiment.openspec_routed.v52_w6_ranker import (
            UNIFIED_W6_POLICY_NAME,
            build_unified_ordered_candidates,
            fit_unified_single_pool_policy,
            select_unified_topn_for_width,
        )
        from public_static_evidence import extract_unified_task_evidence_and_features

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "mypkg").mkdir()
            (root / "tests").mkdir()
            (root / "mypkg/__init__.py").write_text("", encoding="utf-8")
            (root / "mypkg/codec.py").write_text(
                "def decode_payload(buf: bytes, backend: str = 'pyarrow') -> str:\n"
                "    return buf.decode('utf-8')\n",
                encoding="utf-8",
            )
            (root / "tests/conftest.py").write_text(
                "import pytest\n\n"
                "@pytest.fixture\n"
                "def pyarrow_guard():\n"
                "    pytest.skip('pyarrow backend unavailable')\n",
                encoding="utf-8",
            )
            (root / "tests/test_codec.py").write_text(
                "from mypkg.codec import decode_payload\n\n"
                "def test_decode_pyarrow_fixture(pyarrow_guard):\n"
                "    assert decode_payload(b'abc', backend='pyarrow') == 'abc'\n\n"
                "def test_decode_prose_only_fallback():\n"
                "    # prose token anchor: surrogate_escape_recovery\n"
                "    assert decode_payload(b'xyz') == 'xyz'\n\n"
                "def test_p0_unrelated_isolated():\n"
                "    assert 1 + 1 == 2\n\n"
                "def test_p0_shielded_exact_kwarg():\n"
                "    assert decode_payload(b'ok', backend='pyarrow') == 'ok'\n",
                encoding="utf-8",
            )

            task_md = (
                "## Title\nFix `decode_payload` when `backend='pyarrow'` under `pyarrow` guard\n\n"
                "## Body\nAlso handle surrogate_escape_recovery cleanly.\n"
            )
            p0 = [
                "tests/test_codec.py::test_p0_unrelated_isolated",
                "tests/test_codec.py::test_p0_shielded_exact_kwarg",
            ]
            idx = build_or_load_source_index(root, use_disk_cache=False)
            bundle, rows_by_id, _ = extract_unified_task_evidence_and_features(
                task_id="synth__unified_1",
                task_markdown=task_md,
                index=idx,
                canonical_p0=p0,
                max_deep_candidates=2,
            )

            # 1. Both conftest fixture guard AND P0 items are homogeneously deep-inspected without `999` rank sentinel!
            fx_tid = "tests/test_codec.py::test_decode_pyarrow_fixture"
            iso_tid = "tests/test_codec.py::test_p0_unrelated_isolated"
            tp_tid = "tests/test_codec.py::test_p0_shielded_exact_kwarg"
            self.assertIn(fx_tid, rows_by_id)
            self.assertLess(rows_by_id[fx_tid]["ch_guard_rank"], 5)
            self.assertLess(rows_by_id[iso_tid]["raw_deep_rank"], 999)
            self.assertIsNotNone(rows_by_id[iso_tid]["pool_rank"])
            self.assertEqual(bundle.diagnostics["unified_deep_cap"], 2)

            # 2. Explicitly assert zero legacy dual-pool fields exist or affect selection!
            for r in rows_by_id.values():
                self.assertNotIn("in_orig_d", r)
                self.assertNotIn("in_eqrrf_d", r)
                self.assertNotIn("b0_add_score", r)
                self.assertNotIn("b0_rev_score", r)

            fold_entries = [
                {
                    "repo_fold": "fold_a",
                    "task": {"pr_weight": 1.0, "candidates": rows_by_id},
                    "target": {
                        "is_positive": True,
                        "fn_candidate_ids": [fx_tid],
                        "fp_candidate_ids": [iso_tid],
                    },
                },
                {
                    "repo_fold": "fold_b",
                    "task": {"pr_weight": 1.0, "candidates": rows_by_id},
                    "target": {
                        "is_positive": True,
                        "fn_candidate_ids": [fx_tid],
                        "fp_candidate_ids": [iso_tid],
                    },
                },
            ]
            u_state = fit_unified_single_pool_policy(fold_entries, widths=(4, 6, 8, 12), l2=25.0)
            self.assertEqual(u_state["name"], UNIFIED_W6_POLICY_NAME)

            for n_w in (4, 6, 8, 12):
                add_ids, rev_ids = select_unified_topn_for_width(
                    u_state, {"candidates": rows_by_id}, n_budget=n_w
                )
                self.assertLessEqual(len(add_ids) + len(rev_ids), n_w)
                self.assertTrue(set(add_ids).isdisjoint(set(rev_ids)))
                self.assertIn(fx_tid, add_ids)
                self.assertIn(iso_tid, rev_ids)
                self.assertNotIn(tp_tid, rev_ids)
                self.assertEqual(
                    build_unified_ordered_candidates(u_state, {"candidates": rows_by_id}, n_budget=n_w),
                    add_ids + rev_ids,
                )

