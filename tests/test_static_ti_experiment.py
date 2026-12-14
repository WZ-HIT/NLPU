"""E/F dispatch plan and passive measurement summaries, with no models."""
import json
from pathlib import Path
import tempfile
import unittest

from experiment.test_intention import static_ti_experiment as run, static_ti_usage as usage


class Plan(unittest.TestCase):
    def tearDown(self):
        run.configure(run.OUTPUT)

    def test_generation_two_uses_fresh_groups_and_published_bm25(self):
        run.configure(Path('/tmp/unused-ef2'), generation=2)
        self.assertEqual(run.GROUPS, {'E2':'paged','F2':'full'})
        self.assertEqual(run.full.GROUPS, ('E2','F2'))
        self.assertEqual(run.PREVIOUS.name, 'static-ti-ef-experiment-20261117-v1')
        self.assertEqual(run.MATERIAL_ROOT.name, 'static-ti-bm25-20261118-v1')
        old={'targets':[{'task_id':'pr'+str(pr),'pr':pr,'base_sha':'a'*40,'method':method}
                        for pr in range(30) for method in ('openspec','speckit','cc-sdd')]}
        rows=run.schedule(old)
        self.assertEqual(len(rows),180)
        for group in run.GROUPS:
            self.assertEqual(sum(r['group']==group for r in rows),90)
        self.assertEqual({r['group'] for r in rows},{'E2','F2'})
        for method in ('openspec','speckit','cc-sdd'):
            ordered=[r for r in rows if r['method']==method]
            self.assertEqual(sum(ordered[i]['group']=='E2' for i in range(0,60,2)),15)

    def test_same_90_targets_and_balanced_pair_order(self):
        old={'targets':[{'task_id':'pr'+str(pr),'pr':pr,'base_sha':'a'*40,'method':method}
                        for pr in range(30) for method in ('openspec','speckit','cc-sdd')]}
        rows=run.schedule(old)
        self.assertEqual(len(rows),180)
        for group in ('E','F'):
            self.assertEqual({(r['task_id'],r['method']) for r in rows if r['group']==group},
                             {(r['task_id'],r['method']) for r in old['targets']})
        for method in ('openspec','speckit','cc-sdd'):
            ordered=[r for r in rows if r['method']==method]
            self.assertEqual(sum(ordered[i]['group']=='E' for i in range(0,60,2)),15)
        with self.assertRaises(ValueError):run.schedule({'targets':[]})

    def test_metrics_are_per_task_and_missing_is_unknown(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);prepared=root/'prepared.json'
            targets=[{'task_manifest':{'path':'tasks/'+name+'/task.json'},'task_id':name,
                      'method':'openspec','run_id':'detect-001'} for name in ('a','b')]
            prepared.write_text(json.dumps({'targets':targets}))
            (root/'prepared-groups.json').write_text(json.dumps({'E':{'manifest':str(prepared)}}))
            first=root/'execution-root/tasks/a/runs/openspec/detect/planning-artifacts/.ti-usage/detect-001'
            usage.initialize(first)
            usage.observe(first,'tests/t.py::test_x','a'*40,10)
            usage.observe(first,'tests/t.py::test_x','a'*40,10)
            result=run.metrics_snapshot(root)
            self.assertEqual(result['page2_expansions_observed'],2)
            self.assertEqual(result['distinct_test_exposures'],1)
            self.assertEqual(result['tasks_without_measurement'],1)
            self.assertIsNone(result['rows'][1]['page2_expansions'])


if __name__=='__main__':unittest.main()
