"""Tests for PortableSourceIndex, fast10, maintenance, and full18 static TI structuring."""
from __future__ import annotations

from pathlib import Path
import tempfile
import textwrap
import unittest

from ti_toolkit.ast_index import PortableSourceIndex, extract_fast10_records
from ti_toolkit.constants import CORE_FIELDS, EXTENDED_STATIC_FIELDS, MAINTENANCE_CATEGORIES
from ti_toolkit.scoring import project_fast10_record
from ti_toolkit.static_ti import StaticTIExtractor


def _create_sample_repo(root: Path) -> Path:
    (root / "src" / "mylib").mkdir(parents=True)
    (root / "src" / "mylib" / "__init__.py").write_text("", encoding="utf-8")
    (root / "src" / "mylib" / "client.py").write_text(
        textwrap.dedent(
            """\
            class HttpClient:
                def fetch(self, url: str, timeout: int = 5) -> dict:
                    return {"url": url, "timeout": timeout}
            """
        ),
        encoding="utf-8",
    )
    (root / "pkg" / "tests").mkdir(parents=True)
    (root / "pkg" / "tests" / "conftest.py").write_text(
        textwrap.dedent(
            """\
            import pytest
            from mylib.client import HttpClient

            @pytest.fixture
            def api_client():
                return HttpClient()
            """
        ),
        encoding="utf-8",
    )
    (root / "pkg" / "tests" / "test_client.py").write_text(
        textwrap.dedent(
            """\
            import os
            import pytest
            from unittest import mock
            from mylib.client import HttpClient

            FLAG = True

            class BaseSuite:
                default_timeout = 10

            class TestHttpClient(BaseSuite):
                @pytest.mark.parametrize("timeout", [1, 5])
                @mock.patch("mylib.client.HttpClient.fetch")
                def test_timeout_retry(self, mock_fetch, api_client: HttpClient, timeout: int) -> None:
                    if FLAG:
                        os.environ["CLIENT_MODE"] = "strict"
                    mock_fetch.return_value = {"ok": True}
                    res = api_client.fetch("https://example.com", timeout=timeout)
                    assert res["ok"] is True

                def helper_not_a_test(self):
                    return 42
            """
        ),
        encoding="utf-8",
    )
    return root


class TestStructuring(unittest.TestCase):
    def test_portable_index_discovers_nested_tests_and_src_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _create_sample_repo(Path(tmp) / "repo")
            idx = PortableSourceIndex(repo, portable_test_discovery=True)
            test_ids = list(idx.tests())
            self.assertEqual(
                test_ids, ["pkg/tests/test_client.py::TestHttpClient.test_timeout_retry"]
            )
            # src/mylib/client.py should be aliased as mylib.client
            self.assertEqual(idx.module_aliases.get("src/mylib/client.py"), "mylib.client")
            self.assertIn("mylib.client.HttpClient", idx.names)

            # Legacy top-level-only mode ignores pkg/tests/
            strict_idx = PortableSourceIndex(repo, portable_test_discovery=False)
            self.assertEqual(list(strict_idx.tests()), [])

    def test_fast10_matches_contextual_describe_on_all_ten_core_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _create_sample_repo(Path(tmp) / "repo")
            index, fast_records = extract_fast10_records(repo)
            self.assertEqual(len(fast_records), 1)
            fast_doc = project_fast10_record(fast_records[0])

            # Compare against full max_depth=2, max_context_chars=24000 projection
            identity = fast_records[0]["identity"]
            full_raw = index.describe(identity, max_depth=2, max_context_chars=24000)
            deps = sorted({
                (e["target"], e["relation"])
                for e in full_raw["static"]["dependency_links"]
                if e["depth"] == 1 and e["source"] == identity
            })
            ref_record = {
                "identity": identity,
                "path": full_raw["path"],
                "owner": full_raw["qualified_name"].rsplit(".", 1)[0],
                "dependencies": [{"target": t, "relation": r} for t, r in deps],
                "facts": {
                    k: full_raw["static"][k]
                    for k in ("assertions", "assignments", "calls", "conditions", "mock", "parameters")
                },
            }
            ref_doc = project_fast10_record(ref_record)

            fast_tuples = sorted((f["field"], f["ref"], f["text"]) for f in fast_doc["fields"])
            ref_tuples = sorted((f["field"], f["ref"], f["text"]) for f in ref_doc["fields"])
            self.assertEqual(fast_tuples, ref_tuples)
            self.assertEqual(fast_doc["vectors"], ref_doc["vectors"])
            # All projected fields belong to the 10 core fields
            self.assertTrue({f["field"] for f in fast_doc["fields"]} <= set(CORE_FIELDS))

    def test_full18_extracts_inputs_operations_environment_and_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = _create_sample_repo(Path(tmp) / "repo")
            extractor = StaticTIExtractor(repo)
            ids = list(extractor.index.tests())
            self.assertEqual(len(ids), 1)
            record = extractor.describe(ids[0])

            for section in EXTENDED_STATIC_FIELDS:
                self.assertIn(section, record)
                self.assertGreater(len(record[section]), 0, f"expected non-empty {section}")

            for category in MAINTENANCE_CATEGORIES:
                self.assertIn(category, record["maintenance"])

            # Verify annotations, inheritance, and imports were captured
            self.assertGreater(len(record["maintenance"]["annotations"]), 0)
            self.assertGreater(len(record["maintenance"]["inheritance"]), 0)
            self.assertGreater(len(record["maintenance"]["imports"]), 0)
            # Verify fixture dependency was resolved from conftest.py
            dep_targets = {d["target"] for d in record["dependencies"]}
            self.assertIn("pkg/tests/conftest.py::api_client", dep_targets)


if __name__ == "__main__":
    unittest.main()
