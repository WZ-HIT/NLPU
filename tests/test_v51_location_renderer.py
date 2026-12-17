"""Unit tests for P5a `locations-relations-v1` renderer & typed projection."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = PROJECT_ROOT / "sdd-bench/scrapy-sdd"
for p in (PROJECT_ROOT, BENCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from batch.public_static_evidence.analyzers import (
    CandidateEvidenceGroup,
    StaticFact,
    TaskEvidenceBundle,
    extract_task_evidence,
)
from batch.public_static_evidence.location_renderer import (
    EVIDENCE_MODE_LOCATIONS_RELATIONS,
    UNIFIED_CAUTION_TEXT,
    UNIFIED_SECTION_HEADING,
    build_locations,
    canonical_json_bytes,
    pack_relations,
    project_fact,
    render_location_pair,
    validate_location_relation_payload,
)
from batch.public_static_evidence.source_index import build_or_load_source_index


def _build_canary_repo(root: Path) -> dict[str, str]:
    """Create a synthetic repo with unique canary tokens buried in bodies, asserts, guards, kwargs, and helpers."""
    canaries = {
        "body": "CANARY_BODY_SECRET_9911",
        "assert": "CANARY_ASSERT_SECRET_8822",
        "guard": "CANARY_GUARD_SECRET_7733",
        "kwarg": "CANARY_KWARG_SECRET_6644",
        "helper": "CANARY_HELPER_SECRET_5555",
    }
    (root / "pkg").mkdir(parents=True, exist_ok=True)
    (root / "tests").mkdir(parents=True, exist_ok=True)
    (root / "pkg/reader.py").write_text(
        "def parse_table(data, engine='python', strict=False, label='default'):\n"
        "    return data\n",
        encoding="utf-8",
    )
    (root / "tests/conftest.py").write_text(
        "import pytest\n\n"
        "@pytest.fixture\n"
        "def guard_arrow_fixture(request):\n"
        f"    if getattr(request, 'engine', '') == 'pyarrow':  # {canaries['guard']}\n"
        f"        pytest.skip('{canaries['guard']}')\n",
        encoding="utf-8",
    )
    (root / "tests/test_reader.py").write_text(
        "from io import StringIO\n"
        "import pytest\n"
        "from pkg.reader import parse_table\n\n"
        "skip_arrow = pytest.mark.usefixtures('guard_arrow_fixture')\n\n"
        "def helper_check(res):\n"
        f"    sentinel = '{canaries['helper']}'\n"
        f"    assert res != '{canaries['helper']}'\n\n"
        "@skip_arrow\n"
        "@pytest.mark.skipif(True, reason='" + canaries["guard"] + "')\n"
        "def test_single_line_canary(guard_arrow_fixture):\n"
        f"    note = '{canaries['body']}'\n"
        "    data = 'col,col'\n"
        f"    out = parse_table(StringIO(data), engine='pyarrow', label='{canaries['kwarg']}')\n"
        f"    assert out != '{canaries['assert']}'\n"
        "    helper_check(out)\n\n"
        "def test_multiline_plain():\n"
        "    data = 'a,b\\n1,2\\n'\n"
        "    out = parse_table(StringIO(data), engine='python')\n"
        "    assert out is not None\n",
        encoding="utf-8",
    )
    return canaries


class TestV51LocationRenderer(unittest.TestCase):
    def test_canary_zero_leakage_and_typed_projection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            canaries = _build_canary_repo(root)
            idx = build_or_load_source_index(root)
            task_md = (
                "# Pull request task\n\n## Title\n\n"
                "BUG: `parse_table(engine=\"pyarrow\")` fails on a single line without a trailing newline\n"
            )
            bundle = extract_task_evidence(task_id="synth__canary", task_markdown=task_md, index=idx)
            pair = render_location_pair(index=idx, bundle=bundle, canonical_p0=["tests/test_reader.py::test_multiline_plain"])

            self.assertEqual(pair.evidence_mode, EVIDENCE_MODE_LOCATIONS_RELATIONS)
            self.assertEqual(pair.audit_errors, [])
            self.assertEqual(pair.locations_sha256, pair.l_locations_sha256)
            self.assertEqual(pair.locations_sha256, pair.s_locations_sha256)
            self.assertGreaterEqual(len(pair.locations), 1)
            self.assertGreaterEqual(len(pair.relations), 1)

            # ZERO canary leakage in either L or S
            for label, token in canaries.items():
                self.assertNotIn(token, pair.l_text, msg=f"Canary {label} leaked into L")
                self.assertNotIn(token, pair.s_text, msg=f"Canary {label} leaked into S")
            self.assertNotIn("```", pair.l_text)
            self.assertNotIn("```", pair.s_text)
            self.assertIn(UNIFIED_SECTION_HEADING, pair.l_text)
            self.assertIn(UNIFIED_SECTION_HEADING, pair.s_text)
            self.assertIn(UNIFIED_CAUTION_TEXT, pair.l_text)
            self.assertIn(UNIFIED_CAUTION_TEXT, pair.s_text)

            # Exact UTF-8 byte offsets extract valid JSON; stripping relations from S == L
            l_slice = pair.l_text.encode("utf-8")[pair.l_json_offset[0]:pair.l_json_offset[1]]
            s_slice = pair.s_text.encode("utf-8")[pair.s_json_offset[0]:pair.s_json_offset[1]]
            l_obj = json.loads(l_slice.decode("utf-8"))
            s_obj = json.loads(s_slice.decode("utf-8"))
            self.assertEqual(canonical_json_bytes(l_obj), canonical_json_bytes({k: v for k, v in s_obj.items() if k != "relations"}))

            # Verify multiple typed categories survived projection
            cats = {r["category"] for r in pair.relations}
            self.assertIn("01_CALL_ARGS", cats)
            self.assertIn("02_RESULT_ASSERTION", cats)
            self.assertIn("03_BOUNDARY_INPUT", cats)
            self.assertIn("04_BYPASS_ENV_GUARD", cats)

    def test_empty_locations_empty_relations_and_partial_relations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _build_canary_repo(root)
            idx = build_or_load_source_index(root)

            # 1. Empty locations
            empty_bundle = TaskEvidenceBundle(
                task_id="t_empty",
                tree_sha256=idx.tree_sha256,
                analyzer_version=idx.analyzer_version,
                clues={},
                candidate_pool_ids=[],
                groups=[],
                diagnostics={},
            )
            p_empty = render_location_pair(index=idx, bundle=empty_bundle, canonical_p0=[])
            self.assertEqual(p_empty.l_text, "")
            self.assertEqual(p_empty.s_text, "")
            self.assertEqual(p_empty.locations_sha256, hashlib.sha256(b"[]").hexdigest())
            self.assertFalse(p_empty.trigger_decision["should_trigger"])
            self.assertTrue(p_empty.no_relation)

            # 2. Non-empty locations, zero facts -> S reuses L exact JSON
            t_meta = idx.tests_by_id["tests/test_reader.py::test_multiline_plain"]
            g_nofact = CandidateEvidenceGroup(
                test_id=t_meta["test_id"],
                rel_path=t_meta["rel_path"],
                qual_name=t_meta["qual_name"],
                lineno=t_meta["lineno"],
                end_lineno=t_meta["end_lineno"],
                decorator_start_line=t_meta["decorator_start_line"],
                entry_paths=["path_a_symbol_call"],
                score=5.0,
                matched_categories=[],
                matched_sub_requirements=[],
                facts=[],
            )
            b_nofact = TaskEvidenceBundle(
                task_id="t_nofact",
                tree_sha256=idx.tree_sha256,
                analyzer_version=idx.analyzer_version,
                clues={},
                candidate_pool_ids=[g_nofact.test_id],
                groups=[g_nofact],
                diagnostics={},
            )
            p_nofact = render_location_pair(index=idx, bundle=b_nofact, canonical_p0=[])
            self.assertTrue(p_nofact.no_relation)
            self.assertEqual(p_nofact.l_text, p_nofact.s_text)
            self.assertEqual(set(json.loads(p_nofact.s_json).keys()), {"locations"})

    def test_budget_whole_fact_omission_and_multibyte_utf8(self) -> None:
        # Unicode path with multi-byte UTF-8 characters
        locs = [
            {"path": "tests/测试_边界.py", "qualified_name": "test_one", "start_line": 1, "end_line": 10},
            {"path": "tests/测试_边界.py", "qualified_name": "test_two", "start_line": 12, "end_line": 20},
        ]
        rels = {
            1: [
                (
                    f"f1_{i}",
                    {
                        "candidate": 1,
                        "category": "03_BOUNDARY_INPUT",
                        "predicate": "SINGLE_LINE_NO_TRAILING_NEWLINE",
                        "match": True,
                        "flows_to_call": True,
                        "resolution": "resolved",
                        "refs": [{"path": "tests/测试_边界.py", "start_line": 2 + i, "end_line": 2 + i}],
                    },
                )
                for i in range(6)
            ],
            2: [
                (
                    f"f2_{i}",
                    {
                        "candidate": 2,
                        "category": "04_BYPASS_ENV_GUARD",
                        "guard_kind": "skip",
                        "guard_dimension": "decorator_guard",
                        "guard_direction": "skip_if",
                        "resolution": "resolved",
                        "refs": [{"path": "tests/测试_边界.py", "start_line": 13 + i, "end_line": 13 + i}],
                    },
                )
                for i in range(6)
            ],
        }
        # Tight budget that fits locations + only a few relations
        packed = pack_relations(locs, rels, max_bytes=950)
        self.assertEqual(packed["locations"], locs)
        self.assertGreater(len(packed["relations"]), 0)
        self.assertGreater(len(packed["dropped_by_budget"]), 0)
        self.assertEqual(packed["truncation_reason"], "relations_byte_budget")
        # Round-robin fairness: both candidate 1 and candidate 2 got at least 1 relation
        cands_seen = {r["candidate"] for r in packed["relations"]}
        self.assertEqual(cands_seen, {1, 2})

    def test_hidden_rank5_trigger_suppressed_and_parametrize_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "tests").mkdir(parents=True, exist_ok=True)
            lines = []
            for i in range(1, 7):
                lines.append(f"def test_case_{i}():\n    assert {i} == {i}\n\n")
            (root / "tests/test_six.py").write_text("".join(lines), encoding="utf-8")
            idx = build_or_load_source_index(root)

            groups: list[CandidateEvidenceGroup] = []
            for i in range(1, 6):
                tm = idx.tests_by_id[f"tests/test_six.py::test_case_{i}"]
                is_strong = (i == 5)
                groups.append(
                    CandidateEvidenceGroup(
                        test_id=tm["test_id"],
                        rel_path=tm["rel_path"],
                        qual_name=tm["qual_name"],
                        lineno=tm["lineno"],
                        end_lineno=tm["end_lineno"],
                        decorator_start_line=tm["decorator_start_line"],
                        entry_paths=["path_a_symbol_call"],
                        score=12.0 if is_strong else 3.0,
                        matched_categories=["01_CALL_ARGS", "03_BOUNDARY_INPUT"] if is_strong else [],
                        matched_sub_requirements=[],
                        facts=[],
                    )
                )
            # Duplicate parametrized alias of test_case_1 right after test_case_1
            tm1 = idx.tests_by_id["tests/test_six.py::test_case_1"]
            dup_grp = CandidateEvidenceGroup(
                test_id="tests/test_six.py::test_case_1[paramA]",
                rel_path=tm1["rel_path"],
                qual_name="test_case_1[paramA]",
                lineno=tm1["lineno"],
                end_lineno=tm1["end_lineno"],
                decorator_start_line=tm1["decorator_start_line"],
                entry_paths=["path_a_symbol_call"],
                score=3.0,
                matched_categories=[],
                matched_sub_requirements=[],
                facts=[],
            )
            loc_res = build_locations([groups[0], dup_grp], idx, max_groups=4)
            self.assertEqual(len(loc_res["locations"]), 1)
            self.assertEqual(len(loc_res["dedup_trace"]), 1)

            # Rank 5 is strong coupled candidate, top 4 are weak -> pre_display triggers, visible trigger does NOT
            bundle = TaskEvidenceBundle(
                task_id="t_hidden5",
                tree_sha256=idx.tree_sha256,
                analyzer_version=idx.analyzer_version,
                clues={},
                candidate_pool_ids=[g.test_id for g in groups],
                groups=groups,
                diagnostics={},
            )
            pair = render_location_pair(
                index=idx,
                bundle=bundle,
                canonical_p0=["tests/test_six.py::test_case_1"],
                max_groups=4,
            )
            self.assertTrue(pair.pre_display_trigger["should_trigger"])
            self.assertFalse(pair.trigger_decision["should_trigger"])

    def test_missing_required_ref_and_payload_tamper_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _build_canary_repo(root)
            idx = build_or_load_source_index(root)

            # Missing required cross-file `fixture_guard` span -> must drop with missing_required_ref
            bad_fact = StaticFact(
                fact_id="f_missing_ref",
                category="04_BYPASS_ENV_GUARD",
                task_span={"line_start": 1, "line_end": 1, "quote": ""},
                test_id="tests/test_reader.py::test_single_line_canary",
                source_spans=[
                    {"path": "tests/test_reader.py", "start_line": 12, "end_line": 12, "role": "decorator"},
                ],
                relation={
                    "guard_kind": "fixture_skip",
                    "guard_dimension": "fixture_env_guard",
                    "guard_direction": "skip_if",
                    "required_ref_roles": ["decorator", "mark_alias", "fixture_guard"],
                },
                resolution="resolved",
            )
            proj, drop_reason, _diag = project_fact(bad_fact, 1, idx)
            self.assertIsNone(proj)
            self.assertEqual(drop_reason, "missing_required_ref")

            # Payload tamper checks: swapped order, line drift, extra key, out-of-range candidate, symlink escape
            loc1 = {"path": "tests/test_reader.py", "qualified_name": "test_single_line_canary", "start_line": 11, "end_line": 18}
            loc2 = {"path": "tests/test_reader.py", "qualified_name": "test_multiline_plain", "start_line": 20, "end_line": 23}
            l_ok = {"locations": [loc1, loc2]}
            s_swapped = {"locations": [loc2, loc1]}
            self.assertTrue(validate_location_relation_payload(l_ok, s_swapped, root))

            s_line_drift = {"locations": [{**loc1, "start_line": 12}, loc2]}
            self.assertTrue(validate_location_relation_payload(l_ok, s_line_drift, root))

            s_extra_key = {
                "locations": [loc1, loc2],
                "relations": [{
                    "candidate": 1,
                    "category": "03_BOUNDARY_INPUT",
                    "predicate": "SINGLE_LINE_NO_TRAILING_NEWLINE",
                    "match": True,
                    "flows_to_call": True,
                    "resolution": "resolved",
                    "refs": [{"path": "tests/test_reader.py", "start_line": 14, "end_line": 14}],
                    "secret_extra_candidate": "tests/test_reader.py::hidden_5th",
                }],
            }
            self.assertTrue(validate_location_relation_payload(l_ok, s_extra_key, root))

            s_oob_cand = {
                "locations": [loc1, loc2],
                "relations": [{
                    "candidate": 3,
                    "category": "03_BOUNDARY_INPUT",
                    "predicate": "SINGLE_LINE_NO_TRAILING_NEWLINE",
                    "match": True,
                    "flows_to_call": True,
                    "resolution": "resolved",
                    "refs": [{"path": "tests/test_reader.py", "start_line": 14, "end_line": 14}],
                }],
            }
            self.assertTrue(validate_location_relation_payload(l_ok, s_oob_cand, root))

            # Symlink escape check
            outside = Path(tmp) / "outside.py"
            outside.write_text("def evil():\n    pass\n", encoding="utf-8")
            (root / "tests/escape_link.py").symlink_to(outside)
            bad_loc = {"locations": [{"path": "tests/escape_link.py", "qualified_name": "evil", "start_line": 1, "end_line": 2}]}
            errs = validate_location_relation_payload(bad_loc, bad_loc, root)
            self.assertTrue(any("symlink_escape" in e for e in errs), msg=errs)

    def test_p61_long_python_qualified_name_accepted_and_invalid_rejected(self) -> None:
        """P6.1: legitimate >64-char Python test method names must not be silently dropped."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            (root / "tests").mkdir(parents=True, exist_ok=True)
            long_name = "test_with_very_long_descriptive_python_identifier_name_exceeding_sixty_four_characters_for_p61"
            self.assertGreater(len(long_name), 64)
            (root / "tests/test_long.py").write_text(
                f"class TestLongSuite:\n    def {long_name}(self):\n        assert True\n",
                encoding="utf-8",
            )
            idx = build_or_load_source_index(root)
            tid = f"tests/test_long.py::TestLongSuite.{long_name}"
            tm = idx.tests_by_id[tid]
            grp = CandidateEvidenceGroup(
                test_id=tid,
                rel_path=tm["rel_path"],
                qual_name=tm["qual_name"],
                lineno=tm["lineno"],
                end_lineno=tm["end_lineno"],
                decorator_start_line=tm["decorator_start_line"],
                entry_paths=["path_a_symbol_call"],
                score=5.0,
                matched_categories=[],
                matched_sub_requirements=[],
                facts=[],
            )
            res = build_locations([grp], idx, max_groups=4)
            self.assertEqual(res["audit_errors"], [])
            self.assertEqual(len(res["locations"]), 1)
            self.assertEqual(res["locations"][0]["qualified_name"], f"TestLongSuite.{long_name}")
            l_ok = {"locations": res["locations"]}
            self.assertEqual(validate_location_relation_payload(l_ok, l_ok, root), [])

            # Non-identifier expression must still be rejected
            l_bad = {"locations": [{**res["locations"][0], "qualified_name": "TestLongSuite.bad(expr)"}]}
            self.assertTrue(validate_location_relation_payload(l_bad, l_bad, root))


if __name__ == "__main__":
    unittest.main()
