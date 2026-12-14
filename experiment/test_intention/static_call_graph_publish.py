"""Build and verify static call bundles for the unique bases in a frozen plan.

Offline only: no test execution, model requests, or experiment dispatch.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from .static_call_graph import build, encoded, read_bytes, sha, write_json
from .static_call_graph_verify import verify


def now():
    return datetime.now(ZoneInfo('Asia/Shanghai')).isoformat()


def atomic_json(path, value):
    temporary = path.with_name('.'+path.name+'.tmp')
    write_json(temporary,value)
    os.replace(temporary,path)


def publish(plan_path, baseline_root, material_root, output):
    plan_path, baseline_root = Path(plan_path).resolve(), Path(baseline_root).resolve()
    material_root, output = Path(material_root).resolve(), Path(output).resolve()
    if output.exists():
        raise ValueError('Use a fresh publication directory')
    plan = json.loads(read_bytes(plan_path))
    bases = defaultdict(set)
    pr_bases = defaultdict(set)
    for target in plan['targets']:
        bases[target['base_sha']].add(target['pr'])
        pr_bases[target['pr']].add(target['base_sha'])
    if any(len(values) != 1 for values in pr_bases.values()):
        raise ValueError('One PR has multiple base identities')
    if set(pr_bases) != set(plan['prs']):
        raise ValueError('Plan PR inventory mismatch')
    output.mkdir(parents=True)
    scope = {'version':'static-call-publication-v1','created_at':now(),
             'plan':str(plan_path),'plan_sha256':sha(plan_path),
             'base_count':len(bases),'pr_count':len(pr_bases),
             'builder_sha256':sha(Path(__file__).with_name('static_call_graph.py')),
             'verifier_sha256':sha(Path(__file__).with_name('static_call_graph_verify.py')),
             'publisher_sha256':sha(Path(__file__)), 'bases':[],
             'models_called':0,'target_tests_executed':0}
    for base, prs in sorted(bases.items()):
        baseline = baseline_root/base
        material = material_root/base/'paged'
        manifest = json.loads(read_bytes(material/'manifest.json'))
        scope['bases'].append({'base_sha':base,'prs':sorted(prs),
                              'repository':str(baseline/'repository'),
                              'baseline_lock':str(baseline/'baseline-lock.json'),
                              'baseline_lock_sha256':sha(baseline/'baseline-lock.json'),
                              'material_manifest':str(material/'manifest.json'),
                              'material_manifest_sha256':sha(material/'manifest.json'),
                              'test_count':manifest['test_count'],
                              'ti_sha256':manifest['files']['.ti.sqlite3'],
                              'shared_sha256':manifest['files'].get('.dynamic.sqlite3')})
    write_json(output/'scope.json',scope)
    progress = {'status':'BUILDING','started_at':now(),'updated_at':now(),
                'base_count':len(bases),'completed':0,'current_base':None,'results':[]}
    atomic_json(output/'progress.json',progress)
    try:
        for row in scope['bases']:
            base = row['base_sha']
            progress.update(current_base=base,updated_at=now())
            atomic_json(output/'progress.json',progress)
            print(json.dumps({'event':'building','base':base,'completed':progress['completed'],
                              'total':len(bases)},ensure_ascii=False),flush=True)
            manifest = build(row['repository'],base,output/base,row['material_manifest'],row['baseline_lock'])
            verification = verify(output/base,row['repository'])
            material = Path(row['material_manifest']).parent
            for path,expected in [(material/'manifest.json',row['material_manifest_sha256']),
                                  (material/'.ti.sqlite3',row['ti_sha256']),
                                  (Path(row['baseline_lock']),row['baseline_lock_sha256'])]:
                if sha(path) != expected:
                    raise ValueError('Frozen input changed: '+str(path))
            if row['shared_sha256'] and sha(material/'.dynamic.sqlite3') != row['shared_sha256']:
                raise ValueError('Shared data changed')
            if manifest['builder_sha256'] != scope['builder_sha256']:
                raise ValueError('Builder changed during publication')
            verification['prs'] = row['prs']
            verification['summary'] = manifest['summary']
            write_json(output/base/'verification.json',verification)
            progress['results'].append(verification)
            progress.update(completed=len(progress['results']),updated_at=now())
            atomic_json(output/'progress.json',progress)
            print(json.dumps({'event':'verified','base':base,'completed':progress['completed'],
                              'total':len(bases),'tests':manifest['test_count']},ensure_ascii=False),flush=True)
        for name,key in [('static_call_graph.py','builder_sha256'),
                         ('static_call_graph_verify.py','verifier_sha256'),
                         ('static_call_graph_publish.py','publisher_sha256')]:
            if sha(Path(__file__).with_name(name)) != scope[key]:
                raise ValueError('Code changed during publication')
        totals = Counter()
        root_statuses = Counter()
        depth2_statuses = Counter()
        all_statuses = Counter()
        source_totals = Counter()
        for row in progress['results']:
            totals.update(row['metrics'])
            root_statuses.update(row['root_call_statuses'])
            depth2_statuses.update(row['depth2_call_statuses'])
            all_statuses.update(row['summary']['call_statuses'])
            for key in ['functions','call_sites','candidate_edges','source_files']:
                source_totals[key] += row['summary'][key]
        result = {'status':'VERIFIED','completed_at':now(),'base_count':len(bases),
                  'pr_count':len(pr_bases),'totals':dict(totals),
                  'source_totals':dict(source_totals),'all_call_statuses':dict(all_statuses),
                  'root_call_statuses':dict(root_statuses),'depth2_call_statuses':dict(depth2_statuses),
                  'scope_sha256':sha(output/'scope.json'), 'models_called':0,'target_tests_executed':0,
                  'counting_unit':'base x source test definition; repeated bases across PRs counted once',
                  'bundles':[{k:r[k] for k in ['base_sha','bundle_manifest_sha256','metrics']} for r in progress['results']]}
        write_json(output/'verification.json',result)
        report(output,scope,result,progress['results'])
        progress.update(status='VERIFIED',current_base=None,updated_at=now())
        atomic_json(output/'progress.json',progress)
        return result
    except BaseException as error:
        progress.update(status='FAILED',updated_at=now(),error=type(error).__name__+': '+str(error))
        atomic_json(output/'progress.json',progress)
        raise


def report(output,scope,result,rows):
    totals = result['totals']
    text = [
        '# G 第一步：静态两层调用数据', '',
        f"完成时间：{result['completed_at']}。全部 {result['base_count']} 个 base 校验通过，对应 {result['pr_count']} 个 PR。", '',
        f"共保存 {totals['tests']:,} 个 base×测试定义的两层树。相同 base 在多个 PR 中只构建一次；跨 base 的相同测试分别计数。", '',
        '这是源码中显式调用的候选结构，不能当作测试实际运行的覆盖函数集合。目标不确定时保留调用点和原因，不伪造确定调用。', '',
        '|指标|数量|占全部测试|', '|---|---:|---:|']
    labels = {'with_root_calls':'主体含显式调用','without_root_calls':'主体不含显式调用',
              'with_internal_candidates':'两层内含仓库内候选函数',
              'with_resolved_internal_first_layer':'第一层有唯一词法目标',
              'with_second_layer_calls':'可继续展开并展示第二层调用',
              'with_uncertain_root_calls':'第一层含未知或多个候选调用'}
    for key,label in labels.items():
        value = totals.get(key,0)
        text.append(f"|{label}|{value:,}|{value/totals['tests']:.2%}|")
    text += ['', '这些指标可以重叠。唯一词法目标也不代表实际运行必然调用该函数。', '',
             '|base|关联 PR|测试数|有第二层调用|语法调用点校验数|', '|---|---|---:|---:|---:|']
    for row in rows:
        text.append(f"|{row['base_sha'][:12]}|{', '.join(map(str,row['prs']))}|{row['metrics']['tests']}|{row['metrics'].get('with_second_layer_calls',0)}|{row['syntax_call_sites_checked']}|")
    text += ['', '## 保存内容', '',
             '- `scope.json`：PR/base 范围、冻结输入路径和哈希。',
             '- `progress.json`、`verification.json`：逐 base 进度与完整校验结果。',
             '- `<base>/functions.jsonl`、`calls.jsonl`：函数节点和调用点，包含位置、目标、状态及未知原因。',
             '- `<base>/calls.sqlite3`：按函数/调用点检索及按测试读取的偏移索引。',
             '- `<base>/test_trees.jsonl`：每个测试的显式两层树。',
             '- `<base>/manifest.json`、`summary.json`、`verification.json`：源码/产物哈希、统计和校验。', '',
             '## 阅读规则', '',
             '测试根为第 0 层，每条显式直接调用边消耗一层；测试 helper 不跳层。`resolved` 为一个仓库内词法候选，`ambiguous` 为多个候选或存在分派不确定性，`external` 为外部符号，`unresolved` 为无法定位的调用。只有唯一且明确的内部目标继续展开。', '',
             '`depth_limit` 表示目标仍有调用但已到第二层；`leaf` 表示该目标主体没有显式调用；`uncertain_target` 表示无法确定后续路径；`cycle_reference` 表示循环引用。生成器表达式的延迟调用单独标记，不加入直接可达函数集合。', '',
             '未建模跨函数参数/返回值传播、实例初始化后的属性类型、运行时猴子补丁及第三方库源码；复杂 MRO、装饰器和工厂会使树不完整。构造函数调用单独标记。fixture/setup/teardown 的隐式执行不算作测试主体的直接调用。', '',
             '## 校验与边界', '',
             '逐文件核对 base 锁和冻结 TI 源码哈希，逐测试核对身份；独立 AST 遍历复核每个函数的显式调用位置；核对 JSONL/SQLite/边/树的内容、深度和截断状态。TI 与既有 shared 数据的内容哈希在构建前后保持一致。', '',
             '没有导入目标项目、运行目标测试或调用模型。现有两层 shared 继续使用已有动态数据，此次静态树不改变它的定义。menu、迭代工具和正式 G 模型实验属于后续步骤。', '']
    (output/'README.md').write_text('\n'.join(text),encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,required=True)
    parser.add_argument('--baseline-root',type=Path,required=True)
    parser.add_argument('--material-root',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args = parser.parse_args()
    result = publish(args.plan,args.baseline_root,args.material_root,args.output)
    print(json.dumps({'event':'completed','output':str(args.output),
                      'status':result['status'],'totals':result['totals']},ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
