"""Paired B rerun: weights can alter ranking, never evidence or delivery policy."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import shutil
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

from experiment.test_intention import b01_experiment as controller, b01_materials as materials
from experiment.test_intention import matched_completion as full, matched_pilot as pilot

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'sdd-bench/scrapy-sdd'))


class ScoringAndSchedule(unittest.TestCase):
    def test_180_fresh_targets_are_paired_and_lead_order_balanced(self):
        original={'targets':[dict(group='B',task_id=f'p{p}',pr=p,method=m,pilot=p<3,base_sha=str(p))
                             for p in range(30) for m in full.METHODS]}
        rows=controller.schedule(original)
        self.assertEqual(len(rows),180)
        self.assertEqual(sum(r['group']=='B0' for r in rows),90)
        self.assertFalse(any(r['pilot'] for r in rows))
        pairs=list(zip(rows[::2],rows[1::2]))
        self.assertEqual(sum(a['group']=='B0' for a,b in pairs),45)
        for a,b in pairs:
            self.assertEqual((a['task_id'],a['method'],a['base_sha']),(b['task_id'],b['method'],b['base_sha']))
            self.assertEqual({a['group'],b['group']},{'B0','B1'})
        self.assertEqual(rows,controller.schedule(original))

    def test_rank_changes_but_matching_evidence_and_snippet_priority_stay_fixed(self):
        source=(ROOT/'experiment/test_intention/search_view.py').read_text()
        modified,original,weights=materials.weighted_source(source)
        left=types.ModuleType('b0');right=types.ModuleType('b1')
        exec(compile(source,'b0','exec'),left.__dict__)
        exec(compile(modified,'b1','exec'),right.__dict__)
        self.assertEqual(right.PREVIEW_WEIGHTS,original)
        self.assertEqual(right.WEIGHTS,{**original,**materials.WEIGHTS})
        # Same term and field lengths: B0 prefers owner(5)>calls(4), B1 reverses(2<8).
        def document(identity,field):
            fields=[{'field':field,'ref':'/'+field,'text':'needle','origin':'saved'}]
            return {'id':identity,'path':'tests.py','fields':fields,'vectors':left.vectorize(fields)}
        docs=[document('owner-test','owner'),document('call-test','facts.calls')]
        stats=left.statistics(docs)
        self.assertEqual(left.rank(docs,stats,['needle'])[0][0]['id'],'owner-test')
        self.assertEqual(right.rank(docs,stats,['needle'])[0][0]['id'],'call-test')
        for doc in docs:
            self.assertEqual(left.matches(doc,['needle']),right.matches(doc,['needle']))
        record={'intention':None,'card':{'status':'STATIC_ONLY'}}
        hits=[(doc['fields'][0],'needle') for doc in docs]
        l=left.short_row(docs[0],hits,1.,record)
        r=right.short_row(docs[0],hits,1.,record)
        self.assertEqual(l,r)
        self.assertEqual(r['hit']['field'],'owner')
        # Single-field identity score is exactly 7/8 of B0, including exact-value bonus.
        d=document('identity-test','identity');s=left.statistics([d]);_,h=left.matches(d,['needle'])
        self.assertAlmostEqual(right.score(d,['needle'],h,s,'field-bm25-v1'),
                               left.score(d,['needle'],h,s,'field-bm25-v1')*7/8)
        self.assertEqual(weights['semantic.summary'],3)

    def test_host_gold_is_gated_on_all_180_terminal_outcomes(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);full.write(path/'terminal.json',{'targets':{}})
            with patch.object(full,'prepared',side_effect=AssertionError('No inputs or labels before barrier')):
                with self.assertRaisesRegex(ValueError,'180'):controller.compare(path)

    def test_formal_dispatch_requires_exact_authorization(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d);root=path/'execution-root';root.mkdir()
            full.write(path/'authorization.json',{'status':'PREPARATION_ONLY'})
            with patch.object(controller,'PROJECT',root),patch.object(full,'run') as run:
                with self.assertRaises(AssertionError):controller.run(path)
                run.assert_not_called()


class FreshController(unittest.TestCase):
    def test_runs_180_new_once_and_preserves_each_method_pair_order(self):
        with tempfile.TemporaryDirectory() as directory:
            output=Path(directory);root=output/'execution-root';bench=root/'sdd-bench/scrapy-sdd'
            (bench/'schemas').mkdir(parents=True)
            shutil.copyfile(ROOT/'sdd-bench/scrapy-sdd/schemas/batch-ledger-event-v1.schema.json',
                            bench/'schemas/batch-ledger-event-v1.schema.json')
            full.write(output/'execution-lock.json',{})
            full.write(output/'authorization.json',{'target_limit':180,'budget_policy':'existing_balance_no_topup','groups':['B0','B1']})
            full.write(output/'offline-acceptance.json',{'status':'PASS','execution_lock_sha256':full.first30.sha(output/'execution-lock.json')})
            full.write(output/'reused-rows.json',{'source':'ancestry-only','groups':{'B0':[],'B1':[]}})
            original={'targets':[dict(group='B',task_id=f'p{p}',pr=p,method=m,pilot=False,base_sha=str(p))
                                 for p in range(30) for m in full.METHODS]}
            plan={'targets':controller.schedule(original)};refs={};targets={}
            for group in ('B0','B1'):
                run=bench/'batch/runs'/('round-'+group.lower()*24);run.mkdir(parents=True)
                refs[group]={'manifest':str(run/'prepared-round.json'),'prepared_id':run.name}
            for row in plan['targets']:
                target={'task_id':row['task_id'],'method':row['method'],'run_id':'detect-001','mode':None,'stage':'detect',
                        'task_manifest':Path(refs[row['group']]['manifest']).parent/'tasks'/row['task_id']/'task.json'}
                targets[(row['group'],row['task_id'],row['method'])]=({'batch_id':refs[row['group']]['prepared_id']},target)
            observed={m:[] for m in full.METHODS}
            def execute(**kw):
                task=kw['task_manifest'];group='B0' if task.parts[-4].endswith('b0'*24) else 'B1'
                observed[kw['method']].append((group,task.parent.name));return {'status':'SEALED'}
            with patch.multiple(full,GROUPS=('B0','B1'),TOTAL=180,NEW=180,REUSED=0),\
                 patch.object(full,'prepared',return_value=(plan,refs,targets)),patch.object(full,'check'),\
                 patch.object(full.first30,'execution_environment',return_value=(root,bench)),\
                 patch('batch.stages.detect_targets',side_effect=execute),redirect_stdout(io.StringIO()):
                full.run(output);full.run(output)
            self.assertEqual(sum(map(len,observed.values())),180)
            for method in full.METHODS:
                expected=[(r['group'],r['task_id']) for r in plan['targets'] if r['method']==method]
                self.assertEqual(observed[method],expected)
            journal=pilot.Journal(output/'ledger.sqlite3').rows()
            self.assertEqual(len(journal),180)
            self.assertTrue(all(r['state']=='DETECT_SEALED' and r['starts']==1 for r in journal.values()))


if __name__=='__main__':unittest.main()
