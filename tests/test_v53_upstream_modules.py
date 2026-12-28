"""Unit tests for v5.3 upstream modules (`BaseProdImplicitSpec` & `SuiteConventionDiscriminator`).

Covers all 6 mandatory Gate-A engineering & anti-confounder safeguards:
1. Full-AST (>80-char + f-string/`%`/`.format()`) `C2` literal recovery bypassing `source_index` 80-char truncation.
2. URL/checklist boilerplate de-noising, strict `<= 8`-def ambiguity/IDF bounds, non-`.py` directory disambiguation,
   `ALL_CAPS` (`NMF`) & exact CamelCase initials (`GBR`) grounding.
3. Hardened `C1` `net_new_api_veto` (`**kwargs` exemption + `self.<attr>` exemption vs genuine net-new param/option).
4. `C4` 1-2 hop private->public entrypoint bridge & `C3` long mock-string target recovery.
5. `SuiteConventionDiscriminator` within-file normalization, `unittest` `subTest` == `pytest` `parametrize` parity,
   comment `# GH12345` ticket detection, orthogonal qualifier penalty, and fail-closed `FORBIDDEN_CONFOUNDER_FEATURES`.
6. `<= 1,200 B` `Implicit Production Contract Card` zero-leakage audit (`0` test paths, `0` test names, valid spans).
"""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BATCH_DIR = ROOT / "sdd-bench/scrapy-sdd/batch"
for _p in (str(ROOT), str(BATCH_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from public_static_evidence import (  # type: ignore
    SuiteConventionModel,
    assert_zero_confounder_features,
    audit_contract_card_hygiene,
    audit_suite_convention_card_hygiene,
    build_or_load_source_index,
    compute_implicit_enriched_eqrrf_ranks,
    enrich_task_clues_with_implicit_spec,
    extract_base_prod_implicit_spec,
    extract_task_clues,
    extract_task_convention_context,
    inspect_test_file_suite_topology,
    render_implicit_production_contract_card,
    render_suite_convention_card,
    score_candidate_convention_profile,
)


class TestV53UpstreamModules(unittest.TestCase):
    def _make_repo(self, files: dict[str, str]) -> Path:
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        root = Path(td.name)
        for rel, content in files.items():
            fp = root / rel
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(content, encoding="utf-8")
        return root

    def test_safeguard1_long_fstring_c2_literal_and_c4_private_bridge(self) -> None:
        long_msg_prefix = (
            "Inconsistent migration history detected while querying applied database records "
            "during non-interactive startup check"
        )
        self.assertGreater(len(long_msg_prefix), 95)
        repo = self._make_repo({
            "pkg/galaxy/artifact_manager.py": (
                "class IncompleteRead(Exception):\n"
                "    pass\n\n"
                "def _download_file(url: str, retries: int = 3) -> bytes:\n"
                f'    raise IncompleteRead(f"{long_msg_prefix}: {{url}}")\n\n'
                "def install_collection(url: str) -> bytes:\n"
                "    return _download_file(url)\n"
            ),
            "tests/test_galaxy.py": (
                "from pkg.galaxy.artifact_manager import install_collection\n\n"
                "def test_collection_install_with_url(monkeypatch):\n"
                '    monkeypatch.setattr("pkg.galaxy.artifact_manager._download_file", lambda u: b"ok")\n'
                f'    expected_err = "{long_msg_prefix}: https://example.test"\n'
                "    assert install_collection('https://example.test') == b'ok'\n"
                "    assert len(expected_err) > 80\n\n"
                "def test_unrelated_helper():\n"
                "    assert 1 + 1 == 2\n"
            ),
        })
        idx = build_or_load_source_index(repo, use_disk_cache=False)
        # Verify source_index truncated/omitted the >80-char string literal
        t_meta = idx.tests_by_id["tests/test_galaxy.py::test_collection_install_with_url"]
        self.assertFalse(any(long_msg_prefix in s for s in t_meta["str_samples"]))

        task_md = (
            "## Title\nFix retrying incomplete downloads in `_download_file`\n\n"
            "## Body\nFix raising `IncompleteRead` so retries occur.\n"
        )
        rmeta, _, spec = compute_implicit_enriched_eqrrf_ranks(idx, task_md)
        enr_clues = enrich_task_clues_with_implicit_spec(extract_task_clues(task_md), spec, index=idx)
        self.assertIn("install_collection", [x["symbol"] for x in enr_clues.explicit_symbols])
        self.assertEqual(enr_clues.explicit_paths, [])
        self.assertTrue(spec.has_c2_literal_contract)
        self.assertTrue(spec.has_c4_public_bridge)
        self.assertEqual(spec.c4_public_entrypoint_bridge[0]["public_entrypoint"], "install_collection")

        target_tid = "tests/test_galaxy.py::test_collection_install_with_url"
        self.assertIn(target_tid, rmeta)
        self.assertEqual(rmeta[target_tid]["eqrrf_full_rank"], 1)
        self.assertLess(rmeta[target_tid]["ch_call_rank"], 5)
        self.assertLess(rmeta[target_tid]["ch_guard_rank"], 5)

    def test_safeguard2_url_denoising_ambiguity_gate_and_acronyms(self) -> None:
        files: dict[str, str] = {
            "sklearn/decomposition/_nmf.py": (
                "class NMF:\n"
                "    def fit(self, X):\n"
                "        self.reconstruction_err_ = 0.0\n"
                "        return self\n"
            ),
            "sklearn/ensemble/_gb.py": (
                "class GradientBoostingRegressor:\n"
                "    def fit(self, X, y):\n"
                '        raise ValueError("Feature names failed encoding validation")\n'
            ),
            "lib/module_utils/urls.py": (
                "class Request:\n"
                "    def open(self, url):\n"
                "        return url\n"
            ),
        }
        # Create >8 ambiguous `Request` classes elsewhere to verify module disambiguation works
        for i in range(10):
            files[f"lib/other_pkg_{i}/client.py"] = "class Request:\n    pass\n"
        files["tests/test_nmf.py"] = "from sklearn.decomposition._nmf import NMF\ndef test_nmf():\n    NMF()\n"
        repo = self._make_repo(files)
        idx = build_or_load_source_index(repo, use_disk_cache=False)

        # 1) URL boilerplate stripped, ALL_CAPS `NMF` grounded, and existing `self.reconstruction_err_` NOT vetoed
        tmd_nmf = (
            "## Title\nMRG: add reconstruction_err_ for NMF with sparse input\n\n"
            "## Body\n- [ ] closes #xxxx (https://pandas.pydata.org/docs/contributing_codebase.html)\n"
            "See https://docs.github.com/en/issues and testing.html.\n"
        )
        spec_nmf = extract_base_prod_implicit_spec(tmd_nmf, idx)
        self.assertNotIn("docs.github.com", spec_nmf.sanitized_symbols)
        self.assertNotIn("testing.html", spec_nmf.sanitized_symbols)
        self.assertIn("sklearn/decomposition/_nmf.py", spec_nmf.grounded_prod_files)
        self.assertFalse(spec_nmf.net_new_api_veto)

        # 2) Exact CamelCase initials `GBR` grounds `GradientBoostingRegressor` (without suffix hacks)
        tmd_gbr = "## Title\nENH better error message in GBR with feature names\n## Body\nSmall PR.\n"
        spec_gbr = extract_base_prod_implicit_spec(tmd_gbr, idx)
        self.assertIn("sklearn/ensemble/_gb.py", spec_gbr.grounded_prod_files)

        # 3) Ambiguous `Request` (>8 defs) rejected WITHOUT module token, accepted WITH `module_utils/urls`
        spec_ambig = extract_base_prod_implicit_spec("## Title\nFix Request timeout\n## Body\nFix Request.\n", idx)
        self.assertEqual(spec_ambig.grounded_prod_files, [])

        spec_disambig = extract_base_prod_implicit_spec(
            "## Title\nUpdate module_utils/urls/runme.sh Request handling\n## Body\nFix Request.\n", idx
        )
        self.assertEqual(spec_disambig.grounded_prod_files, ["lib/module_utils/urls.py"])

    def test_safeguard3_net_new_api_veto_respects_kwargs_and_flags_true_new_api(self) -> None:
        repo = self._make_repo({
            "pkg/secret.py": (
                "def register_secret(value: str, min_len: int = 4) -> None:\n"
                "    pass\n\n"
                "def flexible_wrapper(value: str, **kwargs) -> None:\n"
                "    pass\n"
            ),
            "pkg/kernel.py": (
                "class RBFSampler:\n"
                "    def __init__(self, gamma: float = 1.0):\n"
                '        self._mode = "auto"\n'
            ),
            "tests/test_secret.py": "def test_reg():\n    assert True\n",
        })
        idx = build_or_load_source_index(repo, use_disk_cache=False)

        # `register_secret` has `has_kwarg=False` and `validation` is absent globally -> VETO True
        s1 = extract_base_prod_implicit_spec(
            "## Title\nregister_secret - add validation kwarg\n## Body\nAdd validation parameter.\n", idx
        )
        self.assertTrue(s1.net_new_api_veto)

        # `flexible_wrapper` has `**kwargs` -> VETO False!
        s2 = extract_base_prod_implicit_spec(
            "## Title\nflexible_wrapper - add validation kwarg\n## Body\nAdd validation parameter.\n", idx
        )
        self.assertFalse(s2.net_new_api_veto)

        # `RBFSampler` new string option `gamma='scale'` absent from prod file -> VETO True
        s3 = extract_base_prod_implicit_spec(
            "## Title\nENH Add gamma='scale' option to RBFSampler\n## Body\nSupport gamma='scale'.\n", idx
        )
        self.assertTrue(s3.net_new_api_veto)

    def test_safeguard4_and_5_suite_convention_parity_and_confounder_blocklist(self) -> None:
        repo = self._make_repo({
            "pkg/select.py": (
                "def select_rows(where=None, start=None, stop=None):\n"
                "    return []\n"
            ),
            "tests/test_select_django_style.py": (
                "import unittest\n"
                "from pkg.select import select_rows\n\n"
                "class SelectTests(unittest.TestCase):\n"
                "    def test_select_rows_table(self):\n"
                "        cases = [('a', 1), ('b', 2)]\n"
                "        for w, s in cases:\n"
                "            with self.subTest(w=w):\n"
                "                self.assertEqual(select_rows(where=w, start=s), [])\n\n"
                "    def test_select_iterator_negative_start(self):\n"
                "        # GH43941 regression for negative iterator offset\n"
                "        self.assertEqual(select_rows(start=-1), [])\n"
            ),
        })
        idx = build_or_load_source_index(repo, use_disk_cache=False)
        topo = inspect_test_file_suite_topology(idx, "tests/test_select_django_style.py")
        self.assertTrue(topo["ok"])

        host_tid = "tests/test_select_django_style.py::SelectTests.test_select_rows_table"
        micro_tid = "tests/test_select_django_style.py::SelectTests.test_select_iterator_negative_start"
        self.assertTrue(topo["tests"][host_tid]["is_multi_case_host"])
        self.assertFalse(topo["tests"][micro_tid]["is_multi_case_host"])
        self.assertTrue(topo["tests"][micro_tid]["has_ticket_marker"])

        task_md = "## Title\nBUG: select_rows returned wrong rows with where and stop\n## Body\nFix where/stop.\n"
        ctx = extract_task_convention_context(task_md, idx)
        p_host = score_candidate_convention_profile(host_tid, idx, ctx)
        p_micro = score_candidate_convention_profile(micro_tid, idx, ctx)

        self.assertEqual(p_host.axis_b["b1_multi_case_or_subtest_host"], 1.0)
        self.assertLess(p_micro.axis_b["b3_non_ticket_append_suite_convention"], 0.5)
        self.assertEqual(p_micro.axis_b["b4_title_scope_non_orthogonal"], 0.0)
        self.assertGreater(p_host.axis_b["b4_title_scope_non_orthogonal"], p_micro.axis_b["b4_title_scope_non_orthogonal"])

        # Anti-memorization check: `a4` depends strictly on pure base-AST `net_new_api_veto`, invariant to PR-title prose
        ctx_prose_neg = extract_task_convention_context(
            "## Title\nTST: adds a regression test for select_rows\n## Body\nCompleted test coverage.\n", idx
        )
        p_prose_neg = score_candidate_convention_profile(host_tid, idx, ctx_prose_neg)
        self.assertEqual(
            p_host.axis_a["a4_existing_contract_mutation_polarity"],
            p_prose_neg.axis_a["a4_existing_contract_mutation_polarity"],
        )

        # Suite convention card hygiene, 100% 8-slot non-truncation, & byte cap (`<= 900 B`, zero undisplayed test leakage)
        sc_card = render_suite_convention_card([host_tid], idx, ctx, max_bytes=900)
        self.assertLessEqual(len(sc_card.encode("utf-8")), 900)
        self.assertIn("[C1]", sc_card)
        self.assertEqual(audit_suite_convention_card_hygiene(sc_card, [host_tid], idx, max_bytes=900), [])
        leaked_sc = sc_card + f"\n- Undisplayed `{micro_tid}`"
        self.assertTrue(
            any("undisplayed_test_identifier_leak" in e for e in audit_suite_convention_card_hygiene(leaked_sc, [host_tid], idx))
        )
        # Missing `[C2]` when 2 displayed candidates are passed MUST fail closed (`truncated_candidate_slot:[C2]`)
        self.assertTrue(
            any(
                "truncated_candidate_slot:[C2]" in e
                for e in audit_suite_convention_card_hygiene(sc_card, [host_tid, micro_tid], idx, max_bytes=900)
            )
        )
        sc_card_both = render_suite_convention_card([host_tid, micro_tid] * 4, idx, ctx, max_bytes=900)
        for i_slot in range(1, 9):
            self.assertIn(f"[C{i_slot}]", sc_card_both)
        self.assertEqual(
            audit_suite_convention_card_hygiene(sc_card_both, [host_tid, micro_tid] * 4, idx, max_bytes=900), []
        )

        # Programmatic confounder blocklist must fail closed on all banned features
        for banned in (
            "r1_inlined_issue_count",
            "r1_unexpanded_ref_count",
            "r1_prose_words",
            "r1_anchor_count",
            "p0_count",
            "p0_is_empty",
            "pref_cnt",
            "top1_prose_words",
        ):
            with self.assertRaises(ValueError):
                assert_zero_confounder_features([banned])
            with self.assertRaises(ValueError):
                SuiteConventionModel([banned])

    def test_safeguard6_contract_card_byte_cap_and_zero_test_leakage(self) -> None:
        repo = self._make_repo({
            "pkg/engine.py": (
                "def run_engine(timeout: int = 30, strict: bool = False) -> None:\n"
                '    raise RuntimeError("Engine execution timed out while waiting for worker heartbeat")\n'
            ),
            "tests/test_engine.py": (
                "from pkg.engine import run_engine\n"
                "class TestEngineSuite:\n"
                "    def test_engine_timeout_contract(self):\n"
                "        run_engine()\n"
            ),
        })
        idx = build_or_load_source_index(repo, use_disk_cache=False)
        spec = extract_base_prod_implicit_spec("## Title\nFix run_engine heartbeat timeout\n## Body\nFix it.\n", idx)
        card = render_implicit_production_contract_card(spec, idx, max_bytes=1200)
        self.assertLessEqual(len(card.encode("utf-8")), 1200)
        self.assertEqual(audit_contract_card_hygiene(card, idx, max_bytes=1200), [])

        # Injecting a test file path or test identifier or out-of-bounds span MUST be caught
        leaked_path = card + "\n- Leaked [tests/test_engine.py:L1-L4]: bad"
        self.assertTrue(any("test_path_leak" in e or "test_file_leak" in e for e in audit_contract_card_hygiene(leaked_path, idx)))
        leaked_name = card + "\n- Mention test_engine_timeout_contract directly"
        self.assertTrue(any("test_identifier_leak" in e for e in audit_contract_card_hygiene(leaked_name, idx)))
        bad_span = card + "\n- Bad [pkg/engine.py:L1-L999]: overflow"
        self.assertTrue(any("unverified_prod_span" in e for e in audit_contract_card_hygiene(bad_span, idx)))


if __name__ == "__main__":
    unittest.main()
