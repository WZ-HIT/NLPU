"""G's model authorization gate and paired delivery accounting."""
from copy import deepcopy
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'sdd-bench/scrapy-sdd'))
from experiment.test_intention import g_experiment as g


class GExperiment(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        g.full.write(self.root/'plan.json',{'groups':['G']})
        self.auth = {'status':'PREPARATION_ONLY','formal_execution_authorized':False,
                     'plan_sha256':g.sha(self.root/'plan.json'),'groups':['G'],'target_limit':90,
                     'budget_policy':'existing_balance_no_topup','retries_allowed':False,'topup_allowed':False}
        g.full.write(self.root/'authorization.json',self.auth)

    def test_preparation_authorization_cannot_dispatch_models(self):
        with patch.object(g.full,'run',side_effect=AssertionError('Model dispatch forbidden')):
            with self.assertRaisesRegex(ValueError,'not authorized'):
                g.run(self.root)

    def test_explicit_dispatch_authorization_is_bound_to_plan_and_limits(self):
        approved = dict(self.auth,status='AUTHORIZED_BY_USER',formal_execution_authorized=True)
        g.full.write(self.root/'authorization.json',approved)
        g.require_dispatch_authorization(self.root)
        for key,value in [('plan_sha256','changed'),('target_limit',91),('retries_allowed',True),('topup_allowed',True)]:
            with self.subTest(key=key):
                g.full.write(self.root/'authorization.json',dict(approved,**{key:value}))
                with self.assertRaises(ValueError):g.require_dispatch_authorization(self.root)

    def test_prepare_all_never_calls_model_runner(self):
        with patch.object(g,'prepare'),patch.object(g,'acceptance'),\
             patch.object(g.full,'run',side_effect=AssertionError('No models')):
            g.prepare_all(self.root)

    def test_labels_are_not_read_before_complete_terminal_barrier(self):
        g.full.write(self.root/'terminal.json',{'targets':{}})
        with patch.object(g.full,'prepared',side_effect=AssertionError('Must stop before loading labels')):
            with self.assertRaisesRegex(ValueError,'90 terminal'):
                g.compare(self.root)

    def test_old_failure_rule_changes_only_recovered_deliveries(self):
        rows = [{'task_id':'positive','method':'openspec','state':'DETECT_SEALED','status':'OK',
                 'prediction':{'testcases':['tests/a.py::test_a'],'invalid':[],'files':['tests/a.py']},
                 'testcase':{'tp':1,'fp':0,'fn':0}},
                {'task_id':'empty','method':'speckit','state':'DETECT_SEALED','status':'NO_POSITIVE_GOLD',
                 'prediction':{'testcases':[],'invalid':[],'files':[]},'testcase':None},
                {'task_id':'normal','method':'cc-sdd','state':'DETECT_SEALED','status':'OK','prediction':{},'testcase':{'tp':1}}]
        before = deepcopy(rows)
        result = g.old_rule_rows(rows,{('positive','openspec'),('empty','speckit')},
                                {'positive':['tests/a.py::test_a'],'empty':[],'normal':['tests/a.py::test_a']})
        self.assertEqual(rows,before)
        self.assertEqual((result[0]['state'],result[0]['testcase']['tp'],result[0]['testcase']['fn']),('FAILED',0,1))
        self.assertEqual((result[1]['state'],result[1]['status'],result[1]['false_alarm_count']),('FAILED','NO_POSITIVE_GOLD',0))
        self.assertEqual(result[2],before[2])


if __name__=='__main__':unittest.main()
