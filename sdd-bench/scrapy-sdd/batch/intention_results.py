"""Read-only live presentation for an externally controlled TI experiment.

Only a registry-pinned plan, preparation summaries and the controller journal are
read. Requests never invoke preparation, evaluation, model dispatch or retries.
"""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3

PROVIDER = 'test-intention-run-v1'
METHODS = ('openspec', 'speckit', 'cc-sdd')
STATES = {'PENDING': '待运行', 'DETECT_RUNNING': '运行中',
          'DETECT_SEALED': '已封存', 'FAILED': '失败', 'BLOCKED': '阻塞'}
STAGES = {
    'PREPARING_DS_BASE_NO_MODELS': 'ds-base Top-200 输入核验中（无模型调用）',
    'DS_BASE_READY_FOR_AUTHORIZED_RUN': 'ds-base 输入已冻结，离线验收完成',
    'RUNNING_AUTHORIZED_DS_BASE': 'ds-base DeepSeek 单次筛选中',
    'PREPARING_BASELINE_NO_MODELS': 'baseline 纯仓库输入准备中',
    'PREPARED_BASELINE_NO_MODELS': 'baseline 输入已冻结',
    'BASELINE_CONTAINER_PROBES_NO_MODELS': 'baseline 无TI隔离容器预检中',
    'BASELINE_READY_FOR_AUTHORIZED_RUN': 'baseline 离线验收完成',
    'RUNNING_AUTHORIZED_BASELINE': 'baseline 原生Codex定位中',
    'PREPARING_B2BASELINE_NO_MODELS': 'B2baseline 原生工作区准备中',
    'PREPARED_B2BASELINE_NO_MODELS': 'B2baseline 输入已冻结',
    'B2BASELINE_CONTAINER_PROBES_NO_MODELS': 'B2baseline 无SDD容器预检中',
    'B2BASELINE_READY_FOR_AUTHORIZED_RUN': 'B2baseline 离线验收完成',
    'RUNNING_AUTHORIZED_B2BASELINE': 'B2baseline 原生Codex定位中',
    'PREPARING_B21_NO_MODELS': 'B21 二轮输入准备中',
    'PREPARED_B21_NO_MODELS': 'B21 二轮输入已冻结',
    'B21_CONTAINER_PROBES_NO_MODELS': 'B21 TI 隔离容器预检中',
    'RUNNING_AUTHORIZED_B21_REFINE': 'B21 共享辅助二轮复核运行中',
    'B21_READY_FOR_AUTHORIZED_RUN': 'B21 离线验收完成，准备正式执行',
    'PREPARING_B01_NO_MODELS': 'B01 二轮输入准备中',
    'PREPARED_B01_NO_MODELS': 'B01 二轮输入已冻结',
    'B01_CONTAINER_PROBES_NO_MODELS': 'B01 TI 隔离容器预检中',
    'RUNNING_AUTHORIZED_B01_REFINE': 'B01 共享辅助二轮复核运行中',
    'COPYING_B2_RUNTIME_NO_MODELS': 'B2 准备中：复制冻结 B 运行环境',
    'B2_READY_FOR_AUTHORIZED_RUN': 'B2 拟合权重离线验收完成，准备正式执行',
    'RUNNING_AUTHORIZED_B2': 'B2 拟合权重实验运行中',
    'COPYING_B_RUNTIME_NO_MODELS': 'B0/B1 准备中：复制冻结 B 运行环境',
    'COPYING_B_MATERIALS_NO_MODELS': 'B0/B1 准备中：发布原版与校准权重材料',
    'B01_READY_FOR_AUTHORIZED_RUN': 'B0/B1 离线验收完成，准备正式执行',
    'RUNNING_AUTHORIZED_B01': 'B0/B1 同期权重实验运行中',
    'COPYING_G_RUNTIME_NO_MODELS': 'G 准备中：复制冻结运行环境',
    'COPYING_G_MATERIALS_NO_MODELS': 'G 准备中：发布新版菜单材料',
    'SETUP_COMPLETE_NO_MODELS': '配置已冻结，尚未派发模型',
    'G_READY_AWAITING_MODEL_AUTHORIZATION': 'G 准备与容器预检完成，等待正式模型执行授权',
    'RUNNING_AUTHORIZED_G_ONLY': 'G 正式实验运行中',
    'G2_READY_AWAITING_MODEL_AUTHORIZATION': 'G2 准备与容器预检完成，等待正式派发',
    'RUNNING_AUTHORIZED_G2_ONLY': 'G2 正式实验运行中',
    'PREPARING_NO_MODELS': '准备中：逐 PR 检查',
    'PREPARED_NO_MODELS': '准备完成，等待离线验收',
    'CONTAINER_PROBES_NO_MODELS': '离线验收：容器入口检查',
    'ACCEPTED_READY_FOR_AUTHORIZED_D_RUN': '离线验收完成，等待正式执行',
    'RUNNING_AUTHORIZED_D_ONLY': '正式实验运行中',
    'ACCEPTED_READY_FOR_AUTHORIZED_D2_RUN': 'D2 离线验收完成，等待正式执行',
    'RUNNING_AUTHORIZED_D2_ONLY': 'D2 正式实验运行中',
    'RUNNING_AUTHORIZED_EF': 'E/F 同期实验运行中',
    'ACCEPTED_READY_FOR_AUTHORIZED_EF_RUN': 'E/F 离线验收完成，等待正式执行',
    'RUNNING_AUTHORIZED_EF2': 'E2/F2 同期 BM25 实验运行中',
    'ACCEPTED_READY_FOR_AUTHORIZED_EF2_RUN': 'E2/F2 离线验收完成，等待正式执行',
    'WAITING_FOR_DOCKER_CREATE': '等待 Docker 容器创建恢复；正式模型任务尚未启动',
    'SETUP_COPYING_FROZEN_RUNTIME_NO_MODELS': 'OpenSpec-Routed v1 准备中：复制冻结运行环境',
    'READY_FOR_AUTHORIZED_RUN': 'OpenSpec-Routed v1 离线验收完成，等待正式执行',
    'RUNNING_AUTHORIZED_OPENSPEC_ROUTED': 'OpenSpec-Routed v1 正式实验运行中',
    'ALL_TERMINAL_SCORING_ON_HOST': '目标全部终结，宿主机评分中',
    'COMPLETE': '实验完成', 'STOPPED_INSPECT_REQUIRED': '已停止，需核查',
}


def read(path, default=None):
    if path.is_symlink():
        raise ValueError('实验展示来源不能是符号链接')
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding='utf-8'))


def alive(process):
    try:
        fields = Path(f"/proc/{int(process['pid'])}/stat").read_text().split(') ', 1)[1].split()
        return fields[0] != 'Z' and fields[19] == str(process['start_ticks'])
    except (KeyError, ValueError, OSError, IndexError):
        return False


def snapshot(bench, entry):
    """Return an allowlisted view; no raw journal details, paths or gold."""
    try:
        return _snapshot(entry)
    except (KeyError, TypeError, AttributeError, sqlite3.Error) as error:
        raise ValueError('TI 实验进度记录无效或暂不可读') from error


def preparing_rounds(root, runs, plan, group):
    """Identify an unfinished preparation by its pinned material, without running it."""
    phase=read(root/'execution-status.json',{})
    if phase.get('stage')!='PREPARING_NO_MODELS' or phase.get('group')!=group:
        return []
    relative=plan.get('configs',{}).get(group)
    if not relative:
        return []
    execution=root/'execution-root'
    config_path=execution/relative
    if not config_path.resolve().is_relative_to(execution.resolve()) or config_path.is_symlink():
        raise ValueError('准备配置路径无效')
    expected=read(root/'execution-lock.json',{}).get('files',{}).get(relative)
    if not expected or hashlib.sha256(config_path.read_bytes()).hexdigest()!=expected:
        raise ValueError('准备配置与冻结哈希不一致')
    artifacts=read(config_path)['test_intention']['artifacts']
    result=[]
    group_rows={r['task_id']:r for r in plan['targets'] if r['group']==group}
    for directory in runs.glob('round-*'):
        if directory.is_symlink():
            raise ValueError('准备目录不能是符号链接')
        for identity,row in group_rows.items():
            material=read(directory/'tasks'/identity/'test-intention.json')
            if material is None:
                continue
            if (material.get('base_sha')==row['base_sha'] and
                    material.get('manifest_sha256')==artifacts[row['base_sha']]['sha256']):
                result.append(directory)
            break
    return result


def g_progress(task, method):
    """Expose counters from verified commits only, never candidate contents."""
    value = {'round':0,'snapshots':0,'confirmed':0,'investigation_pending':0,
             'snapshot_status':'NO_COMMITTED_SNAPSHOT','delivery':None}
    if task is None:
        return value
    directory = task/'runs'/method/'detect/planning-artifacts'
    if not (directory/'.g-iteration/head.json').exists():
        return value
    try:
        from .public_detect import iteration
        material = task/'runs'/method/'detect/workspace/test-intentions'
        context,payload,_ = iteration.load(directory,material,recovery=True)
        if context.get('task_id')!=task.name or context.get('method')!=method:
            raise ValueError('Iteration identity mismatch')
        state = payload['state']
        value.update(round=state['round'],snapshots=state['round'],
                     confirmed=len(state['draft']['candidates']),
                     investigation_pending=len(state['pending']),snapshot_status='VERIFIED')
        session = context['session_id']
        if not re.fullmatch(r'[a-zA-Z0-9_.-]+',session):
            raise ValueError('Invalid session identity')
        delivery = read(task/'runs'/method/'detect/executions'/session/'attempt-1/g-delivery.json',{})
        if delivery.get('status') in ('NORMAL','ROLLOUT_RECOVERED','FAILED'):
            value['delivery'] = delivery['status']
    except (OSError,ValueError,KeyError,TypeError,sqlite3.Error):
        value.update(round=None,snapshots=None,confirmed=None,investigation_pending=None,
                     snapshot_status='UNAVAILABLE',delivery=None)
    return value



def _snapshot(entry):
    root = Path(entry['run_root'])
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise ValueError('TI 实验目录无效')
    path = root / 'plan.json'
    if path.is_symlink():
        raise ValueError('实验计划不能是符号链接')
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != entry.get('plan_sha256'):
        raise ValueError('TI 实验计划与登记哈希不一致')
    plan = json.loads(raw)
    rows = plan['targets']
    native = plan.get('version') in ('b2-native-baseline-run-v1','raw-native-baseline-run-v1')
    direct_api = plan.get('version') == 'ds-base-api-run-v1'
    openspec_routed = plan.get('version') == 'openspec-routed-v1'
    methods = ('deepseek-api',) if direct_api else ('native',) if native else ('openspec',) if openspec_routed else METHODS
    if direct_api and plan.get('methods') != ['deepseek-api']:
        raise ValueError('直接 API 基线方法范围无效')
    if native and plan.get('methods') != ['native']:
        raise ValueError('原生基线方法范围无效')
    if openspec_routed and plan.get('methods') != ['openspec']:
        raise ValueError('OpenSpec-Routed 方法范围无效')
    paired_groups = {'static-ti-ef-run-v1':['E','F'], 'static-ti-ef2-run-v1':['E2','F2'],
                     'b-field-weights-paired-run-v1':['B0','B1'],
                     'openspec-routed-v1':['R1_pure','R2_b2_ti']}.get(plan['version'])
    paired = paired_groups is not None
    all_rows = rows
    if paired:
        if (plan['groups']!=paired_groups or entry.get('experiment_group') not in paired_groups
                or len(rows)!=len(plan['prs'])*len(methods)*2
                or len({(r['group'],r['task_id'],r['method']) for r in rows})!=len(rows)
                or any(r['group'] not in paired_groups for r in rows)):
            raise ValueError('E/F 展示组别无效')
        group=entry['experiment_group']
        rows=[r for r in rows if r['group']==group]
    expected = {(r['group'], r['task_id'], r['method']) for r in rows}
    prs = plan['prs']
    if not paired:group = {'dynamic-d-run-v1': 'D', 'dynamic-d2-run-v1': 'D2', 'g-run-v1':'G', 'g2-run-v1':'G2', 'b-fitted-weights-run-v1':'B2', 'b01-refine-run-v1':'B01', 'b21-refine-run-v1':'B21', 'b2-native-baseline-run-v1':'B2baseline', 'raw-native-baseline-run-v1':'baseline', 'ds-base-api-run-v1':'ds-base'}.get(plan['version'])
    if (group is None or not paired and plan['groups'] != [group]
            or len(rows) != len(expected) or len(rows) != len(prs)*len(methods)
            or {r['pr'] for r in rows} != set(prs)
            or any(r['group'] != group or r['method'] not in methods
                   or not re.fullmatch(r'[a-zA-Z0-9_.-]+', r['task_id']) for r in rows)
            or any({r['method'] for r in rows if r['pr'] == pr} != set(methods) for pr in prs)):
        raise ValueError('TI 实验目标范围不完整')
    journal = {}
    ledger = root / 'ledger.sqlite3'
    if ledger.is_symlink():
        raise ValueError('实验 journal 不能是符号链接')
    if ledger.exists():
        with sqlite3.connect(ledger.as_uri()+'?mode=ro', uri=True, timeout=2) as db:
            journal = {k: (s, n) for k, s, n in db.execute('SELECT key,state,starts FROM targets')}
    keys = {':'.join((r['group'], r['task_id'], r['method'])) for r in all_rows}
    if (set(journal)-keys or any(s not in STATES or type(n) is not int or n not in (0, 1)
                                for s, n in journal.values())):
        raise ValueError('TI journal 与计划范围不一致')
    if paired:journal={k:v for k,v in journal.items() if k.startswith(group+':')}
    runs = root / 'execution-root/sdd-bench/scrapy-sdd/batch/runs'
    rounds = list(runs.glob('round-*'))
    if paired:
        references=read(root/'prepared-groups.json',{})
        path=Path(references[group]['manifest']) if group in references else None
        if path and not path.resolve().is_relative_to(runs.resolve()):raise ValueError('E/F 准备路径无效')
        rounds=[path.parent] if path else preparing_rounds(root,runs,plan,group)
    if len(rounds) > 1:
        raise ValueError('TI 准备目录不唯一，无法确认进度')
    tasks = rounds[0]/'tasks' if rounds else None
    preparation = {}
    workspaces = 0
    for row in rows:
        if row['task_id'] not in preparation:
            summary = read(tasks/row['task_id']/'preflight-summary.json') if tasks else None
            preparation[row['task_id']] = '已检查' if summary else '待检查'
            workspaces += bool(read(tasks/row['task_id']/'initial-workspaces.json')) if tasks else False
    if group in ('B01','B21','B2baseline','baseline'):
        preparation = {}
        for row in rows:
            probe = read(root/'container-probes'/(row['base_sha']+'.json'), {})
            preparation[row['task_id']] = '已检查' if probe.get('status')=='PASS' else '待检查'
        workspaces = len({r['task_id'] for r in rows
                          if ((root/'tasks'/r['task_id']/r['method']/'task-input.json') if group=='baseline' else (root/'tasks'/r['task_id']/r['method']/'inputs'/('task.md' if native else 'first.json'))).is_file()})
    if direct_api:
        preparation = {r['task_id']: '已检查' if read(root/'tasks'/r['task_id']/r['method']/'preflight.json', {}).get('status')=='PASS' else '待检查' for r in rows}
        workspaces = sum((root/'tasks'/r['task_id']/r['method']/'request.json').is_file() for r in rows)
    targets = [dict(pr=r['pr'], method=r['method'],
                    state=journal.get(':'.join((r['group'], r['task_id'], r['method'])), ('PENDING', 0))[0],
                    preparation=preparation[r['task_id']]) for r in rows]
    g = None
    if group in ('G','G2'):
        for target,row in zip(targets,rows):
            target['iteration'] = g_progress(tasks/row['task_id'] if tasks else None,row['method'])
        counters = [t['iteration'] for t in targets]
        probes = [read(p,{}) for p in (root/'container-probes').glob(group+'-*.json')]
        passed = {(p.get('base_sha'),p.get('method')) for p in probes
                  if p.get('group')==group and p.get('returncode')==0 and p.get('probe',{}).get('pass')}
        g = {'snapshots':sum(c['snapshots'] or 0 for c in counters),
             'tasks_with_snapshot':sum(c['snapshot_status']=='VERIFIED' for c in counters),
             'unavailable_snapshot_tasks':sum(c['snapshot_status']=='UNAVAILABLE' for c in counters),
             'normal':sum(t['state']=='DETECT_SEALED' and t['iteration']['delivery']=='NORMAL' for t in targets),
             'recovered':sum(t['state']=='DETECT_SEALED' and t['iteration']['delivery']=='ROLLOUT_RECOVERED' for t in targets),
             'container_probes_passed':len(passed),'container_probes_expected':len({r['base_sha'] for r in rows})*3}
    counts = Counter(t['state'] for t in targets)
    stage = read(root/'execution-status.json', {}).get('stage', 'UNKNOWN')
    if group == 'B2' and stage in ('PREPARING_NO_MODELS','CONTAINER_PROBES_NO_MODELS'):
        waiting = read(root/'runtime-wait.json', {})
        try:
            age = (datetime.now(timezone.utc)-datetime.fromisoformat(waiting['at'])).total_seconds()
        except (KeyError,TypeError,ValueError):
            age = 999
        if (waiting.get('active') is True and waiting.get('group')=='B2'
                and waiting.get('plan_sha256')==entry['plan_sha256'] and 0<=age<90):
            stage = 'WAITING_FOR_DOCKER_CREATE'
    complete = read(root/'completion.json')
    completed = bool(complete and complete.get('status') == 'COMPLETE')
    if completed and (complete.get('targets') != len(all_rows)
                      or sum(counts[s] for s in ('DETECT_SEALED', 'FAILED', 'BLOCKED')) != len(rows)):
        raise ValueError('完成记录与目标终态数量不一致')
    process_alive = alive(read(root/'workflow-process.json', {}))
    if stage == 'STOPPED_INSPECT_REQUIRED':
        label = STAGES[stage]
    elif completed:
        label = '实验完成'
    elif stage in ('G_READY_AWAITING_MODEL_AUTHORIZATION','G2_READY_AWAITING_MODEL_AUTHORIZATION','B01_READY_FOR_AUTHORIZED_RUN','B21_READY_FOR_AUTHORIZED_RUN','B2BASELINE_READY_FOR_AUTHORIZED_RUN','BASELINE_READY_FOR_AUTHORIZED_RUN','DS_BASE_READY_FOR_AUTHORIZED_RUN','READY_FOR_AUTHORIZED_RUN'):
        label = STAGES[stage]
    elif not process_alive:
        label = '控制进程已退出，需核查'
    else:
        label = STAGES.get(stage, '准备中')
    sealed = counts['DETECT_SEALED']
    failed = counts['FAILED']+counts['BLOCKED']
    usage=read(root/'live-status.json',{}).get('page2_usage',{}) if paired and group in ('E','E2') else {}
    return {'experiment_id': entry['id'], 'group': group, 'at': datetime.now(timezone.utc).isoformat(),
            'stage': stage, 'label': label, 'workflow_alive': process_alive,
            'complete': completed,
            'expected': len(rows), 'prs': prs, 'methods': list(methods),
            'workspaces_frozen': workspaces,
            'prepared': sum(v == '已检查' for v in preparation.values()),
            'formal_starts': sum(n for s, n in journal.values()),
            'sealed': sealed, 'failed': failed, 'terminal': sealed+failed,
            'running': counts['DETECT_RUNNING'], 'pending': counts['PENDING'],
            'page2_expansions':usage.get('page2_expansions_observed') if usage.get('tasks_measured') else None,
            'g_iteration':g,
            'targets': targets, 'model': plan['model'], 'effort': plan['effort'],
            'rollout_per_target': plan['rollout_per_target'],
            'max_output_tokens': plan.get('max_output_tokens'),
            'max_parallel': plan['max_parallel'], 'timeout_seconds': plan['timeout_seconds']}


def state_label(state, doc):
    if state == 'DETECT_RUNNING' and not doc['workflow_alive']:
        return '记录为运行中，进程需核查'
    return STATES[state]


def target_label(target, doc):
    text = state_label(target['state'],doc)
    if doc['group'] in ('G','G2'):
        record = target['iteration']
        delivery = {'NORMAL':'正常交付','ROLLOUT_RECOVERED':'预算回收','FAILED':'交付失败'}.get(record['delivery'])
        if delivery:
            text += ' · '+delivery
        if record['snapshot_status']=='VERIFIED':
            text += f" · 第 {record['round']} 轮 · 已保存 {record['confirmed']} · 待调查 {record['investigation_pending']}"
        elif record['snapshot_status']=='UNAVAILABLE':
            text += ' · 快照暂不可读'
    return text


def summary_text(doc):
    return (f"{doc['label']}；工作区准备 {doc['workspaces_frozen']}/{len(doc['prs'])} PR；"
            f"准备检查 {doc['prepared']}/{len(doc['prs'])} PR；"
            f"正式终态 {doc['terminal']}/{doc['expected']}；已封存 {doc['sealed']} · "
            f"失败/阻塞 {doc['failed']} · 运行记录 {doc['running']} · 待运行 {doc['pending']}"+
            (f"；第二页展开 {doc['page2_expansions'] if doc['page2_expansions'] is not None else '待记录'}" if doc['group'] in ('E','E2') else '')+
            (f"；容器预检 {doc['g_iteration']['container_probes_passed']}/{doc['g_iteration']['container_probes_expected']}"
             f"；快照 {doc['g_iteration']['snapshots']} · 正常交付 {doc['g_iteration']['normal']} · 预算回收 {doc['g_iteration']['recovered']}"
             f" · 快照不可读 {doc['g_iteration']['unavailable_snapshot_tasks']}" if doc['group'] in ('G','G2') else ''))


def live_script(entry):
    identifier = json.dumps(entry['id'])
    return '''<script>
(() => {
const id=IDENTIFIER, scope=document.querySelector('[data-ti-id="'+id+'"]');
if(!scope)return;
const put=(key,value)=>{const n=scope.querySelector('[data-ti="'+key+'"]');if(n)n.textContent=value;};
const names={PENDING:'待运行',DETECT_RUNNING:'运行中',DETECT_SEALED:'已封存',FAILED:'失败',BLOCKED:'阻塞'};
let busy=false;
async function tick(){
 if(busy||document.hidden)return;busy=true;
 try{
  const r=await fetch('/api/intention-results/'+encodeURIComponent(id),{cache:'no-store'});
  if(!r.ok)throw Error('进度读取失败（HTTP '+r.status+'），请刷新核查');
  const d=await r.json();
  put('summary',d.label+'；工作区准备 '+d.workspaces_frozen+'/'+d.prs.length+' PR；准备检查 '+d.prepared+'/'+d.prs.length+' PR；正式终态 '+d.terminal+'/'+d.expected+'；已封存 '+d.sealed+' · 失败/阻塞 '+d.failed+' · 运行记录 '+d.running+' · 待运行 '+d.pending+(['E','E2'].includes(d.group)?'；第二页展开 '+(d.page2_expansions??'待记录'):'')+(['G','G2'].includes(d.group)?'；容器预检 '+d.g_iteration.container_probes_passed+'/'+d.g_iteration.container_probes_expected+'；快照 '+d.g_iteration.snapshots+' · 正常交付 '+d.g_iteration.normal+' · 预算回收 '+d.g_iteration.recovered+' · 快照不可读 '+d.g_iteration.unavailable_snapshot_tasks:''));
  put('heartbeat',new Date(d.at).toLocaleString());put('error','');
  put('starts',d.formal_starts+'/'+d.expected);
  for(const [key,value,total] of [['prepare',d.prepared,d.prs.length],['formal',d.terminal,d.expected]]){
   const n=scope.querySelector('[data-ti-bar="'+key+'"]');if(n)n.style.width=(100*value/Math.max(1,total))+'%';
  }
  for(const t of d.targets){
   const n=scope.querySelector('[data-ti-target="'+t.pr+':'+t.method+'"]');
   if(n){let label=t.state==='DETECT_RUNNING'&&!d.workflow_alive?'记录为运行中，进程需核查':names[t.state];
    if(['G','G2'].includes(d.group)){const i=t.iteration,delivery={NORMAL:'正常交付',ROLLOUT_RECOVERED:'预算回收',FAILED:'交付失败'}[i.delivery];
     if(delivery)label+=' · '+delivery;
     if(i.snapshot_status==='VERIFIED')label+=' · 第 '+i.round+' 轮 · 已保存 '+i.confirmed+' · 待调查 '+i.investigation_pending;
     else if(i.snapshot_status==='UNAVAILABLE')label+=' · 快照暂不可读';}
    n.textContent=label;}
   const p=scope.querySelector('[data-ti-preparation="'+t.pr+'"]');if(p)p.textContent=t.preparation;
  }
  const done=scope.querySelector('[data-ti="completion"]');
  if(done)done.textContent=d.complete?'实验完成，目标均已终结。':'目标封存与最终评分完成后，再分析定位质量。';
 }catch(e){put('error',e.message+'；以上保留上次状态');}finally{busy=false;}
}
setInterval(tick,15000);document.addEventListener('visibilitychange',()=>{if(!document.hidden)tick();});tick();
})();
</script>'''.replace('IDENTIFIER', identifier)


def homepage_row(viewer, ui, bench, entry):
    esc = ui.esc
    try:
        doc = snapshot(bench, entry)
        status = summary_text(doc)
    except (ValueError, OSError) as error:
        status = '无法读取：'+str(error)
    return (f'<div class="round-row" data-ti-id="{esc(entry["id"])}" data-search-row="{esc(entry["name"].lower())}">'
            f'<div class="name"><h2>{esc(entry["name"])}</h2><div class="secondary" data-ti="summary">{esc(status)}</div>'
            '<div class="error" data-ti="error" role="status"></div></div>'
            f'<a href="/round/{esc(entry["id"])}">查看实时进度 →</a></div>'+live_script(entry))


def round_page(viewer, ui, bench, entry):
    doc = snapshot(bench, entry)
    esc = ui.esc
    content = (f'<section data-ti-id="{esc(entry["id"])}"><h1>{esc(entry["name"])}</h1>'
               f'<p>{len(doc["prs"])} PR × {len(doc["methods"])} 种执行方式 · {doc["expected"]} 个正式目标</p>'
               f'<p data-ti="summary">{esc(summary_text(doc))}</p>'
               '<p class="error" data-ti="error" role="status"></p>'
               f'<p>准备进度（PR）</p><div class="progress-bar"><span data-ti-bar="prepare" style="width:{100*doc["prepared"]/len(doc["prs"]):.2f}%"></span></div>'
               f'<p>正式实验进度（终态目标）</p><div class="progress-bar"><span data-ti-bar="formal" style="width:{100*doc["terminal"]/doc["expected"]:.2f}%"></span></div>'
               f'<p>已启动正式任务：<strong data-ti="starts">{doc["formal_starts"]}/{doc["expected"]}</strong></p>'
               '<p class="muted">每 15 秒更新 · 最近读取：<span data-ti="heartbeat">'+esc(doc['at'])+'</span></p>'
               '<p data-ti="completion">目标封存与最终评分完成后，再分析定位质量。</p>'
               '<p class="pill">准备检查不计入正式任务；终态包括已封存、失败与阻塞。已封存表示执行结束，定位质量由宿主机最终报告评估。</p>')
    rows = []
    for pr in doc['prs']:
        selected = {t['method']: t for t in doc['targets'] if t['pr'] == pr}
        values = [str(pr), f'<span data-ti-preparation="{pr}">{esc(selected[doc['methods'][0]]["preparation"])}</span>']
        values += [f'<span data-ti-target="{pr}:{m}">{esc(target_label(selected[m], doc))}</span>' for m in doc['methods']]
        rows.append(ui.cells(values).replace('<tr>', f'<tr data-search-row="{pr}">', 1))
    content += '<h2>PR 与方法进度</h2>'+ui.search()+ui.table(['PR', '准备检查', *doc['methods']], rows)
    budget = (f'单次输出预算 {doc["max_output_tokens"]:,}（含推理）' if doc['group']=='ds-base'
              else f'每目标 rollout {doc["rollout_per_target"]:,}')
    protocol = (f'{doc["model"]} / {doc["effort"]}；{budget}；'
                f'超时 {doc["timeout_seconds"]} 秒；并发 {doc["max_parallel"]}；零自动重试。')
    if doc['complete'] and doc['group'] in ('R1_pure', 'R2_b2_ti'):
        res_doc = read(Path(entry['run_root']) / 'host-comparison/results-openspec-routed-v1.json')
        if res_doc and doc['group'] in res_doc.get('groups', {}):
            g_res = res_doc['groups'][doc['group']]
            overall = g_res['overall']
            cmp_key = 'R1_pure_vs_historical_pure_openspec' if doc['group'] == 'R1_pure' else 'R2_b2_ti_vs_frozen_b2_openspec'
            cmp_data = res_doc.get('comparisons', {}).get(cmp_key)
            r_rows = [ui.cells([
                '整体（有正例 Macro）',
                f"{overall['completed']}/{overall['tasks']}（正例 {overall['positive_tasks']}）",
                f"{overall['macro']['precision']*100:.2f}%",
                f"{overall['macro']['recall']*100:.2f}%",
                f"{overall['macro']['f1']*100:.2f}%",
            ])]
            if cmp_data:
                r_rows.append(ui.cells([
                    '历史对照基线（Macro）',
                    'Scrapy 原 30 PR',
                    f"{cmp_data['baseline']['precision']*100:.2f}%",
                    f"{cmp_data['baseline']['recall']*100:.2f}%",
                    f"{cmp_data['baseline']['f1']*100:.2f}%",
                ]))
                r_rows.append(ui.cells([
                    '差值（OpenSpec-Routed − 基线）',
                    '百分点',
                    f"{cmp_data['delta']['precision']*100:+.2f}",
                    f"{cmp_data['delta']['recall']*100:+.2f}",
                    f"{cmp_data['delta']['f1']*100:+.2f}",
                ]))
            for subtype, sub_stats in g_res.get('by_completeness_subtype', {}).items():
                r_rows.append(ui.cells([
                    f'分层 · {subtype}',
                    f"{sub_stats['completed']}/{sub_stats['tasks']}（正例 {sub_stats['positive_tasks']}）",
                    f"{sub_stats['macro']['precision']*100:.2f}%",
                    f"{sub_stats['macro']['recall']*100:.2f}%",
                    f"{sub_stats['macro']['f1']*100:.2f}%",
                ]))
            content += '<h2>最终评分与基线对比（宿主机计算）</h2>' + ui.table(['分组 / 维度', '完成 / 样本数', 'Macro P', 'Macro R', 'Macro F1'], r_rows)
    description = ('OpenSpec-Routed v1 · R1_pure（纯仓实验线）：在原 30 PR 纯 base 仓库上启用严格 Pre-PR 同仓 Issue 补齐与 0–10 准备度评分卡，并通过原生 openspec/config.yaml 注入两阶段自适应路由（1A/1B/1C × 2-P1/2-P2/2-T1/2-T2）与开放式 T1–T5 分级证据核查；仅运行 OpenSpec，单线程串行避免容器子网冲突。对照历史纯仓 OpenSpec（round-65f66ff1426e4c7d1f8da662）。' if doc['group']=='R1_pure' else
                   'OpenSpec-Routed v1 · R2_b2_ti（B2 静态 TI 实验线）：在冻结 B2 静态 TI（Scrapy 留出拟合权重）基础上叠加严格 Pre-PR 同仓 Issue 补齐、0–10 准备度评分卡及 OpenSpec 两阶段自适应路由与开放式 T1–T5 分级证据核查；仅运行 OpenSpec，单线程串行。对照冻结 B2 OpenSpec 基线（F1 = 45.43%）。' if doc['group']=='R2_b2_ti' else
                   'ds-base 仅输入原始 PR title/body 与源码 BM25 Top-200（ID、排名、得分、完整测试源码）。'
                   '每 PR 一次直接 DeepSeek API 调用，不提供工具或 SDD，不展开 setup/fixture/helper。'
                   '只接受正常完成且 ID 全部属于候选池的 JSON，空名单有效；失败不重试。' if doc['group']=='ds-base' else
                   'baseline 仅输入PR title/body与完整base文件快照，不提供TI、Git提交元数据、索引评分或SDD流程。'
                   '每PR一个原生Codex会话，最终答复直接提交JSON；每项100000 rollout，无阶段性回收或历史名单回退。' if doc['group']=='baseline' else
                   'B2baseline 每PR一个原生Codex会话，共30项；使用B2的base、静态TI、拟合权重、源码与判断交付接口。'
                   '不调用SDD，不提供首轮名单或动态共享；每项100000 rollout，失败不回退B2。分别与B2三种SDD配对比较。' if doc['group']=='B2baseline' else
                   'B21 复用 B2 全部90项，统一启动 TI-only 二轮复核；共享名单和普通搜索使用 B2 Scrapy 留出拟合权重。'
                   '每项50000 rollout；未提交时沿用有效B2名单，首轮也失败则仍记失败。三种SDD为首轮来源，不重做规格生成。' if doc['group']=='B21' else
                   'B01 复用 B0 全部90项，统一启动 TI-only 二轮复核；共享名单按原 B0 文本评分排序，普通搜索排序不变。'
                   '每项50000 rollout；失败时沿用有效B0名单，首轮也失败则仍记失败。三种SDD为首轮来源，不重做规格生成。' if doc['group']=='B01' else
                   'B2 使用冻结 B 流程，仅替换为 Scrapy 留出拟合权重；拟合和验证只用其余三个仓库。'
                   '保留原分页和短卡片，不使用两层共享扩展；B0/B1 为已完成的历史对照。' if doc['group']=='B2' else
                   'B0/B1 都使用冻结 B 的完整流程和静态 TI；B0 保留原评分权重，B1 使用四仓库校准权重。'
                   '每组 30 PR × 三 SDD，全部重新执行；其余材料、prompt、预算和交付规则相同。' if doc['group'] in ('B0','B1') else
                   'G 使用字段菜单、两层调用树、首轮冻结共享候选池与逐轮快照。预算耗尽回收单独显示，不等同正常收敛。'
                   'E2/F2 为历史参照，准备与容器预检不会启动模型。' if doc['group'] in ('G','G2') else
                   'E2/F2 使用相同静态 TI、B/C 字段加权 BM25 搜索及已有两层共享关系；E2 分页、F2 不分页。'
                   'E2 自动记录第二页展开次数；无需 Agent 提交调查审计。旧 E/F 是历史结果。' if doc['group'] in ('E2','F2') else
                   'E/F 使用相同静态 TI、搜索及已有两层共享关系，E 分页、F 不分页。'
                   'E 自动记录第二页展开次数；无需 Agent 提交调查审计。' if doc['group'] in ('E','F') else
                   'D2 使用修复后的动态 v2 页面与调查流程；底层 TI、覆盖与调用图复用原 base 材料。'
                   'C、D 均为历史结果，本轮仅重跑 D2，不属于同期受控比较。' if doc['group']=='D2' else
                   'D = C 的 TI 加入动态调用图与两层共享信息。C 为历史结果，本轮只运行 D，不能据此认定为同期受控比较。')
    content += '<details class="panel"><summary>实验范围与运行条件</summary><p>'+esc(protocol)+'</p><p>'+esc(description)+'</p></details></section>'
    return ui.page(viewer, entry['name'], [('overview', doc['group']+' 组实时进度', content)]).replace('</body>', live_script(entry)+'</body>', 1)
