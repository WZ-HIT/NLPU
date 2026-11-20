import unittest
from experiment.test_intention.b01_rank_audit import compare_lists,parse,parse_batch,summarize


class RankAudit(unittest.TestCase):
    def test_literal_shell_arguments_keep_spaces_and_camel_case(self):
        value=parse("/bin/bash -lc 'python3 test-intentions/read.py search --query \"ResponseType\" --query \"open browser\" --mode and --search-field facts.calls'")
        self.assertEqual(value['query'],['ResponseType','open browser'])
        self.assertEqual(value['mode'],'and')
        self.assertEqual(value['search_field'],['facts.calls'])

    def test_redirect_does_not_become_query(self):
        value=parse("/bin/bash -c 'python3 test-intentions/read.py search --query skip 2>&1 || true'")
        self.assertEqual(value['query'],['skip'])

    def test_loops_and_python_programs_are_not_executed_or_guessed(self):
        for command in ["for q in 'a' 'b'; do python3 test-intentions/read.py search --query $q; done",
                        "python3 - <<'PY'\ncmd=['test-intentions/read.py','search']\nPY"]:
            with self.assertRaises(ValueError):parse(command)

    def test_single_field_filter_and_cursor_are_preserved(self):
        value=parse("python3 test-intentions/read.py search --query=.type --search-field=facts.assertions --cursor=abc --limit 20")
        self.assertEqual((value['query'],value['search_field'],value['cursor'],value['limit']),(['.type'],['facts.assertions'],'abc',20))

    def test_swaps_are_distinct_from_membership_changes(self):
        value=compare_lists(list('abcdefghijkl'),list('bacdefghijkl'))
        self.assertTrue(value['top1_changed'])
        self.assertEqual(value['cutoffs']['8']['common'],8)
        self.assertFalse(value['cutoffs']['8']['ordered_identical'])
        self.assertEqual(value['cutoffs']['8']['same_position'],6)

    def test_small_result_sets_do_not_fake_k_candidates(self):
        row=dict(compare_lists(['a','b'],['b','a']),default_first_page={'ordered_identical':False})
        value=summarize([row]);self.assertEqual(value['cutoffs']['8']['all_nonempty']['mean_common_count'],2)
        self.assertEqual(value['cutoffs']['8']['at_least_k']['queries'],0)

    def test_candidate_universe_must_stay_fixed(self):
        with self.assertRaisesRegex(ValueError,'universe'):compare_lists(['a'],['b'])

    def test_batch_requires_complete_one_response_per_reader(self):
        command="/bin/bash -c 'python3 test-intentions/read.py search --query a; python3 test-intentions/read.py search --query b'"
        values=parse_batch(command,'{"items":[]}\n{"items":[]}')
        self.assertEqual([a['query'] for a,r in values],[['a'],['b']])
        with self.assertRaisesRegex(ValueError,'count_mismatch'):parse_batch(command,'{"items":[]}')

    def test_batch_does_not_treat_show_or_error_response_as_successful_search(self):
        command="python3 test-intentions/read.py show ID || true; python3 test-intentions/read.py search --query b"
        values=parse_batch(command,'{"error":"unknown"}\n{"items":[]}')
        self.assertEqual([a['query'] for a,r in values],[['b']])


if __name__=='__main__':unittest.main()
