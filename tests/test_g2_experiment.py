"""The G2 manipulation changes page defaults, not ranking or navigation."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from tests import test_g_iteration as fixture
from experiment.test_intention import g2_reader, g_reader, g2_experiment
from batch import g_iteration,g2_iteration

class G2Search(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixture.GProtocol.setUpClass()
        cls.material=fixture.GProtocol.shared/'g'
    @classmethod
    def tearDownClass(cls):fixture.GProtocol.tearDownClass()
    def call(self,reader,*argv):
        out=io.StringIO()
        with redirect_stdout(out):code=reader.main(list(argv),root=self.material)
        self.assertEqual(code,0,out.getvalue())
        return json.loads(out.getvalue())
    def test_default_20_is_original_prefix_and_all_tests_remain_accessible(self):
        original=self.call(g_reader,'search','--query','broad')
        current=self.call(g2_reader,'search','--query','broad')
        self.assertEqual((len(current['items']),current['total'],current['next_offset']),(20,105,20))
        self.assertEqual(current['items'],original['items'][:20])
        explicit=self.call(g2_reader,'search','--query','broad','--limit','100')
        self.assertEqual(explicit,original)
        items=[];offset=0
        while True:
            page=self.call(g2_reader,'search','--query','broad','--offset',str(offset))
            items.extend(page['items'])
            if page['next_offset'] is None:break
            offset=page['next_offset']
        self.assertEqual(len({x['identity'] for x in items}),105)
        self.assertEqual(items[:100],original['items'])
    def test_prompt_and_reader_have_only_declared_changes(self):
        first=Path(g_reader.__file__).read_text().replace("(100 if args.command=='search' else 20)","(20 if args.command=='search' else 20)")
        self.assertEqual(Path(g2_reader.__file__).read_text(),first)
        old=g_iteration.prompt('openspec','PLAN','propose, detect')
        self.assertEqual(g2_iteration.prompt('openspec','PLAN','propose, detect'),old.replace('Search defaults to 100 compact results','Search defaults to 20 compact results'))
    def test_g_authorization_cannot_start_g2_and_changed_plan_is_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);g2_experiment.full.write(root/'plan.json',{'groups':['G2']})
            auth={'formal_execution_authorized':True,'status':'AUTHORIZED_BY_USER','groups':['G'],
                  'target_limit':90,'retries_allowed':False,'topup_allowed':False,
                  'plan_sha256':g2_experiment.sha(root/'plan.json')}
            g2_experiment.full.write(root/'authorization.json',auth)
            with self.assertRaises(ValueError):g2_experiment.require_dispatch_authorization(root)
            auth['groups']=['G2'];g2_experiment.full.write(root/'authorization.json',auth)
            g2_experiment.require_dispatch_authorization(root)
            g2_experiment.full.write(root/'plan.json',{'groups':['G2'],'changed':True})
            with self.assertRaises(ValueError):g2_experiment.require_dispatch_authorization(root)
