"""Numerical and compatibility checks for E/F's B/C BM25 replacement."""
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import unittest

from experiment.test_intention import static_ti_reader as reader, search_view


class BM25(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:'); self.addCleanup(self.db.close)
        self.db.executescript('''CREATE TABLE tests(id TEXT,path TEXT,record TEXT);
            CREATE TABLE search(test_id TEXT,field TEXT,ref TEXT,evidence TEXT,text TEXT);''')
        self.db.executemany('INSERT INTO tests VALUES(?,?,?)',
                            [('a','tests/a.py','{}'),('b','tests/b.py','{}'),('empty','tests/e.py','{}')])
        self.db.executemany('INSERT INTO search VALUES(?,?,?,?,?)',[
            ('a','facts.calls','/facts/calls/0','same-source','timeout timeout'),
            ('a','facts.assignments','/facts/assignments/0','same-source','timeout'),
            ('a','operations','/operations/0','same-source','timeout'),
            ('b','identity','/identity','/identity','plain other')])
        self.stats = reader.build_search_index(self.db)

    def test_reuses_exact_frozen_bc_engine_bytes_and_weights(self):
        self.assertEqual(hashlib.sha256(Path(search_view.__file__).read_bytes()).hexdigest(),
                         '2f67c676c1f52904a4d8392e584c75686645c5d399c8e4c25af4d125e75d9872')
        self.assertIs(reader.WEIGHTS, search_view.WEIGHTS)
        for field in ('inputs','operations','environment_mock'):
            self.assertEqual(reader.WEIGHTS.get(field,1),1)

    def test_hand_calculation_includes_empty_documents_and_exact_value_bonus(self):
        self.assertEqual(self.stats['n'],3)
        self.assertEqual(self.stats['df']['timeout'],1)
        self.assertAlmostEqual(self.stats['avg']['facts.calls'],2/3)
        idf = math.log(1+(3-1+.5)/(1+.5))
        # calls: 3.52*IDF; assignment: 1.1*IDF; operation: .55*IDF;
        # exact-value bonus: assignment 2*IDF + operation 1*IDF.
        expected = (3.52+1.1+.55+2+1)*idf
        rows = reader.search(self.db,['timeout'])
        self.assertEqual([r['identity'] for r in rows],['a'])
        self.assertAlmostEqual(rows[0]['score'],expected,places=7)

    def test_shared_source_keys_do_not_merge_independent_field_contributions(self):
        total = reader.search(self.db,['timeout'])[0]['score']
        parts = [reader.search(self.db,['timeout'],selected=[f])[0]['score']
                 for f in ('facts.calls','facts.assignments','operations')]
        self.assertAlmostEqual(total,sum(parts),places=7)
        self.assertGreater(total,max(parts))

    def test_casefold_boolean_filtering_and_file_scope(self):
        self.assertEqual(reader.search(self.db,['timeout']),reader.search(self.db,['TIMEOUT']))
        self.assertEqual(reader.search(self.db,['timeout','plain'],mode='and'),[])
        self.assertEqual(len(reader.search(self.db,['timeout','plain'])),2)
        self.assertEqual(reader.search(self.db,['timeout'],file='tests/b.py'),[])
        with self.assertRaises(ValueError):reader.search(self.db,['timeout'],selected=['semantic.summary'])

    def test_all_sorts_agree_with_bc_scorer_on_identical_documents(self):
        for sort in search_view.SORTS:
            result = reader.search(self.db,['timeout','plain'],sort=sort)
            expected = []
            for doc in reader.search_documents(self.db):
                eligible,hits = search_view.matches(doc,['timeout','plain'])
                if eligible:
                    expected.append((doc['id'],search_view.score(doc,['timeout','plain'],hits,self.stats,sort)))
            expected.sort(key=lambda x:(-x[1],x[0]))
            self.assertEqual([(r['identity'],r['score']) for r in result],
                             [(identity,round(score,8)) for identity,score in expected])

    def test_search_contract_version_is_checked(self):
        self.db.execute('UPDATE search_metadata SET value=?',
                        (json.dumps({'search_version':'old-source-key-sum','statistics':self.stats}),))
        with self.assertRaisesRegex(ValueError,'version'):reader.search(self.db,['timeout'])


if __name__=='__main__':unittest.main()
