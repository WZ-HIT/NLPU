"""Live TI progress must be read-only and distinct from model completion."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from tests.test_sdd_results import sdd_results as viewer, write_json

ui = viewer._layout()
from batch import intention_results as provider


class IntentionResults(unittest.TestCase):
    def test_ds_base_is_single_api_call_without_rollout_or_container_dependency(self):
        plan = dict(self.plan, version='ds-base-api-run-v1', groups=['ds-base'], methods=['deepseek-api'],
                    rollout_per_target=None, max_output_tokens=16384,
                    targets=[dict(group='ds-base',task_id=f'repo__pr{pr}',pr=pr,method='deepseek-api',base_sha='a'*40)
                             for pr in [42,43]])
        write_json(self.run/'plan.json', plan)
        self.entry['plan_sha256'] = hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        for r in plan['targets']:
            write_json(self.run/'tasks'/r['task_id']/'deepseek-api/request.json', {'model':'fixture'})
            write_json(self.run/'tasks'/r['task_id']/'deepseek-api/preflight.json', {'status':'PASS'})
        write_json(self.run/'execution-status.json', {'stage':'DS_BASE_READY_FOR_AUTHORIZED_RUN'})
        before=self.files(); doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['group'],doc['expected'],doc['methods']), ('ds-base',2,['deepseek-api']))
        self.assertEqual((doc['prepared'],doc['workspaces_frozen'],doc['max_output_tokens']), (2,2,16384))
        self.assertIn('单次输出预算 16,384', provider.round_page(viewer,ui,self.bench,self.entry))
        self.assertEqual(before,self.files())

    def test_b01_refine_uses_own_inputs_and_shared_base_probes(self):
        plan = dict(self.plan, version='b01-refine-run-v1', groups=['B01'],
                    targets=[dict(r, group='B01', base_sha='a'*40) for r in self.plan['targets']])
        write_json(self.run/'plan.json', plan)
        self.entry['plan_sha256'] = hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        for r in plan['targets']:
            write_json(self.run/'tasks'/r['task_id']/r['method']/'inputs/first.json', {'status':'SEALED_EMPTY','testcases':[]})
        write_json(self.run/'container-probes'/('a'*40+'.json'), {'status':'PASS'})
        write_json(self.run/'execution-status.json', {'stage':'RUNNING_AUTHORIZED_B01_REFINE'})
        before = self.files()
        doc = provider.snapshot(self.bench, self.entry)
        self.assertEqual((doc['group'], doc['prepared'], doc['workspaces_frozen']), ('B01', 2, 2))
        self.assertEqual((doc['formal_starts'], doc['pending']), (0, 6))
        self.assertIn('二轮复核', doc['label'])
        self.assertEqual(before, self.files())

    def test_b21_refine_uses_own_inputs_and_shared_base_probes(self):
        plan = dict(self.plan, version='b21-refine-run-v1', groups=['B21'],
                    targets=[dict(r, group='B21', base_sha='a'*40) for r in self.plan['targets']])
        write_json(self.run/'plan.json', plan)
        self.entry['plan_sha256'] = hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        for r in plan['targets']:
            write_json(self.run/'tasks'/r['task_id']/r['method']/'inputs/first.json', {'status':'SEALED_EMPTY','testcases':[]})
        write_json(self.run/'container-probes'/('a'*40+'.json'), {'status':'PASS'})
        write_json(self.run/'execution-status.json', {'stage':'RUNNING_AUTHORIZED_B21_REFINE'})
        before = self.files()
        doc = provider.snapshot(self.bench, self.entry)
        self.assertEqual((doc['group'], doc['prepared'], doc['workspaces_frozen']), ('B21', 2, 2))
        self.assertEqual((doc['formal_starts'], doc['pending']), (0, 6))
        self.assertIn('二轮复核', doc['label'])
        self.assertEqual(before, self.files())

    def test_native_baseline_has_one_task_per_pr_and_one_display_column(self):
        plan = dict(self.plan, version='b2-native-baseline-run-v1', groups=['B2baseline'], methods=['native'],
                    targets=[dict(group='B2baseline', task_id=f'repo__pr{pr}', pr=pr, method='native', base_sha='a'*40) for pr in [42,43]])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        for r in plan['targets']:
            path=self.run/'tasks'/r['task_id']/'native/inputs/task.md';path.parent.mkdir(parents=True);path.write_text('Task')
        write_json(self.run/'container-probes'/('a'*40+'.json'),{'status':'PASS'})
        write_json(self.run/'execution-status.json',{'stage':'B2BASELINE_READY_FOR_AUTHORIZED_RUN'})
        doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['group'],doc['expected'],doc['methods']),('B2baseline',2,['native']))
        self.assertEqual((doc['prepared'],doc['workspaces_frozen']),(2,2))
        # Three duplicate method rows are not accepted as three native samples.
        plan['targets'] += [dict(r,method='openspec') for r in plan['targets']]
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        with self.assertRaises(ValueError):provider.snapshot(self.bench,self.entry)

    def test_raw_baseline_has_no_TI_preparation_dependency(self):
        plan=dict(self.plan,version='raw-native-baseline-run-v1',groups=['baseline'],methods=['native'],
                  targets=[dict(group='baseline',task_id=f'repo__pr{pr}',pr=pr,method='native',base_sha='a'*40) for pr in [42,43]])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        for r in plan['targets']:write_json(self.run/'tasks'/r['task_id']/'native/task-input.json',{'title':'Task','body':''})
        write_json(self.run/'container-probes'/('a'*40+'.json'),{'status':'PASS'})
        write_json(self.run/'execution-status.json',{'stage':'BASELINE_READY_FOR_AUTHORIZED_RUN'})
        before=self.files();doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['group'],doc['expected'],doc['methods']),('baseline',2,['native']))
        self.assertEqual((doc['prepared'],doc['workspaces_frozen']),(2,2))
        self.assertEqual(before,self.files())

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bench = self.root/'sdd-bench/scrapy-sdd'
        self.bench.mkdir(parents=True)
        self.run = self.root/'experiment'
        self.plan = {'version': 'dynamic-d-run-v1', 'groups': ['D'], 'prs': [42, 43],
                     'targets': [dict(group='D', task_id=f'repo__pr{pr}', pr=pr, method=m)
                                 for pr in [42, 43] for m in provider.METHODS],
                     'model': 'fixture', 'effort': 'high', 'rollout_per_target': 100000,
                     'timeout_seconds': 2700, 'max_parallel': 3}
        write_json(self.run/'plan.json', self.plan)
        self.entry = {'id': 'ti-d', 'name': '当前实验 · D组', 'provider': provider.PROVIDER,
                      'run_root': str(self.run),
                      'plan_sha256': hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest(),
                      'groups': [{'batch_id': 'ti-d', 'name': 'D组'}]}
        write_json(self.bench/'batch/viewer/rounds.json', {'version': 1, 'rounds': [self.entry]})
        write_json(self.run/'execution-status.json', {'stage': 'PREPARING_NO_MODELS'})
        stat = Path(f'/proc/{os.getpid()}/stat').read_text().split(') ', 1)[1].split()
        write_json(self.run/'workflow-process.json', {'pid': os.getpid(), 'start_ticks': stat[19]})

    def files(self):
        return {str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.rglob('*') if p.is_file()}

    def journal(self, entries):
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE IF NOT EXISTS targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
            db.executemany('INSERT INTO targets VALUES(?,?,?,?)',
                           [(f'D:repo__pr{pr}:{m}', s, n, '{"secret":"NEVER_EXPOSE"}')
                            for pr, m, s, n in entries])

    def test_preparation_is_not_formal_progress_and_reads_never_write(self):
        write_json(self.run/'execution-root/sdd-bench/scrapy-sdd/batch/runs/round-one/tasks/repo__pr42/preflight-summary.json',
                   {'status': 'BLOCKED', 'runtime_preflight_status': 'READY'})
        before = self.files()
        doc = provider.snapshot(self.bench, self.entry)
        self.assertEqual((doc['prepared'], doc['formal_starts'], doc['terminal'], doc['pending']), (1, 0, 0, 6))
        page = ui.round_page(viewer, self.bench, [], 'ti-d')
        self.assertIn('准备检查 1/2 PR', page)
        self.assertIn('正式终态 0/6', page)
        self.assertIn('15000', page)
        self.assertIn('data-ti-target="42:openspec"', page)
        home = viewer.dashboard_html([], self.bench)
        self.assertIn('查看实时进度', home)
        self.assertEqual(before, self.files())

    def test_states_denominators_and_no_raw_details(self):
        self.journal([(42, 'openspec', 'DETECT_SEALED', 1), (42, 'speckit', 'FAILED', 1),
                      (42, 'cc-sdd', 'BLOCKED', 0), (43, 'openspec', 'DETECT_RUNNING', 1)])
        doc = provider.snapshot(self.bench, self.entry)
        self.assertEqual((doc['formal_starts'], doc['terminal'], doc['running'], doc['pending']), (3, 3, 1, 2))
        self.assertEqual((doc['sealed'], doc['failed']), (1, 2))
        self.assertNotIn('NEVER_EXPOSE', json.dumps(doc))
        self.assertNotIn('run_root', doc)
        self.assertNotIn('workflow', doc)

    def test_g_ready_is_not_reported_as_failed_when_preparation_exits(self):
        plan=dict(self.plan,version='g-run-v1',groups=['G'],
                  targets=[dict(r,group='G',base_sha='a'*40) for r in self.plan['targets']])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        write_json(self.run/'execution-status.json',{'stage':'G_READY_AWAITING_MODEL_AUTHORIZATION'})
        write_json(self.run/'workflow-process.json',{})
        before=self.files()
        doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['formal_starts'],doc['pending'],doc['g_iteration']['snapshots']),(0,6,0))
        self.assertIn('等待正式模型执行授权',doc['label'])
        self.assertFalse(doc['workflow_alive'])
        self.assertEqual(before,self.files())

    def test_g_normal_recovered_and_failed_are_displayed_separately(self):
        plan=dict(self.plan,version='g-run-v1',groups=['G'],
                  targets=[dict(r,group='G',base_sha='a'*40) for r in self.plan['targets']])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
            for method in provider.METHODS:
                db.execute('INSERT INTO targets VALUES(?,?,?,?)',(f'G:repo__pr42:{method}',
                    'FAILED' if method=='cc-sdd' else 'DETECT_SEALED',1,'{}'))
        def snapshot(task,method):
            return {'round':2,'snapshots':2,'confirmed':1,'investigation_pending':0,
                    'snapshot_status':'VERIFIED','delivery':{'openspec':'NORMAL','speckit':'ROLLOUT_RECOVERED','cc-sdd':'FAILED'}[method]}
        with patch.object(provider,'g_progress',side_effect=snapshot):
            doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['g_iteration']['normal'],doc['g_iteration']['recovered'],doc['failed']),(1,1,1))
        self.assertIn('预算回收',provider.target_label(doc['targets'][1],doc))
        self.assertIn('正常交付 1',provider.summary_text(doc))
        self.assertIn('预算回收 1',provider.summary_text(doc))

    def test_g_unreadable_snapshot_is_unknown_and_does_not_expose_contents(self):
        task=self.run/'task'
        write_json(task/'runs/openspec/detect/planning-artifacts/.g-iteration/head.json',{'secret':'NEVER_EXPOSE'})
        value=provider.g_progress(task,'openspec')
        self.assertEqual(value['snapshot_status'],'UNAVAILABLE')
        self.assertIsNone(value['round'])
        self.assertNotIn('NEVER_EXPOSE',json.dumps(value))

    def test_d2_is_a_separate_group_with_its_own_version_and_historical_warning(self):
        plan = dict(self.plan, version='dynamic-d2-run-v1', groups=['D2'],
                    targets=[dict(r, group='D2') for r in self.plan['targets']])
        write_json(self.run/'plan.json', plan)
        self.entry['plan_sha256'] = hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        self.entry['name'] = '当前实验 · D2组'
        write_json(self.bench/'batch/viewer/rounds.json', {'version':1, 'rounds':[self.entry]})
        write_json(self.run/'execution-status.json', {'stage':'RUNNING_AUTHORIZED_D2_ONLY'})
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INTEGER,detail TEXT)')
            db.execute('INSERT INTO targets VALUES(?,?,?,?)', ('D2:repo__pr42:openspec','DETECT_RUNNING',1,'{}'))
        doc = provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['group'],doc['formal_starts'],doc['running']),('D2',1,1))
        page = ui.round_page(viewer,self.bench,[],'ti-d')
        self.assertIn('D2 组实时进度',page)
        self.assertIn('C、D 均为历史结果',page)
        write_json(self.run/'execution-status.json', {'stage':'WAITING_FOR_DOCKER_CREATE'})
        self.assertIn('等待 Docker 容器创建恢复',provider.snapshot(self.bench,self.entry)['label'])
        plan['groups']=['D']
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        with self.assertRaisesRegex(ValueError,'范围'):
            provider.snapshot(self.bench,self.entry)

    def test_ef_group_progress_is_separate_and_page2_count_is_passive(self):
        plan=dict(self.plan,version='static-ti-ef-run-v1',groups=['E','F'],
                  targets=[dict(r,group=g) for r in self.plan['targets'] for g in ('E','F')])
        write_json(self.run/'plan.json',plan)
        self.entry.update(experiment_group='E',plan_sha256=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest())
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INT,detail TEXT)')
            db.execute('INSERT INTO targets VALUES(?,?,?,?)',('E:repo__pr42:openspec','DETECT_RUNNING',1,'{}'))
            db.execute('INSERT INTO targets VALUES(?,?,?,?)',('F:repo__pr42:openspec','DETECT_SEALED',1,'{}'))
        write_json(self.run/'live-status.json',{'page2_usage':{'tasks_measured':1,'page2_expansions_observed':3}})
        before=self.files();e=provider.snapshot(self.bench,self.entry)
        self.assertEqual((e['expected'],e['running'],e['sealed'],e['page2_expansions']),(6,1,0,3))
        self.assertIn('第二页展开 3',provider.summary_text(e))
        self.entry['experiment_group']='F';f=provider.snapshot(self.bench,self.entry)
        self.assertEqual((f['expected'],f['running'],f['sealed']),(6,0,1))
        self.assertIsNone(f['page2_expansions'])
        self.assertEqual(before,self.files())

    def test_dead_or_recycled_controller_is_not_shown_as_live(self):
        self.journal([(42, 'openspec', 'DETECT_RUNNING', 1)])
        write_json(self.run/'workflow-process.json', {'pid': os.getpid(), 'start_ticks': 'wrong'})
        doc = provider.snapshot(self.bench, self.entry)
        self.assertFalse(doc['workflow_alive'])
        self.assertIn('已退出', doc['label'])
        self.assertIn('需核查', provider.state_label('DETECT_RUNNING', doc))

    def test_unfinished_preparation_is_bound_to_frozen_group_inputs(self):
        plan=dict(self.plan,version='static-ti-ef2-run-v1',groups=['E2','F2'],
                  configs={'E2':'config-e2.json','F2':'config-f2.json'},
                  targets=[dict(r,group=g,base_sha='a'*40) for r in self.plan['targets'] for g in ('E2','F2')])
        write_json(self.run/'plan.json',plan)
        self.entry.update(experiment_group='E2',plan_sha256=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest())
        files={}
        for group in ('E2','F2'):
            relative=plan['configs'][group]
            path=self.run/'execution-root'/relative
            write_json(path,{'test_intention':{'artifacts':{'a'*40:{'sha256':group+'-manifest'}}}})
            files[relative]=hashlib.sha256(path.read_bytes()).hexdigest()
        write_json(self.run/'execution-lock.json',{'files':files})
        write_json(self.run/'execution-status.json',{'stage':'PREPARING_NO_MODELS','group':'E2'})
        task=self.run/'execution-root/sdd-bench/scrapy-sdd/batch/runs/round-e2/tasks/repo__pr42'
        write_json(task/'test-intention.json',{'base_sha':'a'*40,'manifest_sha256':'E2-manifest'})
        write_json(task/'initial-workspaces.json',{'frozen':True})
        write_json(task/'preflight-summary.json',{'status':'READY'})
        before=self.files()
        e=provider.snapshot(self.bench,self.entry)
        self.assertEqual((e['workspaces_frozen'],e['prepared'],e['formal_starts']),(1,1,0))
        self.entry['experiment_group']='F2'
        f=provider.snapshot(self.bench,self.entry)
        self.assertEqual((f['workspaces_frozen'],f['prepared'],f['formal_starts']),(0,0,0))
        self.assertEqual(before,self.files())
        self.entry['experiment_group']='E2'
        write_json(self.run/'execution-root/config-e2.json',{'changed':True})
        with self.assertRaisesRegex(ValueError,'冻结哈希'):
            provider.snapshot(self.bench,self.entry)

    def test_ef2_has_separate_scope_and_passive_page2_progress(self):
        plan=dict(self.plan,version='static-ti-ef2-run-v1',groups=['E2','F2'],
                  targets=[dict(r,group=g) for r in self.plan['targets'] for g in ('E2','F2')])
        write_json(self.run/'plan.json',plan)
        self.entry.update(experiment_group='E2',plan_sha256=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest())
        write_json(self.bench/'batch/viewer/rounds.json',{'version':1,'rounds':[self.entry]})
        write_json(self.run/'execution-status.json',{'stage':'RUNNING_AUTHORIZED_EF2'})
        write_json(self.run/'live-status.json',{'page2_usage':{'tasks_measured':1,'page2_expansions_observed':4}})
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INT,detail TEXT)')
            db.execute('INSERT INTO targets VALUES(?,?,?,?)',('E2:repo__pr42:openspec','DETECT_RUNNING',1,'{}'))
            db.execute('INSERT INTO targets VALUES(?,?,?,?)',('F2:repo__pr42:openspec','DETECT_SEALED',1,'{}'))
        e=provider.snapshot(self.bench,self.entry)
        self.assertEqual((e['group'],e['running'],e['sealed'],e['page2_expansions']),('E2',1,0,4))
        self.assertIn('第二页展开 4',provider.summary_text(e))
        self.assertIn('B/C 字段加权 BM25',ui.round_page(viewer,self.bench,[],'ti-d'))
        self.entry['experiment_group']='F2'
        f=provider.snapshot(self.bench,self.entry)
        self.assertEqual((f['running'],f['sealed'],f['page2_expansions']),(0,1,None))
        self.entry['experiment_group']='E'
        with self.assertRaisesRegex(ValueError,'组别'):
            provider.snapshot(self.bench,self.entry)

    def test_invalid_plan_scope_journal_or_completion_is_not_silent_zero(self):
        write_json(self.run/'plan.json', dict(self.plan, model='changed'))
        with self.assertRaisesRegex(ValueError, '哈希'):
            provider.snapshot(self.bench, self.entry)
        write_json(self.run/'plan.json', self.plan)
        self.journal([(999, 'openspec', 'DETECT_SEALED', 1)])
        with self.assertRaisesRegex(ValueError, '范围'):
            provider.snapshot(self.bench, self.entry)
        (self.run/'ledger.sqlite3').unlink()
        write_json(self.run/'completion.json', {'status': 'COMPLETE', 'targets': 6})
        with self.assertRaisesRegex(ValueError, '终态'):
            provider.snapshot(self.bench, self.entry)

    def test_valid_completion_keeps_failures_and_works_after_controller_exit(self):
        self.journal([(pr, m, 'FAILED' if m == 'speckit' else 'DETECT_SEALED', 1)
                      for pr in [42, 43] for m in provider.METHODS])
        write_json(self.run/'completion.json', {'status': 'COMPLETE', 'targets': 6})
        write_json(self.run/'workflow-process.json', {})
        doc = provider.snapshot(self.bench, self.entry)
        self.assertEqual((doc['complete'], doc['failed'], doc['terminal']), (True, 2, 6))
        self.assertEqual(doc['label'], '实验完成')

    def test_http_api_bypasses_discovery_and_does_not_write(self):
        before = self.files()
        server = viewer.make_server(self.bench, '127.0.0.1', 0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        connection = http.client.HTTPConnection(*server.server_address)
        try:
            with patch.object(viewer, 'discover', side_effect=AssertionError('API must not discover')):
                connection.request('GET', '/api/intention-results/ti-d')
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())['expected'], 6)
                connection.request('GET', '/api/intention-results/unknown')
                response = connection.getresponse()
                self.assertEqual(response.status, 404)
                response.read()
                write_json(self.run/'plan.json', {})
                connection.request('GET', '/api/intention-results/ti-d')
                response = connection.getresponse()
                self.assertEqual(response.status, 422)
                response.read()
                write_json(self.run/'plan.json', self.plan)
            connection.request('GET', '/content/round/ti-d')
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn('D组', response.read().decode())
        finally:
            connection.close()
            server.shutdown()
            server.server_close()
            thread.join()
        self.assertEqual(before, self.files())

    def test_browser_updates_without_page_reload_and_reports_poll_failures(self):
        if not shutil.which('node'):
            self.skipTest('Node not available')
        doc = provider.snapshot(self.bench, self.entry)
        script = provider.live_script(self.entry).removeprefix('<script>').removesuffix('</script>')
        harness = '''
let tick;const nodes={};let data=DOC,fail=false;
const scope={querySelector:s=>nodes[s]||(nodes[s]={textContent:'',style:{}})};
global.document={hidden:false,querySelector:()=>scope,addEventListener:()=>{}};
global.setInterval=(f,ms)=>{if(ms!==15000)throw Error('interval');tick=f;};
global.fetch=async()=>({ok:!fail,status:422,json:async()=>data});
SCRIPT
(async()=>{await new Promise(r=>setTimeout(r,0));
 data.prepared=1;data.terminal=2;data.targets[0].state='FAILED';await tick();
 if(!nodes['[data-ti="summary"]'].textContent.includes('正式终态 2/6'))throw Error('stale count');
 if(nodes['[data-ti-target="42:openspec"]'].textContent!=='失败')throw Error('stale target');
 fail=true;await tick();if(!nodes['[data-ti="error"]'].textContent.includes('上次状态'))throw Error('poll failure hidden');
})();'''
        result = subprocess.run(['node', '-e', harness.replace('DOC', json.dumps(doc)).replace('SCRIPT', script)],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)


    def test_g2_progress_uses_its_own_group_and_iteration_counters(self):
        self.plan.update(version='g2-run-v1',groups=['G2'])
        for row in self.plan['targets']:
            row.update(group='G2',base_sha='a'*40)
        write_json(self.run/'plan.json',self.plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        write_json(self.run/'execution-status.json',{'stage':'RUNNING_AUTHORIZED_G2_ONLY'})
        before=self.files()
        doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual(doc['group'],'G2')
        self.assertEqual(doc['label'],'G2 正式实验运行中')
        self.assertEqual(doc['g_iteration']['snapshots'],0)
        self.assertEqual(doc['g_iteration']['container_probes_expected'],3)
        self.assertEqual(before,self.files())



    def test_b2_fitted_weights_progress_is_readonly(self):
        plan=dict(self.plan,version='b-fitted-weights-run-v1',groups=['B2'],
                  targets=[dict(r,group='B2') for r in self.plan['targets']])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        write_json(self.bench/'batch/viewer/rounds.json',{'version':1,'rounds':[self.entry]})
        write_json(self.run/'execution-status.json',{'stage':'RUNNING_AUTHORIZED_B2'})
        before=self.files()
        doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual((doc['group'],doc['expected'],doc['pending']),('B2',6,6))
        self.assertEqual(doc['label'],'B2 拟合权重实验运行中')
        self.assertIn('Scrapy 留出',ui.round_page(viewer,self.bench,[],'ti-d'))
        self.assertEqual(before,self.files())

    def test_b2_runtime_wait_is_fresh_pinned_and_preparation_only(self):
        from datetime import datetime,timezone
        plan=dict(self.plan,version='b-fitted-weights-run-v1',groups=['B2'],
                  targets=[dict(r,group='B2') for r in self.plan['targets']])
        write_json(self.run/'plan.json',plan)
        self.entry['plan_sha256']=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest()
        write_json(self.run/'execution-status.json',{'stage':'PREPARING_NO_MODELS'})
        waiting={'active':True,'group':'B2','at':datetime.now(timezone.utc).isoformat(),
                 'plan_sha256':self.entry['plan_sha256']}
        write_json(self.run/'runtime-wait.json',waiting)
        before=self.files()
        doc=provider.snapshot(self.bench,self.entry)
        self.assertEqual(doc['stage'],'WAITING_FOR_DOCKER_CREATE')
        self.assertEqual(before,self.files())
        write_json(self.run/'execution-status.json',{'stage':'RUNNING_AUTHORIZED_B2'})
        self.assertEqual(provider.snapshot(self.bench,self.entry)['stage'],'RUNNING_AUTHORIZED_B2')
        write_json(self.run/'execution-status.json',{'stage':'PREPARING_NO_MODELS'})
        write_json(self.run/'runtime-wait.json',dict(waiting,at='2020-01-01T00:00:00+00:00'))
        self.assertEqual(provider.snapshot(self.bench,self.entry)['stage'],'PREPARING_NO_MODELS')

    def test_b0_b1_weights_experiment_has_separate_readonly_progress(self):
        plan=dict(self.plan,version='b-field-weights-paired-run-v1',groups=['B0','B1'],
                  targets=[dict(r,group=g) for r in self.plan['targets'] for g in ('B0','B1')])
        write_json(self.run/'plan.json',plan)
        self.entry.update(experiment_group='B0',plan_sha256=hashlib.sha256((self.run/'plan.json').read_bytes()).hexdigest())
        write_json(self.bench/'batch/viewer/rounds.json',{'version':1,'rounds':[self.entry]})
        write_json(self.run/'execution-status.json',{'stage':'RUNNING_AUTHORIZED_B01'})
        with sqlite3.connect(self.run/'ledger.sqlite3') as db:
            db.execute('CREATE TABLE targets(key TEXT PRIMARY KEY,state TEXT,starts INT,detail TEXT)')
            for row in plan['targets']:
                state='FAILED' if row['group']=='B1' and row['method']=='speckit' else 'DETECT_SEALED'
                db.execute('INSERT INTO targets VALUES(?,?,?,?)',
                           (':'.join((row['group'],row['task_id'],row['method'])),state,1,'{}'))
        write_json(self.run/'completion.json',{'status':'COMPLETE','targets':12})
        before=self.files()
        b0=provider.snapshot(self.bench,self.entry)
        self.assertEqual((b0['group'],b0['expected'],b0['formal_starts'],b0['failed']),('B0',6,6,0))
        self.assertIn('四仓库校准权重',ui.round_page(viewer,self.bench,[],'ti-d'))
        self.entry['experiment_group']='B1';b1=provider.snapshot(self.bench,self.entry)
        self.assertEqual((b1['group'],b1['terminal'],b1['failed']),('B1',6,2))
        self.assertTrue(b1['complete'])
        self.assertEqual(before,self.files())
        self.entry['experiment_group']='B'
        with self.assertRaisesRegex(ValueError,'组别'):provider.snapshot(self.bench,self.entry)

if __name__ == '__main__':
    unittest.main()
