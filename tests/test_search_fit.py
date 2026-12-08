import math
import unittest
try:
    import numpy as np
    from experiment.test_intention import search_fit as s
except ModuleNotFoundError as error:
    if error.name!='numpy':raise
    np=s=None


@unittest.skipIf(np is None,'Optional offline fitting dependency numpy is unavailable')
class SearchFitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from experiment.test_intention import search_view
        cls.engine=search_view

    def test_score_decomposition_and_eligibility(self):
        docs=[]
        for identity,text in [('a','TimeoutError'),('b','TimeoutError send'),('c','unrelated')]:
            fields=[{'field':'facts.calls','text':text,'ref':'/facts/calls/0'}]
            docs.append({'id':identity,'path':'test.py','fields':fields,'vectors':self.engine.vectorize(fields)})
        stats=self.engine.statistics(docs)
        for query in [[],['TimeoutError'],['TimeoutError','send']]:
            for mode in ['and','or']:
                x,eligible=s.features(self.engine,docs,stats,query,mode=mode)
                for i,doc in enumerate(docs):
                    expected,hits=self.engine.matches(doc,query,mode,s.FIELDS)
                    self.assertEqual(bool(eligible[i]),expected)
                    reference=self.engine.score(doc,query,hits,stats,'field-bm25-v1',s.FIELDS)
                    self.assertAlmostEqual(float(x[i]@s.B0),reference)
        _,eligible=s.features(self.engine,docs,stats,['TimeoutError'],file='other.py')
        self.assertFalse(eligible.any())

    def test_topk_ties_and_denominator(self):
        np.testing.assert_array_equal(s.order(np.array([3.,2.,2.,2.,1.]),np.ones(5,dtype=bool),3),[0,1,2])
        metrics=s.metric([0,2],np.array([True,True,False]),4)
        self.assertEqual(metrics['recall8'],.25)
        self.assertAlmostEqual(metrics['ndcg8'],1/sum(1/math.log2(i+2) for i in range(4)))

    def test_no_synthetic_path_between_instances(self):
        doc={'source_test_id':'test','instances':[{'execution_id':i,'evidence_status':'valid'} for i in ['a','b']],
             'production_covered_functions':['f','g','h'],'edges':[
                 {'caller':'test','callee':'f','supporting_instances':['a']},
                 {'caller':'f','callee':'g','supporting_instances':['b']},
                 {'caller':'f','callee':'h','supporting_instances':['a']}]}
        self.assertEqual(s.shallow_production(doc),['f','h'])
        doc['edges'][0]['supporting_instances']=['invalid']
        with self.assertRaises(ValueError):s.shallow_production(doc)

    def test_rare_function_and_single_pass(self):
        graph=s.graph_posts({'complete':{'a':['common','rare'],'b':['common'],'c':['common'],
                                        'd':['rare','bridge'],'e':['bridge']}},list('abcde'))
        scores,_=s.related(graph,0,5)
        self.assertGreater(scores[3],scores[1])
        data={'x':np.array([[3.],[0.],[0.],[0.],[0.]]),'eligible':np.array([True,False,False,False,False])}
        rank,mask=s.graph_predict(data,np.ones(1),graph,[.2,1,10])
        self.assertTrue(mask[3]);self.assertFalse(mask[4])
        rank,mask=s.graph_predict(data,np.ones(1),graph,[0.,1,10])
        np.testing.assert_array_equal(rank,[0]);self.assertEqual(mask.sum(),1)
        data['scope']=np.array([True,True,True,False,False])
        _,mask=s.graph_predict(data,np.ones(1),graph,[.2,1,1])
        self.assertTrue(mask[1]);self.assertFalse(mask[3])

    def test_base_split_preserves_groups(self):
        tasks=[{'task_id':str(i),'repo':'r','base_sha':str(i//2)} for i in range(20)]
        split=s.grouped_split(tasks,5,123)
        for i in range(0,20,2):self.assertEqual(split[str(i)],split[str(i+1)])
        self.assertEqual(split,s.grouped_split(tasks,5,123))

    def test_fit_checkpoint_uses_validation(self):
        x=np.zeros((9,10));x[:8,0]=2;x[8,1]=1
        train={'x':x,'eligible':np.ones(9,dtype=bool),'gold':np.arange(9)==8,'gold_count':1}
        validation={**train,'gold':np.arange(9)==0}
        model=s.fit([train],[validation],123,restarts=2,sweeps=2)
        np.testing.assert_allclose(model['weights'],np.ones(10))
        self.assertTrue(all(w>=0 for w in model['weights']))
        self.assertEqual(model['validation_objective'],[1.,1.,1.])


if __name__=='__main__':unittest.main()
