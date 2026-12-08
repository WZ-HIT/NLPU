import importlib.util
from pathlib import Path
import tempfile
import unittest
from experiment.test_intention import b2baseline as run

class B2NativeTests(unittest.TestCase):
    def stages(self):
        path=run.PROJECT/'sdd-bench/scrapy-sdd/batch/stages.py'
        import sys
        sys.path.insert(0,str(path.parent.parent))
        from batch import stages
        return stages

    def test_one_session_per_pr_not_three_duplicate_sources(self):
        rows=[dict(task_id='pr'+str(p),pr=p,base_sha='a'*40,group='B2',method=m) for p in range(30) for m in ('openspec','speckit','cc-sdd')]
        result=run.schedule({'prs':list(range(30)),'targets':rows})
        self.assertEqual(len(result),30)
        self.assertEqual({r['method'] for r in result},{'native'})
        self.assertEqual({r['group'] for r in result},{'B2baseline'})

    def test_prompt_keeps_B2_judgment_TI_and_delivery_removes_SDD(self):
        stages=self.stages();text=run.native_prompt(stages)
        self.assertNotIn('Perform only the openspec',text)
        self.assertNotIn('Complete required SDD planning artifacts',text)
        self.assertNotIn('/run/sdd-public/tool.py',text)
        self.assertNotIn('/workspace/openspec',text)
        self.assertIn('Do not invoke SDD tools',text)
        self.assertIn('save --directory /workspace/results',text)
        self.assertIn('finalize --directory /workspace/results',text)
        self.assertIn('decisions.py save --directory /workspace/results',text)
        self.assertTrue(text.endswith(stages.matched_material_prompt('B')))
        self.assertIn('a missing annotation alone',text)
        self.assertNotIn('FIRST_PASS',text)

    def test_native_parallel_networks_are_unique_and_route_to_their_own_proxy(self):
        import copy
        config={'networks':{'private':{'internal':True,'ipam':{'config':[{'subnet':'172.29.11.0/24'}]}},'uplink':{'driver':'bridge'}}}
        agent={'networks':{'private':{'ipv4_address':'172.29.11.3'}},'extra_hosts':['api.deepseek.com=172.29.11.2']}
        proxy={'networks':{'private':{'ipv4_address':'172.29.11.2'},'uplink':{}}}
        pools=[]
        for i in (1,2,3):
            a,b=copy.deepcopy(agent),copy.deepcopy(proxy)
            result=run.native_networks(config,a,b,i)
            pools.append(result['private']['ipam']['config'][0]['subnet'])
            self.assertEqual(a['extra_hosts'],['api.deepseek.com='+b['networks']['private']['ipv4_address']])
        self.assertEqual(len(set(pools)),3)
        self.assertEqual(config['networks']['private']['ipam']['config'][0]['subnet'],'172.29.11.0/24')

    def test_no_existing_output_can_be_overwritten(self):
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaisesRegex(ValueError,'fresh native baseline'):
                run.prepare(Path(t))

if __name__=='__main__':unittest.main()
