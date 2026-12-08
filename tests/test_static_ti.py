"""Static semantics and paired delivery, without model calls or project execution."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from experiment.test_intention import static_ti as extract, static_ti_bundle as bundle
from experiment.test_intention import static_ti_reader as reader, dynamic_view, static_ti_usage as usage
from experiment.test_intention.static_ti_verify import verify

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT/'sdd-bench/scrapy-sdd'))
from batch.test_intention import verify_bundle, static_ti_material_prompt
from batch.stages import detect_prompt, _codex_catalog_override, _formal_launch
from batch.public_detect import contract


class Extraction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)/'repo'; self.root.mkdir()

    def put(self, name, text):
        path = self.root/name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text(text)

    def record(self, text, name='test_x'):
        self.put('tests/test_x.py', text)
        return extract.Extractor(self.root).describe('tests/test_x.py::'+name)

    def own(self, record, key):
        return [r for r in record[key] if r['origin_scope']=='test_body']

    def test_arguments_values_and_assertions_remain_distinct(self):
        r = self.record('''def test_x():
    url = '/items'
    client = Client(timeout=1)
    result = client.fetch(url)
    assert result == 200
    self.assertEqual(result, 200)
''')
        rows = self.own(r,'inputs')
        self.assertEqual(len(rows), 2)
        argument = next(x for x in rows if x['expression']=='url')
        self.assertEqual(argument['origin']['expression'], "'/items'")
        self.assertEqual(argument['origin']['status'], 'assignment_source')
        self.assertEqual(len(r['facts']['assertions']),2)
        self.assertFalse(any(x['call']=='self.assertEqual' for x in rows))

    def test_branch_assignment_does_not_become_unconditional_value(self):
        r = self.record('''def test_x(flag):
    value = 0
    if flag:
        value = 1
        consume(value)
    else:
        value = 2
    consume(value)
''')
        rows = self.own(r,'inputs')
        self.assertEqual(rows[0]['origin']['expression'], '1')
        self.assertEqual(rows[-1]['origin']['status'], 'expression_only')
        self.assertEqual(rows[0]['controls'][0]['branch'],'body')

    def test_control_context_await_and_nested_definitions(self):
        r = self.record('''async def test_x():
    def helper():
        hidden(42)
    with self.assertRaises(ValueError):
        for item in items:
            if enabled:
                await fetch(item)
''')
        rows = self.own(r,'operations')
        self.assertNotIn('hidden',[x['name'] for x in rows])
        fetch = next(x for x in rows if x['name']=='fetch')
        self.assertEqual([c['kind'] for c in fetch['controls']],['With','For','if','await'])
        self.assertEqual(fetch['order_basis'],'source position, not execution order')

    def test_import_alias_mock_binding_patch_and_false_positives(self):
        r = self.record('''from unittest.mock import MagicMock as MM, patch as p
import os as system
def test_x():
    ordinary = dict()
    another = object()
    m = MM()
    m.return_value = 3
    ordinary.return_value = 4
    with p('pkg.send') as sender:
        sender.side_effect = TimeoutError()
    system.environ['MODE'] = 'test'
    system.environ.update(EXTRA='x')
''')
        rows = self.own(r,'environment_mock')
        configs = {x['target']: x for x in rows if x['kind']=='mock_configuration'}
        self.assertEqual(configs['m.return_value']['status'],'source_supported')
        self.assertEqual(configs['ordinary.return_value']['status'],'candidate')
        self.assertEqual(configs['sender.side_effect']['status'],'source_supported')
        self.assertFalse(any(x['expression'] in ('dict()','object()') for x in rows))
        self.assertEqual(len([x for x in rows if x['kind'].startswith('environment_')]),2)

    def test_shadowed_import_and_unimported_mock_spelling_not_confirmed(self):
        r = self.record('''from unittest.mock import patch
def test_x(patch):
    patch('not_a_patch')
    mock.Mock()
    object()
''')
        self.assertFalse(self.own(r,'environment_mock'))

    def test_reassigned_mock_is_candidate_and_nested_shadow_is_not_patch(self):
        r = self.record('''from unittest.mock import Mock, patch
def test_x():
    m = Mock()
    m = ordinary()
    m.return_value = 1
    def patch(x): pass
    patch('ordinary')
''')
        rows = self.own(r,'environment_mock')
        self.assertEqual(next(x for x in rows if x['kind']=='mock_configuration')['status'],'candidate')
        self.assertFalse(any(x['kind']=='patch' for x in rows))

    def test_patch_decorator_parameterization_and_unpacking(self):
        r = self.record('''import pytest
from unittest.mock import patch
@pytest.mark.parametrize('value', [0, 1])
@patch('pkg.send')
def test_x(sender, value):
    sender.return_value = 4
    use(*args, **kwargs)
''')
        self.assertTrue(any(x['kind']=='parameterization' for x in self.own(r,'inputs')))
        config = next(x for x in self.own(r,'environment_mock') if x['kind']=='mock_configuration')
        self.assertEqual(config['status'],'source_supported')
        args = [x for x in self.own(r,'inputs') if x.get('call')=='use']
        self.assertEqual(len(args),2); self.assertTrue(all(x['unpack'] for x in args))

    def test_contexts_and_maintenance_have_evidence_and_limits(self):
        self.put('tests/conftest.py','import pytest\n@pytest.fixture\ndef value():\n    return prepare(3)\n')
        r = self.record('''import pytest
def test_x(value: int):
    consume(value)
''')
        self.assertTrue(any(x['origin_scope']=='associated_definition' and x['scope'].endswith('::value') for x in r['operations']))
        self.assertTrue(r['maintenance']['annotations'])
        for operation in r['operations']:
            location = operation['source']
            original = (self.root/location['path']).read_bytes()
            self.assertEqual(location['file_sha256'],hashlib.sha256(original).hexdigest())
        self.assertEqual(r['extraction']['max_depth'],2)

    def test_analyzed_code_is_not_imported(self):
        self.put('app.py',"raise RuntimeError('do not import')\n")
        r = self.record('import app\ndef test_x():\n    app.consume(1)\n')
        self.assertTrue(self.own(r,'operations'))

    def test_assert_spelling_alone_does_not_remove_unknown_call_inputs(self):
        r = self.record('''def test_x():
    assert_valid(config)
    custom.raises(value)
    self.assert_custom(option)
''')
        self.assertEqual([x['expression'] for x in self.own(r,'inputs')],['config','value','option'])

    def test_relative_project_mock_module_is_not_external_mock_library(self):
        r = self.record('''def test_x():
    from . import mock
    value = mock.Mock()
    value.return_value = 1
''')
        rows = self.own(r,'environment_mock')
        self.assertFalse(any(x['kind']=='mock_creation' for x in rows))
        self.assertEqual(rows[0]['status'],'candidate')

    def test_explicit_patch_replacement_is_not_assumed_mock(self):
        r = self.record('''from unittest.mock import patch
def test_x():
    with patch('pkg.send', new=ordinary) as sender:
        sender.return_value = 1
    with patch('pkg.send', new_callable=list) as values:
        values.return_value = 2
''')
        configurations = [x for x in self.own(r,'environment_mock') if x['kind']=='mock_configuration']
        self.assertEqual(len(configurations),2)
        self.assertTrue(all(x['status']=='candidate' for x in configurations))

    def test_match_and_comprehension_values_are_not_unconditional(self):
        r = self.record('''def test_x(flag):
    value = 0
    match flag:
        case 1:
            value = 1
        case _:
            value = 2
    consume(value)
    item = 99
    values = [consume(item) for item in items if valid(item)]
    consume(item)
''')
        rows = [x for x in self.own(r,'inputs') if x.get('call')=='consume']
        self.assertEqual(rows[0]['origin']['status'],'expression_only')
        self.assertEqual(rows[1]['origin']['status'],'expression_only')
        self.assertEqual(rows[-1]['origin']['expression'],'99')
        self.assertEqual(rows[1]['controls'][0]['kind'],'comprehension')


class Delivery(unittest.TestCase):
    put = Extraction.put

    def setUp(self):
        Extraction.setUp(self)
        self.put('tests/test_x.py', '''from unittest.mock import patch
def test_a():
    value = 'origin_only_token'
    with patch('pkg.send'):
        consume(value, timeout=1)
def test_b():
    consume('other', timeout=2)
def test_partial():
    consume('partial')
''')
        self.ids = list(extract.Extractor(self.root).index.tests())
        self.a,self.b,self.p = self.ids
        self.output = Path(self.tmp.name)/'pair'
        with redirect_stdout(io.StringIO()):
            self.result = bundle.build_pair(self.root,'a'*40,self.output)

    def invoke(self, mode, *args):
        command = [sys.executable,'-B',str(self.output/mode/'read.py'),*args]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode,0,result.stdout+result.stderr)
        return [json.loads(line) for line in result.stdout.splitlines()]

    def test_two_pages_reconstruct_direct_complete_records_for_all_tests(self):
        direct = self.invoke('full','show','--all')
        for record in direct:
            first, = self.invoke('paged','show',record['identity'])
            second, = self.invoke('paged','show',record['identity'],'--page','2')
            self.assertEqual(set(first),set(reader.FIRST))
            self.assertEqual(set(first['facts']),set(extract.FACTS))
            self.assertFalse(set(first)&set(second))
            self.assertEqual({**first,**second},record)
        self.assertEqual(direct,[json.loads(line) for line in (self.output/'full/all-ti.jsonl').read_text().splitlines()])
        self.assertEqual(self.invoke('full','show','--file','tests/test_x.py'),direct)

    def test_search_is_identical_and_covers_inputs_operations_environment(self):
        for field,term in [('inputs','origin_only_token'),('operations','consume'),('environment_mock','pkg.send')]:
            paged = self.invoke('paged','search','--query',term,'--search-field',field)
            full = self.invoke('full','search','--query',term,'--search-field',field)
            self.assertEqual(paged,full)
            self.assertTrue(paged[0]['items'])
            self.assertTrue(all(hit['field']==field for row in paged[0]['items'] for hit in row['matches']))

    def test_bc_bm25_adds_independent_fields_instead_of_merging_source_keys(self):
        with reader.connect(self.output/'paged') as db:
            just = reader.search(db,['consume'],selected=['facts.calls'])
            operations = reader.search(db,['consume'],selected=['operations'])
            both = reader.search(db,['consume'],selected=['facts.calls','operations'])
            expected = {x['identity']:x['score'] for x in operations}
            for row in both:
                first = next(x['score'] for x in just if x['identity']==row['identity'])
                self.assertAlmostEqual(row['score'],first+expected[row['identity']],places=7)
            self.assertEqual(reader.WEIGHTS.get('inputs',1),1)

    def test_dependency_source_identity_is_not_treated_as_a_source_span(self):
        record = {'identity': 'tests/t.py::test_a', 'path': 'tests/t.py', 'owner': '',
                  'dependencies': [{'source': 'tests/t.py::test_a', 'target': 'app.py::helper', 'relation': 'calls', 'depth': 1}],
                  'facts': {key: [] for key in extract.FACTS}, 'maintenance': {key: [] for key in extract.MAINTENANCE},
                  'inputs': [], 'operations': [], 'environment_mock': []}
        unit = next(unit for unit in reader.units(record) if unit[0]=='dependencies')
        self.assertIn('app.py::helper',unit[-1])

    def test_bundle_integrity_and_sdd_compatibility(self):
        for mode in ('paged','full'):
            root = self.output/mode
            manifest = bundle.validate(root)
            self.assertEqual(manifest['reading_mode'],mode)
            self.assertEqual(verify_bundle(root/'manifest.json','a'*40),root)
            self.assertFalse(any('intention' == col[1] for col in sqlite3.connect(root/'.ti.sqlite3').execute('PRAGMA table_info(tests)')))
        with (self.output/'paged/read.py').open('a') as stream:
            stream.write('\n# tampered\n')
        with self.assertRaisesRegex(ValueError,'changed'):
            bundle.validate(self.output/'paged')

    def test_offline_acceptance_reconstructs_inventory_and_emits_examples(self):
        output = Path(self.tmp.name)/'accepted'
        report = verify(self.output,output)
        self.assertEqual(report['status'],'PASS')
        self.assertEqual(report['test_count'],3)
        self.assertTrue((output/'sample.page1.json').is_file())
        self.assertEqual(report['models_called'],0)

    def test_reindex_preserves_frozen_source_records_pages_and_counter(self):
        from experiment.test_intention.static_ti_reindex import reindex_pair
        target = Path(self.tmp.name)/'reindexed'
        before = {mode:bundle.sha(self.output/mode/'manifest.json') for mode in ('paged','full')}
        report = reindex_pair(self.output,target)
        self.assertEqual(report['models_called'],0)
        self.assertTrue(report['canonical_content_unchanged'])
        for mode in ('paged','full'):
            self.assertEqual(before[mode],bundle.sha(self.output/mode/'manifest.json'))
            manifest = bundle.validate(target/mode)
            self.assertEqual(manifest['search_version'],reader.SEARCH_VERSION)
            self.assertEqual(manifest['page2_usage']['enabled'],mode=='paged')
            with reader.connect(self.output/mode) as old,reader.connect(target/mode) as new:
                self.assertEqual(old.execute('SELECT * FROM tests ORDER BY id').fetchall(),
                                 new.execute('SELECT * FROM tests ORDER BY id').fetchall())
                self.assertEqual(old.execute('SELECT * FROM search ORDER BY test_id,field,ref').fetchall(),
                                 new.execute('SELECT * FROM search ORDER BY test_id,field,ref').fetchall())
        self.assertEqual(bundle.sha(self.output/'full/all-ti.jsonl'),bundle.sha(target/'full/all-ti.jsonl'))
        with self.assertRaises(ValueError):reindex_pair(self.output,target)

    def test_new_format_finalizes_without_d2_audit(self):
        target = self.root/'test-intentions'; target.mkdir()
        (target/'manifest.json').write_text((self.output/'paged/manifest.json').read_text())
        plan = Path(self.tmp.name)/'plan'
        draft = {'candidates':[{'path':'tests/test_x.py','symbols':['test_a'],'reason':'source-backed example'}]}
        contract.save_draft(plan,draft,[])
        result = contract.finalize(plan,self.root)
        self.assertEqual(result['status'],'PUBLISHED')
        self.assertFalse((plan/'investigation.json').exists())

    def test_page2_counter_records_repeats_and_unique_tests_only_for_E(self):
        import os
        directory = Path(self.tmp.name)/'usage'
        usage.initialize(directory)
        def call(mode, *args):
            result = subprocess.run([sys.executable,'-B',str(self.output/mode/'read.py'),*args],
                text=True,capture_output=True,env={**os.environ,'SDD_TI_USAGE_DIRECTORY':str(directory)})
            return result
        self.assertEqual(call('paged','show',self.a).returncode,0)
        self.assertEqual(call('paged','show',self.a,'--page','2').returncode,0)
        self.assertEqual(call('paged','show',self.a,'--page','2').returncode,0)
        self.assertEqual(call('paged','show',self.b,'--page','2').returncode,0)
        self.assertNotEqual(call('paged','show','unknown','--page','2').returncode,0)
        self.assertEqual(call('full','show',self.a).returncode,0)
        counted = usage.summary(directory)
        self.assertEqual(counted['page2_expansions'],3)
        self.assertEqual(counted['distinct_tests'],2)
        self.assertEqual(counted['repeat_expansions'],1)
        self.assertEqual(counted['per_test'],{self.a:2,self.b:1})

    def test_counter_failure_does_not_fail_reading_and_missing_is_not_zero(self):
        directory = Path(self.tmp.name)/'not-a-directory'; directory.write_text('x')
        result = subprocess.run([sys.executable,'-B',str(self.output/'paged/read.py'),'show',self.a,
            '--page','2','--usage-directory',str(directory)],text=True,capture_output=True)
        self.assertEqual(result.returncode,0)
        self.assertIn('inputs',json.loads(result.stdout))
        self.assertIn('UNRECORDED',result.stderr)
        self.assertIsNone(usage.summary(Path(self.tmp.name)/'missing')['page2_expansions'])
        usage.initialize(Path(self.tmp.name)/'zero')
        self.assertEqual(usage.summary(Path(self.tmp.name)/'zero')['page2_expansions'],0)

    def test_usage_environment_is_passed_through_actual_launcher(self):
        override = _codex_catalog_override('openspec','detect',Path('/runtime'),Path('/public'),'/workspace/openspec/changes/.ti-usage/run-1')
        self.assertIn('SDD_TI_USAGE_DIRECTORY:',override)
        self.assertIn('shell_environment_policy.set.SDD_TI_USAGE_DIRECTORY',_formal_launch(usage=True))
        self.assertNotIn('SDD_TI_USAGE_DIRECTORY',_formal_launch())

    def test_concurrent_counter_events_are_not_lost(self):
        from concurrent.futures import ThreadPoolExecutor
        directory = Path(self.tmp.name)/'concurrent'; usage.initialize(directory)
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda n:usage.observe(directory,self.a,'a'*40,20),range(80)))
        self.assertEqual(usage.summary(directory)['page2_expansions'],80)

    def test_old_coverage_trace_and_audit_commands_are_not_exposed(self):
        for command in ('coverage','trace','scenarios','--audit-directory'):
            result = subprocess.run([sys.executable,'-B',str(self.output/'paged/read.py'),command,self.a],capture_output=True,text=True)
            self.assertNotEqual(result.returncode,0)
        self.assertFalse(self.invoke('paged','shared',self.a)[0]['items'])
        self.assertTrue(self.invoke('paged','shared',self.a)[0]['relation_unknown'])

    def test_reading_only_prompt_difference_for_all_sdds(self):
        for method in ('openspec','speckit','cc-sdd'):
            base = detect_prompt(method,'testcase-v1')
            for mode in ('paged','full'):
                text = base+static_ti_material_prompt(mode)
                self.assertTrue(text.startswith(base))
                self.assertNotIn('investigation.py record',text)
                self.assertIn('without a model',text)
            self.assertIn('show --all',static_ti_material_prompt('full'))
        with self.assertRaises(ValueError): static_ti_material_prompt('unknown')

    def test_projection_preserves_existing_witnesses_and_full_scope_frequency(self):
        old = Path(self.tmp.name)/'old'; old.mkdir()
        functions = ('prod.py::f','prod.py::deep','prod.py::unreachable')
        with sqlite3.connect(old/'.dynamic.sqlite3') as db:
            db.executescript('''CREATE TABLE methods(id TEXT,status TEXT,expected INT,valid INT,production_count INT,shallow_count INT,graph TEXT);
                CREATE TABLE coverage(test_id TEXT,function TEXT,depth INT,path TEXT);
                CREATE TABLE frequencies(function TEXT,tests INT);''')
            for identity in self.ids:
                status = 'partial' if identity==self.p else 'complete'
                db.execute('INSERT INTO methods VALUES(?,?,?,?,?,?,?)',(identity,status,1,1,3,1,'old-graph.json'))
                for function,depth in zip(functions,[2,3,None]):
                    path = json.dumps({'execution_id': identity+'-instance', 'nodes':[identity,'prod.py::helper',function]}) if depth else None
                    db.execute('INSERT INTO coverage VALUES(?,?,?,?)',(identity,function,depth,path))
            db.executemany('INSERT INTO frequencies VALUES(?,?)',[(f,3) for f in functions])
        source_files = {p:f['sha256'] for p,f in extract.Extractor(self.root).index.files.items()}
        manifest = {'base_sha':'a'*40,'source_files':source_files,'files':{'.dynamic.sqlite3':bundle.sha(old/'.dynamic.sqlite3')}}
        (old/'manifest.json').write_text(json.dumps(manifest))
        output = Path(self.tmp.name)/'with-shared'
        with redirect_stdout(io.StringIO()): result = bundle.build_pair(self.root,'a'*40,output,old)
        self.assertEqual(result['dynamic_reuse']['rows'],2)
        with dynamic_view.connect(old) as before, dynamic_view.connect(output/'paged') as after:
            self.assertEqual(dynamic_view.witness_rows(before,self.a,self.b), dynamic_view.witness_rows(after,self.a,self.b))
            self.assertEqual(after.execute('SELECT COUNT(*) FROM coverage WHERE test_id=?',(self.p,)).fetchone()[0],0)
            self.assertEqual(after.execute('SELECT tests FROM frequencies').fetchone()[0],3)
            self.assertTrue(all(row[0] is None for row in after.execute('SELECT graph FROM methods')))
        first = reader.shared(output/'paged',self.a)
        second = reader.shared(output/'full',self.a)
        self.assertEqual(first,second)
        self.assertEqual([r['identity'] for r in first['items']],[self.b])
        self.assertTrue(reader.shared(output/'paged',self.p)['relation_unknown'])
        self.assertFalse((output/'paged/dynamic').exists())
        manifest['base_sha']='b'*40; (old/'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,'base sources'):
            bundle.shared_projection(old,old/'bad.sqlite3','a'*40,source_files,self.ids)


if __name__ == '__main__':
    unittest.main()
