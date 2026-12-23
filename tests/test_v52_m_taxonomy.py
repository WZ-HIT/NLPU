"""Unit tests for Phase M1-M5.1 multi-label edit-event extractor, M5.1a bug fixes, IRLS solver, and IAA metrics."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v52_m_taxonomy import (
    _as_non_none_enum_int,
    _fit_logreg_l2_irls,
    _predict_logreg,
    compute_inter_annotator_metrics,
    extract_multilabel_edit_events,
    project_events_to_scheme,
)


class TestV52MTaxonomy(unittest.TestCase):
    def test_m51a_non_none_enum_encoding(self) -> None:
        self.assertEqual(_as_non_none_enum_int("none"), 0)
        self.assertEqual(_as_non_none_enum_int("None"), 0)
        self.assertEqual(_as_non_none_enum_int(""), 0)
        self.assertEqual(_as_non_none_enum_int(None), 0)
        self.assertEqual(_as_non_none_enum_int("resolved_local_or_conftest"), 1)
        self.assertEqual(_as_non_none_enum_int("direct_decorator"), 1)

    def test_unittest_to_pytest_assert_rewrite_and_spans(self) -> None:
        old_s = "def test_status(self):\n    r = get('/x')\n    self.assertEqual(r.status_code, 200)\n"
        new_s = "def test_status(self):\n    r = get('/x')\n    assert r.status_code == 200\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertTrue(any(e["object"] == "O" and e["operation"] == "rewrite" for e in evs))
        self.assertTrue(all(e["old_span"] or e["new_span"] for e in evs))
        self.assertNotIn("M1", project_events_to_scheme(evs, "L4+"))

    def test_parametrize_arg_not_fixture(self) -> None:
        old_s = "def test_p():\n    assert f(1) == 1\n"
        new_s = "@pytest.mark.parametrize('x', [1, 2])\ndef test_p(x):\n    assert f(x) == x\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertFalse(any(e["subtype"] == "H.fixture" for e in evs))
        self.assertTrue(any(e["subtype"] == "D.parametrize" and e["operation"] == "add" for e in evs))

    def test_if_pytest_skip_not_h_setup(self) -> None:
        old_s = "def test_h2(self):\n    assert run() == 1\n"
        new_s = "def test_h2(self):\n    if self.is_h2:\n        pytest.skip('not supported')\n    assert run() == 1\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertEqual(project_events_to_scheme(evs, "K5"), {"G"})
        self.assertFalse(any(e["subtype"] == "H.setup" for e in evs))

    def test_assertion_internal_factory_migration_not_o_replace(self) -> None:
        old_s = "def test_f(self):\n    assert isinstance(MyCls.from_crawler(c), MyCls)\n"
        new_s = "def test_f(self):\n    assert isinstance(build_from_crawler(MyCls, c), MyCls)\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertTrue(any(e["subtype"] == "C.api_target" and e["operation"] == "replace" for e in evs))
        self.assertFalse(any(e["object"] == "O" and e["operation"] == "replace" for e in evs))

    def test_parametrize_delete_and_add_partial_retention(self) -> None:
        old_s = "@pytest.mark.parametrize('c', [1, 2])\ndef test_chunks(c):\n    assert run(c) > 0\n"
        new_s = "@pytest.mark.parametrize('c', [2, 4, 7])\ndef test_chunks(c):\n    assert run(c) > 0\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        d_evs = [e for e in evs if e["object"] == "D"]
        self.assertEqual({e["operation"] for e in d_evs}, {"remove", "add"})
        self.assertTrue(all(e["case_retention"] == "partial" for e in d_evs))

    def test_mock_setup_vs_mock_verify_and_k6_projection(self) -> None:
        old_s = "def test_mk(monkeypatch):\n    monkeypatch.setattr(mod, 'a', 1)\n    run()\n"
        new_s = "def test_mk(monkeypatch):\n    monkeypatch.setattr(mod, 'a', 2)\n    run()\n    mod.hook.assert_called_once()\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertEqual(project_events_to_scheme(evs, "K6"), {"H_MOCK", "O"})
        self.assertEqual(project_events_to_scheme(evs, "K5"), {"H", "O"})

    def test_irls_logreg_separable_and_iaa(self) -> None:
        X = [[-2.0, 0.0], [-1.5, 0.1], [1.5, -0.1], [2.0, 0.0]]
        y = [0, 0, 1, 1]
        w, b = _fit_logreg_l2_irls(X, y, l2_reg=0.5)
        preds = _predict_logreg(X, w, b)
        self.assertLess(preds[0], 0.2)
        self.assertGreater(preds[3], 0.8)

        sa = {"m1": {"O", "D"}, "m2": {"G"}, "m3": {"UNKNOWN"}}
        sb = {"m1": {"O"}, "m2": {"G"}, "m3": {"C"}}
        res = compute_inter_annotator_metrics(sa, sb, labels=["O", "D", "C", "H", "G"])
        self.assertEqual(res["per_label"]["O"]["positive_agreement"], 1.0)
        self.assertEqual(res["per_label"]["H"]["positive_agreement"], "NA")


if __name__ == "__main__":
    unittest.main()
