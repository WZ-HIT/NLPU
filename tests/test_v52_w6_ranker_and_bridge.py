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

    for n_w in (4, 6, 8, 12):
        add_ids, rev_ids = select_w6_topn_for_width(state, sample_task, n_budget=n_w)
        assert len(add_ids) + len(rev_ids) <= n_w
        assert set(add_ids).isdisjoint(set(rev_ids))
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
        "    return mode\n",
        encoding="utf-8",
    )
    (tests_dir / "test_engine.py").write_text(
        "from mypkg.engine import run_job\n\n"
        "def test_run_job_p0_target():\n"
        "    assert run_job(mode='fast') == 'fast'\n\n"
        "def test_run_job_strict_kwarg():\n"
        "    assert run_job(mode='fast', strict=True) == 'fast'\n\n"
        "def test_run_job_env_only():\n"
        "    assert run_job() == 'fast'\n",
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

    task_md = "# Update `run_job` when `strict` kwarg is passed in `mypkg/engine.py`\n"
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

