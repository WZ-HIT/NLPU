import contextlib
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from experiment.test_intention import b21_refine as run, b21_reader as tool
from experiment.test_intention import search_view as search


class B21Tests(unittest.TestCase):
    def test_shared_requires_both_complete_and_both_depth_two(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)/'dynamic.db'
            with sqlite3.connect(path) as db:
                db.execute('CREATE TABLE methods(id,status)')
                db.executemany('INSERT INTO methods VALUES(?,?)', [('a','complete'),('e','complete'),('b','complete'),('c','partial'),('d','complete')])
                db.execute('CREATE TABLE coverage(test_id,function,depth)')
                db.executemany('INSERT INTO coverage VALUES(?,?,?)', [('a','x',2),('e','x',1),('b','x',2),('c','x',1),('d','x',3),('a','z',3),('d','z',1)])
            docs = {k:{'id':k,'path':'tests/t.py','fields':[],'vectors':{}} for k in 'abcde'}
            value=run.shared_list(path,{'a','e'},search,docs,{'n':5,'df':{},'avg':{}},'unmatched')
            self.assertEqual([r['id'] for r in value['items']],['b'])
            self.assertEqual(value['items'][0]['shared_with'],['a','e'])
            self.assertEqual(value['items'][0]['score'],0)
            unknown=run.shared_list(path,{'missing'},search,docs,{'n':5,'df':{},'avg':{}},'unmatched')
            self.assertEqual(unknown['seed_statuses'],{'missing':'not_discovered'})

    def test_frozen_parent_and_search_are_B2(self):
        self.assertEqual(run.PARENT.name, 'b2-experiment-20261120-v1')
        self.assertEqual(run.VERSION, 'b21-refine-run-v1')
        self.assertTrue(run.key({'task_id':'t','method':'openspec'}).startswith('B21:'))
        self.assertIn('B2 text relevance score', run.prompt({}, 0))

    def test_submit_validates_exact_identity_and_accepts_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            material=Path(temp)
            with sqlite3.connect(material/'.evidence.sqlite3') as db:
                db.execute('CREATE TABLE tests(id)');db.execute('INSERT INTO tests VALUES(?)',('tests/t.py::test_a',))
            self.assertEqual(tool.validate({'testcases':[]},material)['testcases'],[])
            self.assertEqual(tool.validate({'testcases':['tests/t.py::test_a']*2},material)['testcases'],['tests/t.py::test_a'])
            with self.assertRaises(ValueError):tool.validate({'testcases':['unknown']},material)

    def test_raw_source_command_is_blocked(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code=tool.main(['source','tests/t.py::test_a'])
        self.assertEqual(code,1);self.assertIn('Raw source is unavailable',out.getvalue())

    def test_prompt_has_no_second_sdd_or_outside_expansion_instruction(self):
        text=run.prompt({'status':'SEALED_EMPTY','testcases':[]},0)
        self.assertIn('not another SDD specification-generation workflow',text)
        self.assertNotIn('outside the',text)
        self.assertIn('50000',text);self.assertIn('10000',text)


if __name__=='__main__':unittest.main()
