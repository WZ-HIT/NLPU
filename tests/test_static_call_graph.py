import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import textwrap
import unittest

from experiment.test_intention.static_call_graph import Repository, build, load_tree, sha
from experiment.test_intention.static_call_graph_verify import verify
from experiment.test_intention.static_call_graph_publish import publish


class StaticCallGraphTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()

    def write(self, path, source):
        destination = self.source / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(textwrap.dedent(source), encoding='utf-8')

    def calls(self, repo, name='tests/test_example.py::test_case'):
        return {call['callee_expression']: call for call in repo.calls[name]}

    def test_depth_counts_helper_and_preserves_frontier(self):
        self.write('pkg/core.py', '''
            def last(): pass
            def operation(): last()
            def helper(): operation()
        ''')
        self.write('tests/test_example.py', '''
            from pkg.core import helper
            def test_case(): helper()
        ''')
        repo = Repository(self.source)
        tree = repo.tree(repo.tests()[0])
        first = tree['calls'][0]['branches'][0]
        second = first['calls'][0]['branches'][0]
        self.assertEqual((first['function'], first['depth']), ('pkg/core.py::helper', 1))
        self.assertEqual((second['function'], second['depth'], second['expansion']),
                         ('pkg/core.py::operation', 2, 'depth_limit'))
        self.assertNotIn('pkg/core.py::last', tree['reachable_function_candidates'])

    def test_import_alias_reexport_relative_and_src(self):
        self.write('src/pkg/__init__.py', 'from .core import work as public\n')
        self.write('src/pkg/core.py', 'def work(): pass\n')
        self.write('tests/test_example.py', '''
            import pkg as alias
            from pkg import public as renamed
            def test_case():
                alias.public()
                renamed()
        ''')
        repo = Repository(self.source)
        for call in self.calls(repo).values():
            self.assertEqual(call['status'], 'resolved')
            self.assertEqual(call['targets'], ['src/pkg/core.py::work'])

    def test_no_same_name_fallback_or_parameter_guess(self):
        self.write('one.py', 'def work(): pass\n')
        self.write('two.py', 'def work(): pass\n')
        self.write('tests/test_example.py', '''
            from one import work
            def test_case(work): work()
            def test_other(): missing()
            def test_later():
                work()
                work = 1
        ''')
        repo = Repository(self.source)
        for identity in repo.tests():
            self.assertEqual(repo.calls[identity][0]['status'], 'unresolved')
            self.assertEqual(repo.calls[identity][0]['targets'], [])

    def test_branches_keep_candidates_and_do_not_expand(self):
        self.write('tests/test_example.py', '''
            def a(): print('a')
            def b(): print('b')
            def test_case(flag):
                if flag: chosen = a
                else: chosen = b
                chosen()
        ''')
        repo = Repository(self.source)
        call = self.calls(repo)['chosen']
        self.assertEqual(call['status'], 'ambiguous')
        self.assertEqual(len(call['targets']), 2)
        self.assertTrue(all(b['expansion'] == 'uncertain_target'
                            for b in repo.tree(repo.tests()[0])['calls'][0]['branches']))

    def test_nested_bodies_callbacks_and_lambdas_have_own_scope(self):
        self.write('tests/test_example.py', '''
            def work(): pass
            def receiver(callback): pass
            def test_case():
                def inner(): work()
                callback = lambda: work()
                receiver(inner)
                inner()
                callback()
        ''')
        repo = Repository(self.source)
        calls = self.calls(repo)
        self.assertEqual(set(calls), {'receiver', 'inner', 'callback'})
        self.assertEqual(calls['receiver']['targets'], ['tests/test_example.py::receiver'])
        self.assertEqual(calls['inner']['targets'], ['tests/test_example.py::test_case.inner'])
        self.assertEqual(len(repo.calls['tests/test_example.py::test_case.inner']), 1)
        self.assertIn('tests/test_example.py::work', repo.tree(repo.tests()[0])['reachable_function_candidates'])

    def test_methods_inheritance_super_and_constructors(self):
        self.write('tests/test_example.py', '''
            class Base:
                def work(self): pass
            class Child(Base):
                def __init__(self): pass
                def go(self): super().work()
                @staticmethod
                def static(): pass
                @classmethod
                def classmethod(cls): cls.static()
            def test_case():
                obj = Child()
                obj.work()
                obj.go()
                Child.classmethod()
        ''')
        repo = Repository(self.source)
        calls = self.calls(repo)
        self.assertEqual(calls['Child']['kind'], 'constructor')
        self.assertEqual(calls['Child']['targets'], ['tests/test_example.py::Child.__init__'])
        self.assertEqual(calls['obj.work']['targets'], ['tests/test_example.py::Base.work'])
        self.assertEqual(self.calls(repo, 'tests/test_example.py::Child.go')['super().work']['targets'],
                         ['tests/test_example.py::Base.work'])
        self.assertEqual(self.calls(repo, 'tests/test_example.py::Child.classmethod')['cls.static']['status'], 'resolved')

    def test_lifecycle_fixture_and_decorated_dispatch(self):
        self.write('tests/test_example.py', '''
            import pytest
            def work(): pass
            @pytest.fixture
            def fixture(): work()
            class TestClass:
                def setup_method(self): work()
                def test_case(self, fixture): pass
            @pytest.mark.parametrize('x', [1, 2])
            def test_decorated(x): work()
            def test_caller(): test_decorated(1)
        ''')
        repo = Repository(self.source)
        self.assertNotIn('tests/test_example.py::fixture', repo.tests())
        self.assertEqual(repo.tree('tests/test_example.py::TestClass.test_case')['calls'], [])
        self.assertEqual(self.calls(repo, 'tests/test_example.py::test_caller')['test_decorated']['status'], 'ambiguous')

    def test_generator_is_deferred_but_list_comprehension_is_direct(self):
        self.write('tests/test_example.py', '''
            def work(): pass
            def test_case(items):
                lazy = (work() for item in items)
                eager = [work() for item in items]
        ''')
        repo = Repository(self.source)
        calls = repo.calls[repo.tests()[0]]
        self.assertEqual([c['relation'] for c in calls], ['deferred_call_candidate', 'direct_call'])
        self.assertEqual([c['status'] for c in calls], ['unresolved', 'resolved'])

    def test_cycle_is_reference(self):
        self.write('tests/test_example.py', 'def test_case(): test_case()\n')
        tree = Repository(self.source).tree('tests/test_example.py::test_case')
        self.assertEqual(tree['calls'][0]['branches'][0]['expansion'], 'cycle_reference')

    def test_chained_call_site_spans_and_class_lambda(self):
        self.write('tests/test_example.py', '''
            class Client:
                operation = lambda self: print('x')
                def __init__(self): pass
            def test_case(): Client().operation()
        ''')
        repo = Repository(self.source)
        calls = repo.calls[repo.tests()[0]]
        self.assertEqual(len(calls), 2)
        self.assertEqual(len({c['id'] for c in calls}), 2)
        result = build(self.source, 'a'*40, self.root/'output')
        self.assertEqual(result['summary']['call_sites'], 3)

    def test_annotations_targets_and_conditional_assignment(self):
        self.write('tests/test_example.py', '''
            def a(): pass
            def b(): pass
            def receiver(): pass
            def key(): pass
            def test_case(flag):
                chosen = a
                chosen: object
                chosen()
                receiver()[key()] = 1
                value = (chosen := b) if flag else 0
                chosen()
        ''')
        repo = Repository(self.source)
        calls = repo.calls[repo.tests()[0]]
        selected = [c for c in calls if c['callee_expression'] == 'chosen']
        self.assertEqual(selected[0]['status'], 'resolved')
        self.assertEqual(selected[1]['status'], 'ambiguous')
        self.assertEqual({'receiver', 'key'}, {c['callee_expression'] for c in calls} - {'chosen'})

    def test_external_factory_unknown_and_star_import(self):
        self.write('tests/test_example.py', '''
            from external_package import *
            def factory(): return object()
            def test_case():
                print('x')
                result = factory()
                result.run()
        ''')
        repo = Repository(self.source)
        calls = self.calls(repo)
        self.assertEqual(calls['print']['status'], 'unresolved')
        self.assertEqual(calls['factory']['status'], 'resolved')
        self.assertEqual(calls['result.run']['status'], 'unresolved')

    def test_loop_exception_and_comprehension_bindings_are_uncertain(self):
        self.write('tests/test_example.py', '''
            def a(): pass
            def b(): pass
            def test_case(items):
                chosen = a
                for item in items:
                    chosen()
                    chosen = b
                chosen = a
                try:
                    chosen = b
                    print(1)
                    chosen = a
                except Exception:
                    chosen()
                chosen = a
                [(chosen := b) for item in items]
                chosen()
        ''')
        repo = Repository(self.source)
        calls = [c for c in repo.calls[repo.tests()[0]] if c['callee_expression'] == 'chosen']
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(c['status'] == 'ambiguous' for c in calls))

    def test_does_not_import_and_reports_parse_error(self):
        self.write('tests/test_example.py', "raise RuntimeError('must not run')\ndef test_case(): pass\n")
        self.write('broken.py', 'def broken(\n')
        repo = Repository(self.source)
        self.assertEqual(len(repo.tests()), 1)
        self.assertEqual(repo.errors, [{'path': 'broken.py', 'reason': 'SyntaxError'}])

    def test_duplicate_definitions_have_distinct_scope_ids(self):
        self.write('tests/test_example.py', '''
            if flag:
                def helper(): pass
            else:
                def helper(): pass
            def test_case(): helper()
        ''')
        repo = Repository(self.source)
        call = self.calls(repo)['helper']
        self.assertEqual(call['status'], 'ambiguous')
        self.assertEqual(len(set(call['targets'])), 2)

    def test_bundle_persistence_integrity_and_fresh_destination(self):
        self.write('tests/test_example.py', 'def helper(): pass\ndef test_case(): helper()\n')
        output = self.root / 'result'
        manifest = build(self.source, 'a'*40, output)
        self.assertEqual(manifest['models_called'], 0)
        for name, checksum in manifest['files'].items():
            self.assertEqual(sha(output/name), checksum)
        self.assertEqual(load_tree(output, 'tests/test_example.py::test_case')['calls'][0]['status'], 'resolved')
        checked = verify(output, self.source)
        self.assertEqual(checked['status'], 'VERIFIED')
        self.assertEqual(checked['syntax_call_sites_checked'], 1)
        with self.assertRaises(ValueError):
            build(self.source, 'a'*40, output)
        with self.assertRaises(ValueError):
            build(self.source, 'a'*40, self.source/'output')
        with (output/'test_trees.jsonl').open('r+b') as stream:
            stream.write(b'!')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            load_tree(output, 'tests/test_example.py::test_case')
        with self.assertRaisesRegex(ValueError, 'checksum'):
            verify(output,self.source)

    def test_material_and_lock_guards(self):
        self.write('tests/test_example.py', 'def test_case(): pass\n')
        material = self.root/'material'
        material.mkdir()
        with sqlite3.connect(material/'.ti.sqlite3') as db:
            db.execute('CREATE TABLE tests(id TEXT PRIMARY KEY, record TEXT)')
            db.execute('INSERT INTO tests VALUES(?,?)', ('tests/test_example.py::test_case', '{}'))
        sources = {'tests/test_example.py': sha(self.source/'tests/test_example.py')}
        manifest = {'base_sha': 'a'*40, 'source_files': sources, 'canonical_content_sha256': 'c'*64,
                    'files': {'.ti.sqlite3': sha(material/'.ti.sqlite3')}}
        (material/'manifest.json').write_text(json.dumps(manifest))
        lock = self.root/'baseline-lock.json'
        lock.write_text(json.dumps({'base_sha':'a'*40, 'checkout_files':
                                    [{'path':p,'sha256':s} for p,s in sources.items()]}))
        result = build(self.source, 'a'*40, self.root/'output', material/'manifest.json', lock)
        self.assertEqual(result['test_count'], 1)
        self.write('tests/test_example.py', 'def test_case(): print(1)\n')
        with self.assertRaisesRegex(ValueError, 'source differs'):
            build(self.source, 'a'*40, self.root/'invalid', material/'manifest.json')

    def test_verifier_finds_missing_syntax_even_with_consistent_checksums(self):
        self.write('tests/test_example.py', 'def test_case(): print(1)\n')
        output = self.root/'output'
        build(self.source,'a'*40,output)
        # Independently altered source and matching declared hash: call syntax must still disagree.
        self.write('tests/test_example.py', 'def test_case(): print(1); print(2)\n')
        manifest = json.loads((output/'manifest.json').read_text())
        manifest['source_files']['tests/test_example.py'] = sha(self.source/'tests/test_example.py')
        (output/'manifest.json').write_text(json.dumps(manifest))
        with self.assertRaisesRegex(ValueError,'Source call span mismatch'):
            verify(output,self.source)

    def test_publisher_reuses_base_for_repeated_targets_and_preserves_material(self):
        self.write('tests/test_example.py', 'def helper(): print(1)\ndef test_case(): helper()\n')
        base = 'a'*40
        baselines = self.root/'baselines'
        (baselines/base).mkdir(parents=True)
        (baselines/base/'repository').symlink_to(self.source,target_is_directory=True)
        sources = {'tests/test_example.py': sha(self.source/'tests/test_example.py')}
        lock = {'base_sha':base,'checkout_files':[{'path':p,'sha256':s} for p,s in sources.items()]}
        (baselines/base/'baseline-lock.json').write_text(json.dumps(lock))
        materials = self.root/'materials'
        material = materials/base/'paged'
        material.mkdir(parents=True)
        with sqlite3.connect(material/'.ti.sqlite3') as db:
            db.execute('CREATE TABLE tests(id TEXT PRIMARY KEY,record TEXT)')
            db.execute('INSERT INTO tests VALUES(?,?)',('tests/test_example.py::test_case','{}'))
        (material/'.dynamic.sqlite3').write_bytes(b'untouched shared material')
        manifest = {'base_sha':base,'test_count':1,'source_files':sources,
                    'canonical_content_sha256':'c'*64,'files':
                    {name:sha(material/name) for name in ['.ti.sqlite3','.dynamic.sqlite3']}}
        (material/'manifest.json').write_text(json.dumps(manifest))
        plan = self.root/'plan.json'
        plan.write_text(json.dumps({'prs':[1,2],'targets':[{'pr':pr,'base_sha':base}
                                                       for pr in [1,1,2,2]]}))
        result = publish(plan,baselines,materials,self.root/'published')
        self.assertEqual((result['base_count'],result['pr_count'],result['totals']['tests']),(1,2,1))
        self.assertEqual(sha(material/'.dynamic.sqlite3'),manifest['files']['.dynamic.sqlite3'])
        self.assertEqual(json.loads((self.root/'published/progress.json').read_text())['status'],'VERIFIED')


if __name__ == '__main__':
    unittest.main()
