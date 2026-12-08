import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from experiment.test_intention import baseline as run

class BaselineTests(unittest.TestCase):
    def test_prompt_is_minimal_and_substitution_does_not_rewrite_user_text(self):
        template=(run.PROJECT/'experiment/test_intention/BASELINE_PROMPT.txt').read_text()
        value=run.make_prompt(template,'Keep {{PR_BODY}} literal','Body {{PR_TITLE}} literal')
        self.assertIn('PR title:\nKeep {{PR_BODY}} literal',value)
        self.assertIn('PR body:\nBody {{PR_TITLE}} literal',value)
        for forbidden in ('test-intentions','BM25','decisions.py','save --directory','finalize','shared list'):
            self.assertNotIn(forbidden,template)
        self.assertIn('temporary\nstatic-analysis scripts under /scratch',template)

    def test_final_json_identity_errors_remain_predictions(self):
        self.assertEqual(run.parse_final('{"testcases":[]}'),[])
        self.assertEqual(run.parse_final('{"testcases":["ghost", "ghost", "tests/x.py::test_a"]}'),['ghost','tests/x.py::test_a'])
        for value in ('```json\n{"testcases":[]}\n```','{"testcases":[],"reasons":{}}','{"testcases":[1]}'):
            with self.assertRaises(ValueError):run.parse_final(value)
        self.assertEqual(run.score(['ghost'],['real'])['fp'],1)

    def test_snapshot_is_exact_git_tree_and_removes_metadata_and_untracked_inputs(self):
        with tempfile.TemporaryDirectory() as t:
            root=Path(t);source=root/'source';source.mkdir()
            def git(*args):return subprocess.check_output(['git','-C',str(source),*args],stderr=subprocess.DEVNULL,text=True).strip()
            git('init');git('config','user.email','unit@example.invalid');git('config','user.name','Unit')
            (source/'tests').mkdir();(source/'tests/test_a.py').write_text('def test_a():\n    assert True\n')
            git('add','.');git('commit','-m','COMMIT_METADATA_MUST_NOT_BE_EXPOSED');base=git('rev-parse','HEAD')
            (source/'test-intentions').mkdir();(source/'test-intentions/README.md').write_text('UNTRACKED_TI')
            (source/'AGENTS.md').write_text('UNTRACKED_RULES')
            dest=root/'snapshot';record=run.snapshot(source,dest,base);run.verify_snapshot(dest,record)
            self.assertEqual(set(record['files']),{'tests/test_a.py'})
            self.assertFalse((dest/'AGENTS.md').exists());self.assertFalse((dest/'test-intentions').exists())
            self.assertEqual(list((dest/'.git').iterdir()),[])
            (dest/'tests/test_a.py').chmod(0o644);(dest/'tests/test_a.py').write_text('modified')
            with self.assertRaises(AssertionError):run.verify_snapshot(dest,record)

    def test_one_native_session_per_pr_and_existing_root_is_rejected(self):
        rows=[dict(task_id=str(p),pr=p,base_sha='a'*40,group='B2',method=m) for p in range(30) for m in ['openspec','speckit','cc-sdd']]
        result=run.schedule({'prs':list(range(30)),'targets':rows})
        self.assertEqual(len(result),30);self.assertEqual({r['group'] for r in result},{'baseline'})
        with tempfile.TemporaryDirectory() as t:
            with self.assertRaises(ValueError):run.prepare(Path(t))

if __name__=='__main__':unittest.main()
