"""Offline G protocol checks: real bundle/CLI, interrupted writes and host delivery."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

PROJECT=Path(__file__).resolve().parents[1]
BENCH=PROJECT/'sdd-bench/scrapy-sdd'
sys.path.insert(0,str(BENCH))
from batch.public_detect import iteration as it,contract
from batch import g_iteration as host,stages
from batch.core import BatchError,canonical_sha256,sha256_file
from experiment.test_intention import static_ti_bundle as ti,g_bundle,g_reader,g_search,static_ti_reader
from experiment.test_intention.static_call_graph import build as graph_build,sha,write_json


class GProtocol(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fixture=tempfile.TemporaryDirectory()
        cls.shared=Path(cls.fixture.name)
        cls.repository=cls.shared/'repo'
        (cls.repository/'tests').mkdir(parents=True)
        code="def helper(value): print(value)\n"+''.join(
            f"def test_{i:03d}(): helper('broad')\n" for i in range(105))
        (cls.repository/'tests/test_x.py').write_text(code)
        ti.build_pair(cls.repository,'a'*40,cls.shared/'ti')
        material=cls.shared/'ti/paged'
        ids=cls.ids=[f'tests/test_x.py::test_{i:03d}' for i in range(105)]
        with sqlite3.connect(material/'.dynamic.sqlite3') as db:
            db.executescript('''CREATE TABLE methods(id TEXT PRIMARY KEY,status TEXT,expected INTEGER,valid INTEGER,
                production_count INTEGER,shallow_count INTEGER,graph TEXT);
                CREATE TABLE coverage(test_id TEXT,function TEXT,depth INTEGER,path TEXT,PRIMARY KEY(test_id,function));
                CREATE TABLE frequencies(function TEXT PRIMARY KEY,tests INTEGER);''')
            for number,identity in enumerate(ids):
                db.execute('INSERT INTO methods VALUES(?,?,?,?,NULL,NULL,NULL)',
                           (identity,'partial' if number==104 else 'complete',1,1))
                if number==104:continue
                for function in ['pkg/core.py::common']+(['pkg/core.py::rare'] if number in (0,1,3) else []):
                    path={'execution_id':identity+'#1','nodes':[identity,function]}
                    db.execute('INSERT INTO coverage VALUES(?,?,?,?)',(identity,function,1,json.dumps(path)))
            db.executemany('INSERT INTO frequencies VALUES(?,?)',[('pkg/core.py::common',104),('pkg/core.py::rare',3)])
        manifest=json.loads((material/'manifest.json').read_text())
        manifest['files']['.dynamic.sqlite3']=sha(material/'.dynamic.sqlite3')
        write_json(material/'manifest.json',manifest)
        graph_build(cls.repository,'a'*40,cls.shared/'graphs',material/'manifest.json')
        g_bundle.build(material,cls.shared/'graphs',cls.shared/'g')

    @classmethod
    def tearDownClass(cls):cls.fixture.cleanup()

    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name); self.material=self.root/'material'
        shutil.copytree(self.shared/'g',self.material)
        self.directory=self.root/'planning';self.execution=self.root/'execution';self.execution.mkdir()
        self.context=it.make_context(self.material,'task','openspec','run-1','workspace','task-hash')
        it.initialize(self.directory,self.context)

    def call(self,*args):
        output=io.StringIO()
        with redirect_stdout(output):code=g_reader.main(list(args),root=self.material)
        self.assertEqual(code,0,output.getvalue())
        return json.loads(output.getvalue())

    def change(self,number=1,ids=None,**kwargs):
        ids=[self.ids[0]] if ids is None else ids
        value={'round':number,'upsert':[{'id':i,'state':'selected','reason':'Explicit task and TI call'} for i in ids],
               'more_leads':False,'converged':True}
        if number==1:value['seeds']=[self.ids[0]]
        value.update(kwargs);return value

    def commit(self,**kwargs):return it.commit(self.directory,self.material,self.change(**kwargs))

    def log(self,budget=False):
        event={'type':'turn.failed','error':{'message':'shared rollout token budget exhausted'}} if budget else {'type':'turn.completed'}
        (self.execution/'agent.jsonl').write_text(json.dumps(event)+'\n')

    def test_menu_is_index_and_pages_reconstruct_unchanged_ti(self):
        menu=self.call('menu',self.ids[0])
        self.assertEqual(set(menu),{'test','test intention','shared','call tree'})
        self.assertEqual(menu['shared']['count'],103)
        first=self.call('show',self.ids[0]);second=self.call('show',self.ids[0],'--page','2')
        with static_ti_reader.connect(self.material) as db:
            self.assertEqual({**first,**second},static_ti_reader.load(db,self.ids[0]))
        self.assertEqual(set(first),set(static_ti_reader.FIRST))
        self.assertNotIn('calls',menu['call tree'])
        self.assertNotIn('root_depth',menu['call tree'])
        self.assertEqual(menu['call tree']['depth'],2)
        intention=menu['test intention']
        self.assertEqual(set(intention),{'page1','page2','read'})
        self.assertEqual(intention['read'],'match TEST_ID --ref /FIELD_PATH')
        self.assertEqual(intention['page1'],list(static_ti_reader.FIELDS[:10]))
        self.assertEqual(intention['page2'],[
            'inputs','operations','environment_mock','maintenance.annotations',
            'maintenance.inheritance','maintenance.context_calls','maintenance.imports',
            'maintenance.guards','location','evidence','uncertainties','extraction'])
        for field in intention['page1']+intention['page2']:
            ref='/'+field.replace('.','/')
            expected={**first,**second}
            for part in field.split('.'):
                expected=expected[part]
            self.assertEqual(self.call('match',self.ids[0],'--ref',ref),
                             {'identity':self.ids[0],'ref':ref,'value':expected})

    def test_search_100_compact_and_scores_use_g_calibration(self):
        result=self.call('search','--query','broad')
        self.assertEqual((len(result['items']),result['total'],result['next_offset']),(100,105,100))
        with static_ti_reader.connect(self.material) as db:
            expected=g_search.search(db,['broad'])
        self.assertEqual([(r['identity'],r['score']) for r in result['items']],
                         [(r['identity'],r['score']) for r in expected[:100]])
        self.assertTrue(all(len(r['snippet'])<=120 and set(r)=={'identity','score','fields','snippet','menu'} for r in result['items']))
        details=self.call('search','--query','broad','--details','--limit','1')['items'][0]
        ref=details['matches'][0]['ref']
        self.assertIn('value',self.call('match',details['identity'],'--ref',ref))
        self.assertEqual(len(self.call('search','--query','broad','--offset','100')['items']),5)

    def test_tree_preserves_two_layers_and_standalone_reader(self):
        tree=self.call('tree',self.ids[0])
        self.assertEqual(tree['calls'][0]['branches'][0]['depth'],1)
        self.assertEqual(tree['calls'][0]['branches'][0]['calls'][0]['depth'],2)
        result=subprocess.run([sys.executable,str(self.material/'read.py'),'menu',self.ids[0]],
                              text=True,capture_output=True,check=True)
        self.assertEqual(json.loads(result.stdout)['test'],self.ids[0])
        result=subprocess.run([sys.executable,str(self.material/'read.py'),'search','--query','broad','--limit','1'],
                              text=True,capture_output=True,check=True)
        with static_ti_reader.connect(self.material) as db:
            expected=g_search.search(db,['broad'])[0]
        self.assertEqual(json.loads(result.stdout)['items'][0]['score'],expected['score'])
        self.assertEqual(ti.validate(self.material)['material_group'],'G')
        self.assertFalse((self.material/'__pycache__').exists())

    def test_multi_seed_pool_deduplicates_functions_and_uses_full_pages(self):
        self.commit(seeds=self.ids[:2],ids=self.ids[:2])
        result=it.neighbors(self.directory,self.material)
        self.assertEqual((result['total'],len(result['items']),result['next_offset']),(102,20,20))
        first=result['items'][0]
        self.assertEqual((first['identity'],first['shared_functions'],first['matched_seed_count'],first['rarest_function_test_count']),
                         (self.ids[3],2,2,3))
        collected=[];offset=0
        while True:
            page=it.neighbors(self.directory,self.material,offset)
            collected+=page['items']
            if page['next_offset'] is None:break
            offset=page['next_offset']
        self.assertEqual(len({r['identity'] for r in collected}),102)
        self.assertFalse(set(self.ids[:2])&{r['identity'] for r in collected})
        witness=self.call('shared',self.ids[0],'--with',self.ids[3],'--directory',str(self.directory))
        self.assertEqual(witness['total'],2)

    def test_seed_gate_is_count_and_identity_only(self):
        # No source-reading, confidence or support-list field is required.
        self.commit(ids=[],converged=False,more_leads=True)
        self.assertEqual(it.status(self.directory,self.material)['pending'],1)
        self.assertEqual(it.status(self.directory,self.material)['confirmed'],0)

    def test_seed_invalid_counts_duplicates_and_unknown_ids(self):
        for seeds in [[],self.ids[:6],[self.ids[0]]*2,['tests/missing.py::test_x']]:
            with self.assertRaises(ValueError):self.commit(seeds=seeds)

    def test_missing_seed_evidence_stays_unknown(self):
        self.commit(seeds=[self.ids[104]],ids=[self.ids[104]])
        page=it.neighbors(self.directory,self.material)
        self.assertEqual(page['items'],[])
        self.assertEqual(page['seed_statuses'][self.ids[104]],'partial')

    def test_no_recursive_neighbor_expansion_or_second_seed_selection(self):
        self.commit(converged=False,more_leads=True)
        with patch.object(it,'frozen_pool',side_effect=AssertionError('second expansion')):
            self.commit(number=2,ids=[self.ids[3]])
        with self.assertRaises(ValueError):self.commit(number=3,seeds=[self.ids[3]])
        with self.assertRaises(ValueError):it.witness_allowed(self.directory,self.material,self.ids[3],self.ids[4])

    def test_withdrawal_empty_prediction_and_no_iteration_cap(self):
        self.commit(converged=False,more_leads=True)
        for number in range(2,7):
            update={'id':self.ids[0],'state':'excluded','reason':'A helper-only change suffices'}
            self.commit(number=number,ids=[],upsert=[update],converged=number==6,more_leads=number!=6)
        self.assertEqual(it.status(self.directory,self.material)['confirmed'],0)
        it.finalize(self.directory,self.material)
        self.log()
        result=host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')
        self.assertEqual(result['status'],'NORMAL')
        self.assertEqual(json.loads((self.directory/'detection-draft.json').read_text()),{'candidates':[]})

    def test_pending_or_open_lead_prevents_convergence(self):
        with self.assertRaisesRegex(ValueError,'CONVERGENCE'):
            self.commit(enqueue=[self.ids[4]])
        with self.assertRaisesRegex(ValueError,'CONVERGENCE'):
            self.commit(more_leads=True)
        self.assertEqual(it.status(self.directory,self.material)['round'],0)

    def test_interrupted_head_write_does_not_commit_new_round(self):
        first=self.commit(converged=False,more_leads=True)
        atomic=contract.atomic_json
        def interrupted(path,value):
            if Path(path).name=='head.json':raise OSError('injected interrupted commit')
            return atomic(path,value)
        with patch.object(contract,'atomic_json',side_effect=interrupted):
            with self.assertRaises(OSError):self.commit(number=2,ids=[self.ids[3]])
        self.log(budget=True)
        result=host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')
        self.assertEqual(result['snapshot'],first['snapshot'])
        self.assertEqual(result['round'],1)

    def test_corrupt_latest_committed_snapshot_falls_back_to_older_valid(self):
        self.commit(converged=False,more_leads=True)
        self.commit(number=2,ids=[self.ids[3]])
        (it.safe_root(self.directory)/'round-000002.json').write_text('{incomplete')
        self.log(budget=True)
        result=host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')
        self.assertEqual(result['round'],1)
        self.assertEqual(len(result['skipped_invalid']),1)

    def test_budget_recovers_pending_round_and_overwrites_partial_final_draft(self):
        self.commit(converged=False,more_leads=True,enqueue=[self.ids[4]])
        (self.directory/'detection-draft.json').write_text('{incomplete')
        (self.execution/'detection-draft.json').write_text('{incomplete')
        self.log(budget=True)
        result=host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')
        self.assertEqual((result['status'],result['pending'],result['agent_completed'],result['old_delivery_rule']),
                         ('ROLLOUT_RECOVERED',1,False,'FAILURE'))
        self.assertEqual(len(json.loads((self.execution/'detection-draft.json').read_text())['candidates']),1)

    def test_other_failures_and_tool_text_do_not_trigger_budget_recovery(self):
        self.commit(converged=False,more_leads=True)
        for event in [{'type':'item.completed','text':'shared rollout token budget exhausted'},
                      {'type':'turn.failed','error':{'message':'network failure'}},
                      {'type':'turn.failed','error':{'message':'tool output: shared rollout token budget exhausted'}}]:
            (self.execution/'agent.jsonl').write_text(json.dumps(event)+'\n')
            self.assertFalse(it.budget_exhausted(self.execution/'agent.jsonl'))
            with self.assertRaises((ValueError,OSError)):host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')

    def test_no_snapshot_context_change_and_workspace_change_block_delivery(self):
        self.log(budget=True)
        with self.assertRaisesRegex(ValueError,'NO_COMMITTED'):host.finish(self.directory,self.material,self.execution,self.repository,self.context,'workspace')
        self.commit()
        with self.assertRaisesRegex(ValueError,'WORKSPACE_CHANGED'):host.finish(self.directory,self.material,self.execution,self.repository,self.context,'modified')
        with self.assertRaisesRegex(ValueError,'CONTEXT_CHANGED'):
            host.finish(self.directory,self.material,self.execution,self.repository,{**self.context,'session_id':'other'},'workspace')

    def test_finalization_and_invalid_method_edits(self):
        self.commit(converged=False,more_leads=True)
        with self.assertRaises(ValueError):it.finalize(self.directory,self.material)
        with self.assertRaises(ValueError):self.commit(number=2,ids=['tests/bad.py::test_x'])
        self.commit(number=2)
        it.finalize(self.directory,self.material)
        with self.assertRaises(ValueError):self.commit(number=3)

    def test_native_reminder_override_only_for_g_and_g_prompt_has_no_old_audit(self):
        self.assertNotIn('reminder_at_remaining_tokens',stages._formal_launch())
        self.assertIn('reminder_at_remaining_tokens=[10000]',stages._formal_launch(g_iteration=True))
        prompt=host.prompt('openspec','/planning','proposal, tasks')
        self.assertIn(it.REMINDER,prompt)
        self.assertNotIn('decisions.py save',prompt)
        self.assertNotIn('contract.py save',prompt)
        self.assertIn('do not inspect original test or production source',prompt)
        self.assertIn('No original-source verification',g_bundle.GUIDE)

    def test_actual_stage_seals_recovered_snapshot_without_model(self):
        task=self.root/'task'
        workspace=task/'runs/openspec/detect/workspace'
        shutil.copytree(self.repository,workspace)
        shutil.copytree(self.material,workspace/'test-intentions')
        (task/'experiment-inputs').mkdir()
        (task/'experiment-inputs/task.md').write_text('Migrate the explicit broad call')
        write_json(task/'test-intention.json',{'entrypoint':'test-intentions/README.md',
                    'manifest_sha256':sha(workspace/'test-intentions/manifest.json')})
        write_json(task/'initial-workspaces.json',{'workspaces':[{'method':'openspec',
            'initial_workspace_sha256':stages._workspace_content_sha256(workspace)}]})
        manifest=task/'task-manifest.json';manifest.write_text('{}')
        output=task/'runs/openspec/detect/executions/run-1'
        planning=task/'runs/openspec/detect/planning-artifacts'
        def fake_agent(**kwargs):
            self.assertIn('iteration.py commit',kwargs['prompt'])
            self.assertNotIn('contract.py save',kwargs['prompt'])
            it.commit(planning,workspace/'test-intentions',self.change(converged=False,more_leads=True))
            (output/'agent.jsonl').write_text(json.dumps({'type':'turn.failed','error':{
                'message':'shared rollout token budget exhausted'}})+'\n')
            (output/'rendered-compose.yaml').write_text('offline simulated runtime')
            return sha(output/'agent.jsonl'),sha(output/'rendered-compose.yaml')
        with patch.object(stages,'_task_context',return_value=({'task_id':'task','baseline':{'base_sha':'a'*40}},task,'a'*40)), \
                patch.object(stages,'_preflight_ready'),patch.object(stages,'_run_compose_agent',side_effect=fake_agent):
            result=stages.detect_targets(task_manifest=manifest,method='openspec',run_id='run-1',output=output,
                                        bench=BENCH,repository_root=self.root,dry_run=False,localization_protocol='testcase-v1')
        self.assertEqual(result['status'],'SEALED')
        delivered=json.loads((output/'g-delivery.json').read_text())
        self.assertEqual(delivered['status'],'ROLLOUT_RECOVERED')
        sealed=json.loads((output/'detection-manifest.json').read_text())
        self.assertEqual(sealed['candidates'][0]['symbols'],['test_000'])
        self.assertFalse(delivered['agent_completed'])

    def test_real_launcher_only_suppresses_explicit_g_budget_exit(self):
        task=self.root/'launch-task';task.mkdir()
        (task/'compose.yaml').write_text('services: {}')
        material=task/'runs/openspec/detect/workspace/test-intentions'
        material.mkdir(parents=True)
        write_json(material/'manifest.json',{'representation_format':it.FORMAT})
        output=self.root/'launch-output';output.mkdir()
        log=json.dumps({'type':'turn.failed','error':{'message':'shared rollout token budget exhausted'}})+'\n'
        def process(args,**kwargs):
            return subprocess.CompletedProcess(args,1 if 'run' in args else 0,stdout=log if 'run' in args else 'compose',stderr='')
        with patch.object(stages.subprocess,'run',side_effect=process):
            result=stages._run_compose_agent(task_root=task,bench=BENCH,method='openspec',stage='detect',
                       run_id='budget',mode=None,env={},prompt='offline',output=output,override=None)
        self.assertEqual(result[0],sha(output/'agent.jsonl'))
        self.assertEqual(json.loads((output/'g-process.json').read_text())['returncode'],1)
        # Same runtime failure in a legacy format retains the existing failure path.
        write_json(material/'manifest.json',{'representation_format':'legacy'})
        with patch.object(stages.subprocess,'run',side_effect=process):
            with self.assertRaises(BatchError):
                stages._run_compose_agent(task_root=task,bench=BENCH,method='openspec',stage='detect',
                       run_id='legacy',mode=None,env={},prompt='offline',output=output,override=None)


if __name__=='__main__':unittest.main()
