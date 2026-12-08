"""Numerical G calibration checks, including isolation from historical groups."""
from concurrent.futures import ThreadPoolExecutor
import math
import sqlite3
import unittest

from experiment.test_intention import g_search, search_view, static_ti_reader as reader


class GSearch(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE tests(id TEXT,path TEXT,record TEXT);
            CREATE TABLE search(test_id TEXT,field TEXT,ref TEXT,evidence TEXT,text TEXT);''')
        self.db.executemany('INSERT INTO tests VALUES(?,?,?)',
                            [('a','tests/a.py','{}'),('b','tests/b.py','{}')])
        self.db.executemany('INSERT INTO search VALUES(?,?,?,?,?)',[
            ('a','identity','/identity','i','timeout'),
            ('b','facts.calls','/facts/calls/0','c','timeout')])
        self.stats = reader.build_search_index(self.db)

    def test_calibrated_weights_change_ranking_without_changing_original_groups(self):
        old = reader.search(self.db,['timeout'])
        new = g_search.search(self.db,['timeout'])
        self.assertEqual([r['identity'] for r in old],['a','b'])
        self.assertEqual([r['identity'] for r in new],['b','a'])
        # DF is two out of two; length/average is two for either one-token field.
        idf = math.log(1+.5/2.5)
        expected_unit = idf*2.2/(1+1.2*(.25+.75*2)) + idf
        self.assertAlmostEqual(new[0]['score'],8*expected_unit,places=7)
        self.assertAlmostEqual(new[1]['score'],7*expected_unit,places=7)
        self.assertEqual(reader.search(self.db,['timeout']),old)
        self.assertIs(reader.WEIGHTS,search_view.WEIGHTS)
        self.assertEqual(search_view.WEIGHTS['identity'],8)
        self.assertEqual(search_view.WEIGHTS['facts.calls'],4)

    def test_private_function_globals_do_not_leak_across_concurrent_scores(self):
        doc = reader.search_documents(self.db)[0]
        _, hits = search_view.matches(doc,['timeout'])
        def calculate(index):
            score = g_search.score if index%2 else search_view.score
            return score(doc,['timeout'],hits,self.stats,'field-bm25-v1')
        with ThreadPoolExecutor(max_workers=4) as pool:
            values = list(pool.map(calculate,range(100)))
        self.assertTrue(all(abs(value-values[0]*(7/8 if i%2 else 1))<1e-12
                            for i,value in enumerate(values)))

    def test_unmeasured_fields_keep_default_one_and_query_semantics_stay_fixed(self):
        for field in reader.FIELDS[10:]:
            self.assertEqual(g_search.WEIGHTS.get(field,1),1)
        self.assertEqual(g_search.search(self.db,['TIMEOUT']),g_search.search(self.db,['timeout']))
        self.assertEqual(g_search.search(self.db,['timeout','missing'],mode='and'),[])
        self.assertEqual(g_search.search(self.db,['timeout'],file='tests/a.py')[0]['identity'],'a')
        self.assertEqual(g_search.search(self.db,['timeout'],sort='id'),reader.search(self.db,['timeout'],sort='id'))


if __name__=='__main__':
    unittest.main()
