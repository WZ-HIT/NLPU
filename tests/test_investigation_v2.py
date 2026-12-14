"""V2 views, provenance, bounded navigation and audit/finalization gates."""
from collections import Counter
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import unittest

import test_dynamic_intention as fixtures
from experiment.test_intention import dynamic_view, dynamic_view_v2, investigation_bundle, reader, scope_view

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'sdd-bench/scrapy-sdd'))
from batch.public_detect import investigation as audit, contract, decisions
from batch.stages import matched_material_prompt


class InvestigationViews(unittest.TestCase):
    setUp = fixtures.DynamicIntentionTests.setUp
    document = fixtures.DynamicIntentionTests.document
    seal_trace = fixtures.DynamicIntentionTests.seal_trace
    export = fixtures.DynamicIntentionTests.export
    def connected(self):
        self.docs[0]['edges'].append({'caller': self.a, 'callee': self.f,
            'kind': 'observed_python_parent', 'supporting_instances': ['i1']})
        self.seal_trace()
        return self.export()

    def test_compact_membership_order_and_full_witnesses_unchanged(self):
        root = self.connected()
        with dynamic_view.connect(root) as db, reader.connect(root) as evidence:
            old = dynamic_view.shared_rows(db, evidence, self.a)
            new = dynamic_view_v2.shared_rows(db, evidence, self.a)
            self.assertEqual([r['id'] for r in old], [r['id'] for r in new])
            self.assertLess(len(json.dumps(new)), len(json.dumps(old)))
            self.assertFalse(any('source_path' in json.dumps(r) for r in new))
            self.assertEqual(dynamic_view.shared_rows(db,evidence,self.a,self.b),
                             dynamic_view_v2.shared_rows(db,evidence,self.a,self.b))
            self.assertFalse(dynamic_view_v2.shared_rows(db,evidence,self.p)[0]['provided'])

    def test_edges_first_full_inventory_retained_no_instance_splicing(self):
        root = self.export()
        with dynamic_view.connect(root) as db:
            old = dynamic_view.trace_rows(root,db,self.a,0)
            new = dynamic_view_v2.trace_rows(root,db,self.a,0)
            self.assertIn('caller',new[1])
            old_rows = Counter(json.dumps(r,sort_keys=True) for r in old)
            new_rows = Counter(json.dumps(r,sort_keys=True) for r in new if 'key_path' not in r)
            self.assertEqual(old_rows,new_rows)
            self.assertFalse(any(self.f in r.get('key_path',[]) for r in new))
            instance = dynamic_view_v2.trace_rows(root,db,self.a,0,'i2')
            self.assertTrue(all(r.get('execution_id','i2')=='i2' for r in instance))

    def test_exported_standalone_reader_and_pagination_audit(self):
        root = self.connected(); target = self.root/'v2'
        result = investigation_bundle.export(root,target)
        self.assertEqual(result['group'],'D')
        self.assertEqual((target/'.dynamic.sqlite3').read_bytes(),(root/'.dynamic.sqlite3').read_bytes())
        cmd = [sys.executable,'-B',str(target/'read.py'),'--audit-directory',str(self.root/'plan'),
               'shared',self.a,'--limit','1']
        result = subprocess.run(cmd,capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(json.loads(result.stderr)['audit_seq'],1)
        page = json.loads(result.stdout)
        self.assertEqual(page['items'][0]['id'],self.b)
        receipt = audit.load(self.root/'plan')['events'][0]
        self.assertEqual(receipt['neighbors'],[self.b])
        self.assertEqual(receipt['page_bytes'],len(reader.encoded(page).encode()))
        # Old v1 files and source evidence remain exactly hashed.
        from experiment.test_intention.stage_b_bundle import checked
        checked(root); checked(target)

    def test_c_standalone_does_not_import_dynamic_modules(self):
        target = self.root/'C2'; investigation_bundle.export(self.c,target)
        result = subprocess.run([sys.executable,'-B',str(target/'read.py'),'facts',self.a],capture_output=True,text=True)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertFalse((target/'dynamic_view.py').exists())

    def test_scope_keeps_unannotated_methods(self):
        # Existing unit fixture has no P2 database: build the smallest saved P2 inventory.
        with sqlite3.connect(self.c/'.maintenance.sqlite3') as db:
            db.executescript('CREATE TABLE coverage(test_id TEXT,metadata TEXT); '
                             'CREATE TABLE members(test_id TEXT,category TEXT,fact_id TEXT,ordinal INTEGER); '
                             'CREATE TABLE facts(id TEXT,record TEXT);')
            db.executemany('INSERT INTO coverage VALUES(?,?)',[(i,'{}') for i in self.ids])
        with reader.connect(self.c) as db:
            rows = scope_view.rows(self.c,db,['tests/*.py'],'annotation')
            self.assertEqual([r['id'] for r in rows],sorted(self.ids))
            self.assertTrue(all(r['saved_point_counts']['annotations']==0 for r in rows))
            self.assertEqual(scope_view.rows(self.c,db,['tests/absent.py'],'annotation'),[])
            with self.assertRaises(ValueError):scope_view.rows(self.c,db,['../bad'],'annotation')


class InvestigationAudit(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name);self.plan=self.root/'plan'
        self.repo=self.root/'repo';(self.repo/'tests').mkdir(parents=True)
        (self.repo/'tests/test_a.py').write_text('def test_a():\n    assert True\n\ndef test_b():\n    assert True\n')
        self.a='tests/test_a.py::test_a';self.b='tests/test_a.py::test_b'
        self.draft={'candidates':[{'path':'tests/test_a.py','symbols':['test_a'],'reason':'method content'}]}
        self.task={'type':'task','kind':'behavior','requirement':'public change','scope':[],'static_reason':'source-driven behavior investigation'}

    def note(self,**value):return audit.record(self.plan,value)

    def test_query_skip_and_task_required_for_final_candidates(self):
        self.assertFalse(audit.check(self.plan,self.draft)['complete'])
        audit.record(self.plan,self.task)
        self.note(type='seed',id=self.a,trigger='source read',action='skip',reason='specific budget tradeoff; relation unknown')
        self.assertTrue(audit.check(self.plan,self.draft)['complete'])
        # C common task/static audit has no dynamic query obligation.
        self.assertTrue(audit.check(self.plan,self.draft,'C')['complete'])

    def test_paging_and_neighbor_need_explicit_outcomes(self):
        audit.record(self.plan,self.task)
        self.note(type='seed',id=self.a,trigger='candidate source',action='query',reason='look for overlooked assertions')
        page={'items':[{'id':self.b,'shared_functions':1}], 'offset':0,'next_offset':1,'total_units':2}
        seq=audit.observe(self.plan,['shared',self.a],page)
        self.assertFalse(audit.check(self.plan,self.draft)['complete'])
        self.note(type='page',query_seq=seq,action='continue',reason='inspect another bounded page')
        self.note(type='neighbor',id=self.b,seed=self.a,state='deferred',reason='budget; not excluded',refs=[])
        errors=audit.check(self.plan,self.draft)['errors']
        self.assertTrue(any(e.startswith('CONTINUATION_RECEIPT') for e in errors))
        audit.observe(self.plan,['shared',self.a,'--offset','1'],dict(page,items=[],offset=1,next_offset=None))
        self.assertTrue(audit.check(self.plan,self.draft)['complete'])
        self.note(type='neighbor',id=self.b,seed=self.a,state='checked',reason='re-read method',refs=['tests/test_a.py:4'])
        self.assertFalse(audit.check(self.plan,self.draft)['complete'])
        record={'id':self.b,'task_requirement':'public change','state':'excluded','edit_scope':'helper_only',
                'method_edit_reason':'only helper changes','support':[],'against':['method assertions unaffected'],
                'unknowns':[],'exposure':{'stage':'source_expanded','refs':['tests/test_a.py:4']}}
        self.assertTrue(decisions.save(self.plan,record,self.repo)['saved'])
        self.assertTrue(audit.check(self.plan,self.draft)['complete'])

    def test_deferred_neighbors_cannot_be_selected(self):
        audit.record(self.plan,self.task)
        audit.observe(self.plan,['shared',self.a],{'items':[{'id':self.b,'shared_functions':1}],'next_offset':None})
        self.note(type='seed',id=self.a,trigger='source',action='query',reason='check relation')
        self.note(type='seed',id=self.b,trigger='neighbor',action='skip',reason='budget')
        self.note(type='neighbor',id=self.b,seed=self.a,state='deferred',reason='not checked',refs=[])
        draft={'candidates':[{'path':'tests/test_a.py','symbols':['test_b'],'reason':'unsafe blanket inclusion'}]}
        self.assertTrue(any(e.startswith('DEFERRED_NEIGHBOR_SELECTED') for e in audit.check(self.plan,draft)['errors']))

    def test_finalization_gate_only_for_v2(self):
        contract.save_draft(self.plan,self.draft,[])
        bundle=self.repo/'test-intentions';bundle.mkdir()
        (bundle/'manifest.json').write_text(json.dumps({'representation_format':'dynamic-intention-v2','material_group':'D'}))
        self.assertEqual(contract.finalize(self.plan,self.repo)['status'],'INVESTIGATION_INCOMPLETE')
        self.assertFalse((self.plan/'detection-draft.json').exists())
        audit.record(self.plan,self.task)
        self.note(type='seed',id=self.a,trigger='method source',action='skip',reason='explicit budget stop')
        self.assertEqual(contract.finalize(self.plan,self.repo)['status'],'PUBLISHED')

    def test_host_seal_refuses_missing_v2_audit_even_without_public_finalize(self):
        from unittest.mock import patch
        from batch import stages
        from batch.core import BatchError
        task=self.root/'task';workspace=task/'runs/openspec/detect/workspace'
        (workspace/'test-intentions').mkdir(parents=True)
        (workspace/'test-intentions/manifest.json').write_text(json.dumps(
            {'representation_format':'dynamic-intention-v2','material_group':'D'}))
        planning=task/'runs/openspec/detect/planning-artifacts';planning.mkdir()
        manifest=task/'task.json';manifest.write_text('{}')
        output=task/'runs/openspec/detect/executions/run-1/attempt-1'
        def fake_agent(**kwargs):
            (planning/'detection-draft.json').write_text('{"candidates":[]}')
            return 'a'*64,'b'*64
        with patch.object(stages,'_task_context',return_value=(
                {'task_id':'task','baseline':{'base_sha':'a'*40}},task,'a'*40)), \
             patch.object(stages,'_preflight_ready'), \
             patch.object(stages,'_run_compose_agent',side_effect=fake_agent):
            with self.assertRaises(BatchError) as caught:
                stages.detect_targets(task_manifest=manifest,method='openspec',run_id='run-1',
                    output=output,bench=ROOT/'sdd-bench/scrapy-sdd',repository_root=self.root,
                    dry_run=False,localization_protocol='testcase-v1')
        self.assertEqual(caught.exception.code,'INVESTIGATION_INCOMPLETE')
        self.assertFalse((task/'runs/openspec/update/sealed-input').exists())

    def test_bad_records_and_symlinks_rejected(self):
        with self.assertRaises(ValueError):audit.record(self.plan,{'type':'query'})
        with self.assertRaises(ValueError):audit.record(self.plan,dict(self.task,scope='bad'))
        self.plan.symlink_to(self.repo,target_is_directory=True)
        with self.assertRaises(ValueError):audit.record(self.plan,self.task)

    def test_skip_cannot_hide_an_actual_query(self):
        audit.record(self.plan,self.task)
        self.note(type='seed',id=self.a,trigger='method',action='skip',reason='not queried')
        audit.observe(self.plan,['shared',self.a],{'items':[],'next_offset':None})
        self.assertTrue(any(e.startswith('SEED_SKIP_CONTRADICTS_QUERY') for e in audit.check(self.plan,self.draft)['errors']))

    def test_prompt_v1_unchanged_v2_common_policy(self):
        self.assertEqual(matched_material_prompt('D'),matched_material_prompt('D',1))
        for g in 'CD':
            self.assertTrue(matched_material_prompt(g,2).startswith(matched_material_prompt(g,1)))
            self.assertIn('including methods lacking matching syntax',matched_material_prompt(g,2))
            self.assertIn('source_expanded',matched_material_prompt(g,2))


if __name__=='__main__':unittest.main()
