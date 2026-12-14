"""D2 dispatch must honor exactly the authorized new group and 90-start bound."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

from experiment.test_intention import dynamic_d2_experiment as driver, matched_completion as full
from experiment.test_intention import dynamic_d2_wait as waiter

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'sdd-bench/scrapy-sdd'))


class D2Dispatch(unittest.TestCase):
    def setUp(self):
        before={k:getattr(full,k) for k in ['OUTPUT','GROUPS','TOTAL','NEW','REUSED']}
        self.addCleanup(lambda:[setattr(full,k,v) for k,v in before.items()])
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.output=Path(self.tmp.name);self.root=self.output/'execution-root'
        self.bench=self.root/'sdd-bench/scrapy-sdd';(self.bench/'schemas').mkdir(parents=True)
        shutil.copyfile(ROOT/'sdd-bench/scrapy-sdd/schemas/batch-ledger-event-v1.schema.json',self.bench/'schemas/batch-ledger-event-v1.schema.json')
        driver.configure(self.output)
        full.write(self.output/'execution-lock.json',{})
        full.write(self.output/'authorization.json',{'groups':['D2'],'target_limit':90,'budget_policy':'existing_balance_no_topup'})
        full.write(self.output/'offline-acceptance.json',{'status':'PASS','execution_lock_sha256':full.first30.sha(self.output/'execution-lock.json')})
        full.write(self.output/'reused-rows.json',{'source':'no reused predictions','groups':{'D2':[]}})
        directory=self.bench/'batch/runs'/('round-'+'e'*24);directory.mkdir(parents=True)
        self.refs={'D2':{'manifest':str(directory/'prepared-round.json'),'prepared_id':directory.name}}
        self.plan={'targets':[]};self.targets={}
        for pr in range(30):
            for method in full.METHODS:
                task='pr'+str(pr);self.plan['targets'].append({'group':'D2','task_id':task,'method':method,'pilot':False})
                target={'task_id':task,'method':method,'stage':'detect','mode':None,'run_id':'detect-001',
                        'task_manifest':directory/'tasks'/task/'task.json'}
                self.targets[('D2',task,method)]=({},target)

    def invoke(self,fake):
        with patch.object(full,'prepared',return_value=(self.plan,self.refs,self.targets)),patch.object(full,'check'), \
             patch.object(full.first30,'execution_environment',return_value=(self.root,self.bench)), \
             patch('batch.stages.detect_targets',side_effect=fake),redirect_stdout(io.StringIO()):
            full.run(self.output)

    def test_exactly_90_new_d2_starts_and_no_retry(self):
        calls=[];self.invoke(lambda **kw:calls.append(kw['output']) or {'status':'SEALED'})
        state=full.status(self.output)
        self.assertEqual((len(calls),state['new_formal_starts'],state['terminal'],state['reused']),(90,90,90,0))
        self.invoke(lambda **kw:self.fail('No retries'))
        terminal=full.read(self.output/'terminal.json')
        self.assertEqual(set(terminal['ledgers']),{'D2'})
        self.assertTrue(all(k.startswith('D2:') for k in terminal['targets']))

    def test_rejects_old_d_or_broadened_c_d2_authorization(self):
        for groups in (['D'],['C','D2']):
            full.write(self.output/'authorization.json',{'groups':groups,'target_limit':90,'budget_policy':'existing_balance_no_topup'})
            with self.assertRaisesRegex(ValueError,'authorization'):
                self.invoke(lambda **kw:self.fail('Unauthorized provider call'))

    def test_balance_refusal_stops_dispatch_without_topup_or_retry(self):
        calls=[]
        def fail(**kw):
            calls.append(kw['output']);raise RuntimeError('insufficient_balance')
        self.invoke(fail)
        self.assertLessEqual(len(calls),3)
        self.assertEqual(full.status(self.output)['terminal'],90)
        self.assertGreater(full.status(self.output)['states']['BLOCKED'],0)


class D2RuntimeWait(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.output=Path(self.tmp.name)
        full.write(self.output/'plan.json',{'groups':['D2'],'targets':[{} for _ in range(90)]})
        digest=waiter.sha(self.output/'plan.json')
        full.write(self.output/'execution-lock.json',{'plan_sha256':digest})
        full.write(self.output/'authorization.json',{'groups':['D2'],'target_limit':90,
            'budget_policy':'existing_balance_no_topup','retries_allowed':False,'topup_allowed':False,'plan_sha256':digest})

    def test_preparation_resume_never_retries_a_formal_target(self):
        import sqlite3
        self.assertEqual(waiter.safe_to_resume(self.output)['groups'],['D2'])
        with sqlite3.connect(self.output/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT,state TEXT,starts INTEGER)')
            db.execute('INSERT INTO targets VALUES(?,?,?)',('D2:p:openspec','BLOCKED',0))
        with self.assertRaisesRegex(ValueError,'NO_AUTOMATIC_RETRY'):
            waiter.safe_to_resume(self.output)

    def test_changed_authorization_and_terminal_outcomes_block_resume(self):
        full.write(self.output/'terminal.json',{'targets':{}})
        with self.assertRaisesRegex(ValueError,'OUTCOMES_ALREADY_EXIST'):
            waiter.safe_to_resume(self.output)
        (self.output/'terminal.json').unlink()
        auth=full.read(self.output/'authorization.json');auth['groups']=['C','D2']
        full.write(self.output/'authorization.json',auth)
        with self.assertRaisesRegex(ValueError,'AUTHORIZATION_OR_PLAN'):
            waiter.safe_to_resume(self.output)

    def test_runtime_check_cannot_delete_another_container(self):
        class Response:
            status=200
            def read(self):return json.dumps({'Config':{'Labels':{'nlpu.experiment':'someone-else'}},'State':{'Running':False}}).encode()
        class Connection:
            def __init__(self):self.requests=[]
            def request(self,*args):self.requests.append(args)
            def getresponse(self):return Response()
            def close(self):pass
        connection=Connection()
        with patch.object(waiter,'Docker',return_value=connection):
            ready,reason=waiter.runtime_ready('sha256:fixture','name')
        self.assertFalse(ready);self.assertIn('NAME_CONFLICT',reason)
        self.assertEqual([r[0] for r in connection.requests],['GET'])


if __name__=='__main__':unittest.main()
