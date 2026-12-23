"""Unit tests for Phase M1-M5 multi-label edit-event extractor, K3-K6 projection, and IAA metrics."""
from __future__ import annotations

from pathlib import Path
import sys
import unittest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from experiment.openspec_routed.v52_m_taxonomy import (
    compute_inter_annotator_metrics,
    extract_multilabel_edit_events,
    project_events_to_scheme,
)


class TestV52MTaxonomy(unittest.TestCase):
    def test_unittest_to_pytest_assert_rewrite_not_m1(self) -> None:
        old_s = "def test_status(self):\n    r = get('/x')\n    self.assertEqual(r.status_code, 200)\n"
        new_s = "def test_status(self):\n    r = get('/x')\n    assert r.status_code == 200\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertTrue(any(e["object"] == "O" and e["operation"] == "rewrite" for e in evs))
        self.assertNotIn("M1", project_events_to_scheme(evs, "L4+"))

    def test_parametrize_delete_and_add_partial_retention(self) -> None:
        old_s = "@pytest.mark.parametrize('c', [1, 2])\ndef test_chunks(c):\n    assert run(c) > 0\n"
        new_s = "@pytest.mark.parametrize('c', [2, 4, 7])\ndef test_chunks(c):\n    assert run(c) > 0\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        d_evs = [e for e in evs if e["object"] == "D"]
        ops = {e["operation"] for e in d_evs}
        self.assertEqual(ops, {"remove", "add"})
        self.assertTrue(all(e["case_retention"] == "partial" for e in d_evs))

    def test_mixed_parametrize_and_warning_oracle(self) -> None:
        old_s = "@pytest.mark.parametrize('x', [1, 2])\ndef test_m(x):\n    assert f(x) == x\n"
        new_s = "@pytest.mark.parametrize('x', [1, 2, 3])\ndef test_m(x):\n    with pytest.warns(UserWarning):\n        assert f(x) == x\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertEqual(project_events_to_scheme(evs, "K5"), {"D", "O"})
        self.assertEqual(project_events_to_scheme(evs, "K3"), {"DC", "O"})
        self.assertEqual(len(project_events_to_scheme(evs, "K5_single")), 1)

    def test_guard_skip_and_warning_filter_isolated_from_oracle(self) -> None:
        old_s = "def test_g():\n    assert f() == 1\n"
        new_s = "@pytest.mark.skipif(True, reason='h2')\ndef test_g():\n    assert f() == 1\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertEqual(project_events_to_scheme(evs, "K5"), {"G"})
        self.assertEqual(project_events_to_scheme(evs, "K4a"), {"HG"})
        self.assertEqual(project_events_to_scheme(evs, "K4b"), {"G"})

    def test_mock_setup_vs_mock_verify_and_k6_projection(self) -> None:
        old_s = "def test_mk(monkeypatch):\n    monkeypatch.setattr(mod, 'a', 1)\n    run()\n"
        new_s = "def test_mk(monkeypatch):\n    monkeypatch.setattr(mod, 'a', 2)\n    run()\n    mod.hook.assert_called_once()\n"
        evs = extract_multilabel_edit_events(old_s, new_s)
        self.assertEqual(project_events_to_scheme(evs, "K6"), {"H_MOCK", "O"})
        self.assertEqual(project_events_to_scheme(evs, "K5"), {"H", "O"})

    def test_inter_annotator_metrics_exact(self) -> None:
        sa = {"m1": {"O", "D"}, "m2": {"G"}, "m3": {"UNKNOWN"}}
        sb = {"m1": {"O"}, "m2": {"G"}, "m3": {"C"}}
        res = compute_inter_annotator_metrics(sa, sb, labels=["O", "D", "C", "H", "G"])
        self.assertEqual(res["n_methods"], 3)
        self.assertEqual(res["per_label"]["O"]["positive_agreement"], 1.0)
        self.assertEqual(res["per_label"]["G"]["positive_agreement"], 1.0)
        self.assertEqual(res["per_label"]["H"]["positive_agreement"], "NA")
        self.assertAlmostEqual(res["unknown_rate"], 1 / 3, places=4)


if __name__ == "__main__":
    unittest.main()
