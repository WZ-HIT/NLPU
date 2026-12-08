import contextlib
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from collector.closed_sample import (CollectionClient, choose, census, sample_size,
                                     snapshot_base, validate_record, verify_tree)
from collector.github_client import GitHubClient
from collector.verify_closed_sample import check_hashes, verify_tree_native
from collector.models import PullRequestRecord
from collector import configure_github_token
from experiment.mine_samples import RepositoryCache


class SamplingTests(unittest.TestCase):
    def test_reference_calculator_results(self):
        for population, expected in [(21639,378),(2955,341),(21184,378),
                                     (36668,381),(19843,377),(52767,382),(1,1)]:
            self.assertEqual(sample_size(population), expected)

    def test_closed_unmerged_remains_eligible_and_order_does_not_change_sample(self):
        population = [dict(number=n, state='closed', merged_at=None) for n in range(1, 31)]
        result = choose(population, 10, 20261127, 'a/b')
        self.assertEqual(result, choose(list(reversed(population)), 10, 20261127, 'a/b'))
        self.assertTrue(all(r['merged_at'] is None for r in result))
        with self.assertRaises(ValueError):
            choose(population + [population[0]], 10, 0, 'a/b')
        with self.assertRaises(ValueError):
            choose([dict(number=1, state='open')], 1, 0, 'a/b')

    def test_unmerged_record_can_resume_and_revision_drift_is_rejected(self):
        item = dict(number=7, base_sha='a'*40, head_sha='b'*40, merged_at=None)
        record = PullRequestRecord(repo='a/b', pr_id=7, title='x', body='', merged=False,
            ci_status='unknown', language='Python', changed_files=[],
            base_sha='a'*40, head_sha='b'*40)
        validate_record(record, 'a/b', item)
        with self.assertRaises(ValueError):
            validate_record(record, 'a/b', {**item, 'base_sha':'c'*40})

    def test_census_detects_count_drift_and_sealed_population_tampering(self):
        entry = dict(number=1, state='closed', base={'sha':'a'*40}, head={'sha':'b'*40},
            merged_at=None, closed_at='2026-01-01T00:00:00Z',
            created_at='2025-01-01T00:00:00Z', updated_at='2026-01-01T00:00:00Z')
        class Client:
            def __init__(self, counts):
                self.counts=iter(counts)
            def post_graphql(self, query, variables):
                return {'data':{'repository':{'pullRequests':{'totalCount':next(self.counts)}}}}
            def get_json(self, url, params=None):
                return [entry], {}
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            with self.assertRaises(RuntimeError):
                census(Client([1,2]), 'a/b', root)
            self.assertFalse((root/'population-seal.json').exists())
            self.assertEqual(census(Client([1,1]), 'a/b', root)[0]['merged_at'], None)
            (root/'population.json').write_text('[]')
            with self.assertRaises(RuntimeError):
                census(Client([]), 'a/b', root)

    def test_last_successful_quota_response_is_retained(self):
        client=CollectionClient('fixture')
        headers={'X-RateLimit-Remaining':'0','X-RateLimit-Reset':'0','X-RateLimit-Resource':'core'}
        with patch.object(GitHubClient,'get_json',return_value=({'number':7},headers)):
            self.assertEqual(client.get_json('https://api.github.com/repos/a/b/pulls/7'),
                             ({'number':7},headers))
        CollectionClient.rates.clear()

    def test_independent_seal_check_rejects_escape_and_modified_content(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            path=root/'record.json'
            path.write_text('{}')
            with self.assertRaises(ValueError):
                check_hashes(root,{'record.json':'wrong digest'})
            with self.assertRaises(ValueError):
                check_hashes(root,{'../outside.json':'anything'})


class SnapshotTests(unittest.TestCase):
    def test_full_base_includes_export_ignored_files_and_preserves_symlink_and_mode(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            repository=root/'cache'/'a__b'
            repository.mkdir(parents=True)
            def git(*args):
                return subprocess.check_output(['git','-C',str(repository),*args],text=True,
                    stderr=subprocess.PIPE).strip()
            git('init')
            git('config','user.name','test')
            git('config','user.email','test@example.invalid')
            (repository/'code.py').write_text('print(1)\n')
            (repository/'README.md').write_text('full source\n')
            (repository/'hidden.txt').write_text('tracked, export ignored\n')
            (repository/'.gitattributes').write_text('hidden.txt export-ignore\n')
            executable=repository/'run.sh'
            executable.write_text('#!/bin/sh\nexit 0\n')
            executable.chmod(0o755)
            (repository/'link').symlink_to('../outside-not-read')
            git('add','.')
            git('commit','-m','fixture')
            sha=git('rev-parse','HEAD')
            output=root/'snapshots'/sha
            evidence=snapshot_base(RepositoryCache(root/'cache',progress=None), 'a/b', sha, output)
            self.assertEqual(evidence['files'],6)
            self.assertEqual(evidence['python_files'],1)
            self.assertFalse((output/'.git').exists())
            self.assertEqual((output/'hidden.txt').read_text(),'tracked, export ignored\n')
            self.assertEqual(os.readlink(output/'link'),'../outside-not-read')
            self.assertTrue((output/'run.sh').stat().st_mode & stat.S_IXUSR)
            native=verify_tree_native(repository,sha,output)
            self.assertEqual(native['files'],evidence['files'])
            self.assertEqual(native['tree_sha'],evidence['tree_sha'])
            (output/'code.py').write_text('tampered\n')
            with self.assertRaises(ValueError):
                verify_tree(repository,sha,output)
            with self.assertRaises(ValueError):
                snapshot_base(RepositoryCache(root/'cache',progress=None),'a/b',sha,output)
            with self.assertRaises(ValueError):
                verify_tree_native(repository,sha,output)

    def test_native_hashing_preserves_unusual_paths_and_rejects_crlf_normalization(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            repository=root/'cache'/'a__b'
            repository.mkdir(parents=True)
            def git(*args):
                return subprocess.check_output(['git','-C',str(repository),*args],text=True,
                    stderr=subprocess.PIPE).strip()
            git('init');git('config','user.name','test');git('config','user.email','test@example.invalid')
            names=['space name.txt','中文.txt','line\nbreak.txt']
            for name in names:(repository/name).write_bytes(b'original\n')
            (repository/'.gitattributes').write_text('*.txt text eol=lf\n')
            git('add','.');git('commit','-m','fixture')
            sha=git('rev-parse','HEAD');output=root/'snapshot'
            snapshot_base(RepositoryCache(root/'cache',progress=None),'a/b',sha,output)
            self.assertEqual(verify_tree_native(repository,sha,output)['files'],4)
            (output/names[0]).write_bytes(b'original\r\n')
            with self.assertRaises(ValueError):verify_tree_native(repository,sha,output)


class TokenSetupTests(unittest.TestCase):
    def test_failed_authentication_keeps_existing_credential(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'token'
            path.write_text('old credential\n')
            output=io.StringIO()
            with patch('sys.argv',['configure','--path',str(path)]), \
                    patch.object(configure_github_token,'getpass',return_value='new credential'), \
                    patch.object(configure_github_token,'urlopen',side_effect=HTTPError('https://api.github.com/user',401,'Unauthorized',{},None)), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(configure_github_token.main(),2)
            self.assertEqual(path.read_text(),'old credential\n')
            self.assertNotIn('new credential',output.getvalue())

    def test_successful_setup_is_private_and_does_not_print_credential(self):
        with tempfile.TemporaryDirectory() as temporary:
            path=Path(temporary)/'token'
            path.write_text('old credential\n')
            path.chmod(0o644)
            output=io.StringIO()
            with patch('sys.argv',['configure','--path',str(path)]), \
                    patch.object(configure_github_token,'getpass',return_value='new credential'), \
                    patch.object(configure_github_token,'urlopen'), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(configure_github_token.main(),0)
            self.assertEqual(path.read_text(),'new credential\n')
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
            self.assertNotIn('new credential',output.getvalue())
            self.assertEqual(list(path.parent.iterdir()),[path])


if __name__=='__main__':
    unittest.main()
