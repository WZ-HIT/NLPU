"""Unit tests for v5.1.5 T7c.2a public eligibility evidence supplement."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = PROJECT_ROOT / "sdd-bench/scrapy-sdd"
for p in (PROJECT_ROOT, BENCH_ROOT):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from batch.public_static_evidence import (
    ELIGIBILITY_EVIDENCE_VERSION,
    build_or_load_source_index,
    extract_task_eligibility_evidence,
)


class TestV51T7c2aEligibility(unittest.TestCase):
    def test_import_alias_qualified_name_1hop_wrapper_and_unknown_cases(self) -> None:
        """T7c.2a: Verify positive alias/qualified/1-hop paths AND negative unknown/ambiguous/dynamic/reassigned cases."""
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            (ws / "pkg").mkdir()
            (ws / "tests").mkdir()
            (ws / "pkg/engine.py").write_text(
                "def parse_stream(x):\n"
                "    return x\n",
                encoding="utf-8",
            )
            (ws / "pkg/dup_a.py").write_text("def ambig_fn(x):\n    return x\n", encoding="utf-8")
            (ws / "pkg/dup_b.py").write_text("def ambig_fn(x):\n    return x\n", encoding="utf-8")
            (ws / "tests/test_engine.py").write_text(
                "from pkg.engine import parse_stream as ps\n"
                "import pkg.engine as eng\n"
                "from pkg.dup_a import ambig_fn\n\n"
                "def _wrap(v):\n"
                "    return ps(v)\n\n"
                "def test_via_alias():\n"
                "    assert ps('a') == 'a'\n\n"
                "def test_via_qualified():\n"
                "    assert eng.parse_stream('b') == 'b'\n\n"
                "def test_via_1hop_wrapper():\n"
                "    assert _wrap('c') == 'c'\n\n"
                "def test_no_check():\n"
                "    ps('d')\n\n"
                "def test_dynamic_getattr():\n"
                "    fn = getattr(eng, 'parse_stream')\n"
                "    assert fn('e') == 'e'\n\n"
                "def test_reassigned_alias():\n"
                "    ps = lambda x: x\n"
                "    assert ps('f') == 'f'\n",
                encoding="utf-8",
            )
            idx = build_or_load_source_index(ws, use_disk_cache=False)
            task_md = "# Fix\n\nFix `parse_stream` edge case in `pkg/engine.py`.\n"
            cands = [
                "tests/test_engine.py::test_via_alias",
                "tests/test_engine.py::test_via_qualified",
                "tests/test_engine.py::test_via_1hop_wrapper",
                "tests/test_engine.py::test_no_check",
                "tests/test_engine.py::test_dynamic_getattr",
                "tests/test_engine.py::test_reassigned_alias",
            ]
            rows = extract_task_eligibility_evidence(
                index=idx,
                task_id="org__repo__pr1",
                task_markdown=task_md,
                model_profile="deepseek-flash",
                base_sha="sha1",
                displayed_candidate_ids=cands,
            )
            by_id = {r["test_id"]: r for r in rows}

            # 1) import_alias verified with callsite + unique def + check
            r_alias = by_id[cands[0]]
            self.assertEqual(r_alias["rule_version"], ELIGIBILITY_EVIDENCE_VERSION)
            self.assertTrue(r_alias["supplement_verified"])
            self.assertEqual(r_alias["verified_paths"][0]["pattern"], "import_alias")
            self.assertEqual(r_alias["verified_paths"][0]["definition_ref"]["file_path"], "pkg/engine.py")

            # 2) qualified_name via module alias verified
            self.assertTrue(by_id[cands[1]]["supplement_verified"])

            # 3) same-file 1-hop wrapper verified with wrapper_ref
            r_wrap = by_id[cands[2]]
            self.assertTrue(r_wrap["supplement_verified"])
            self.assertEqual(r_wrap["verified_paths"][0]["pattern"], "same_file_1hop_wrapper")
            self.assertIsNotNone(r_wrap["verified_paths"][0]["wrapper_ref"])

            # 4) Missing assertion/check -> NOT verified (`insufficient_existing_evidence`)
            r_nc = by_id[cands[3]]
            self.assertFalse(r_nc["supplement_verified"])
            self.assertEqual(r_nc["miss_category"], "insufficient_existing_evidence")
            self.assertEqual(r_nc["miss_reason"], "no_associated_check")

            # 5) Dynamic getattr -> unknown (`parse_or_resolve_failed`)
            r_dyn = by_id[cands[4]]
            self.assertFalse(r_dyn["supplement_verified"])
            self.assertEqual(r_dyn["miss_reason"], "dynamic_dispatch")

            # 6) Reassigned local alias -> unknown (`reassigned_alias`)
            r_re = by_id[cands[5]]
            self.assertFalse(r_re["supplement_verified"])
            self.assertEqual(r_re["miss_reason"], "reassigned_alias")

    def test_no_hardcoded_benchmark_repos_in_eligibility_evidence(self) -> None:
        src = (BENCH_ROOT / "batch/public_static_evidence/eligibility_evidence.py").read_text(encoding="utf-8").lower()
        for forbidden in ("scrapy", "pandas", "django", "matplotlib", "scikit-learn", "ansible", "requests"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
