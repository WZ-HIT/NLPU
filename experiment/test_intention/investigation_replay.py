"""Host-only two-phase replay: seal gold-free pages, then score visibility.

Does not run tests/models, change predictions, or publish inputs to an Agent.
Input cohort A: recorded shared/trace calls. B: all frozen D final candidates,
including incorrect ones, each used once as a seed, never gold-selected seeds.
"""
import argparse
from collections import defaultdict
import importlib.util
import json
from pathlib import Path
import statistics
import sys

from . import dynamic_view, dynamic_view_v2, investigation_bundle, reader
from .stage_b_bundle import write
from .search_view import sha


def option(args, name, default):
    return args[args.index(name)+1] if name in args else default


def ids(page):
    return {r['id'] for r in page['items'] if r.get('id') and
            ('shared_functions' in r or r.get('relation') == 'shared_production_within_depth_2')}


def byte_count(page):
    return len(reader.encoded(page).encode())


def build(run, output, c_materials):
    if output.exists():
        raise ValueError('Use a new replay directory')
    output.mkdir(parents=True)
    plan_path = run/'plan.json'; result_path = run/'host-comparison/results-D.json'
    observations_path = run/'analysis/ti-dynamic-usage-20261116-v1/observations.json'
    completion = json.loads((run/'completion.json').read_text())
    if completion['status'] != 'COMPLETE' or sha(result_path) != completion['results_sha256']:
        raise ValueError('Frozen result seal mismatch')
    plan = json.loads(plan_path.read_text())
    task_bases = {r['task_id']: r['base_sha'] for r in plan['targets']}
    config_path = run/'execution-root'/plan['configs']['D']
    config = json.loads(config_path.read_text())
    results = json.loads(result_path.read_text())
    # Do not access gold/status/TP/FN fields; frozen predictions define seeds regardless of correctness.
    frozen = [{'task_id': r['task_id'], 'method': r['method'],
               'seeds': sorted(set(r['prediction']['testcases'])) if r['state']=='DETECT_SEALED' else []}
              for r in results['rows']]
    write(output/'cohort.json', {'recorded_source': str(observations_path),
        'recorded_source_sha256': sha(observations_path), 'final_candidate_seeds': frozen,
        'rule': 'All frozen D selected identities, no correctness filter. One page per seed. '
                'Recorded calls retain their limits. A 25-unit sensitivity page is separate.',
        'default_limit': 8, 'max_bytes': 6000, 'sensitivity_limit': 25})
    published = []; roots = {}
    for base in sorted(set(task_bases.values())):
        ref = config['test_intention']['artifacts'][base]
        source = run/'execution-root'/ref['path']
        if sha(source) != ref['sha256']:
            raise ValueError('Original D material changed')
        for group, parent in [('C', c_materials/base), ('D', source.parent)]:
            result = investigation_bundle.export(parent, output/'materials'/group/base)
            if group == 'C':
                dm = json.loads(source.read_text())
                if sha(parent/'manifest.json') != dm['c_parent_manifest_sha256']:
                    raise ValueError('C is not the frozen parent of D')
            published.append(result)
        roots[base] = source.parent
        write(output/'progress.json', {'phase': 'publish', 'bases': len(roots), 'total_bases': len(set(task_bases.values()))})
        print(json.dumps({'phase':'publish','bases':len(roots),'of':len(set(task_bases.values()))}),flush=True)
    observations = json.loads(observations_path.read_text())
    pages = []; cache = {}; connections = {}
    def material(base):
        if base not in connections:
            root = roots[base]
            connections[base] = (dynamic_view.connect(root), reader.connect(root))
        return connections[base]
    def shared(base, seed):
        key = base, seed
        if key not in cache:
            db, evidence = material(base)
            compact = dynamic_view_v2.shared_rows(db, evidence, seed)
            cache[key] = compact
        return cache[key]
    for q in observations:
        if q['op'] not in ('shared', 'trace') or not q.get('page') or q.get('exit_code') != 0 or not q.get('id'):
            continue
        base = task_bases[q['task_id']]; db, evidence = material(base)
        offset = int(q['offset']); limit = int(option(q['args'],'--limit',8))
        budget = int(option(q['args'],'--max-bytes',6000))
        if q['op'] == 'shared':
            rows = (dynamic_view_v2.shared_rows(db,evidence,q['id'],q['with'])
                    if q['with'] else shared(base,q['id']))
        else:
            rows = dynamic_view_v2.trace_rows(roots[base],db,q['id'],int(q['depth']),option(q['args'],'--instance',None))
        page = reader.page(rows,offset,limit,budget)
        pages.append({'cohort':'recorded','task_id':q['task_id'],'method':q['method'],'base_sha':base,
                      'command':q['op'],'seed':q['id'],'pair':q['with'],'line':q['line'],
                      'old':q['page'],'new':page,
                      'new_25': reader.page(rows,offset,25,budget) if q['op']=='shared' and not q['with'] else None})
    for number, entry in enumerate(frozen,1):
        base = task_bases[entry['task_id']]; db, evidence = material(base)
        for seed in entry['seeds']:
            if not db.execute('SELECT 1 FROM methods WHERE id=?',(seed,)).fetchone():
                continue
            compact = shared(base,seed)
            # First-page old rows can be reconstructed exactly from a bounded prefix:
            # fragments are local to a row, and no first page can consume >25 rows.
            # total_units is not compared in this cost-only synthetic old-page cohort.
            if dynamic_view.metadata(db,seed)['provided']:
                old_rows = []
                for n in compact[:25]:
                    target=n['id']; goal=evidence.execute('SELECT intention FROM tests WHERE id=?',(target,)).fetchone()
                    goal=(json.loads(goal[0]) or {}).get('summary')
                    witnesses=dynamic_view.witness_rows(db,seed,target)
                    old_rows.append({'id':target,'relation':'shared_production_within_depth_2',
                        'source_status':'complete','target_status':'complete','goal_preview':goal[:120] if goal else None,
                        'goal_more':bool(goal and len(goal)>120),'goal_read':'detail '+target+' --field summary' if goal else None,
                        'shared_function_count':n['shared_functions'],'lowest_covering_test_count':n['rarest_function_test_count'],
                        'witness':witnesses[0],'additional_witnesses':n['shared_functions']-1,
                        'witnesses_read':'shared '+seed+' --with '+target,'ti_read':'show '+target,'source_read':'source '+target,
                        'basis':'Observed shared production call; update necessity requires task and assertion evidence'})
            else:
                old_rows=compact
            old=reader.page(old_rows)
            # Synthetic prefix has different footer counts; reading cost includes that small footer.
            pages.append({'cohort':'frozen_candidates','task_id':entry['task_id'],'method':entry['method'],
                          'base_sha':base,'command':'shared','seed':seed,'pair':None,
                          'old':old,'new':reader.page(compact),'new_25':reader.page(compact,limit=25),
                          'old_footer_scope':'bounded prefix; visible rows exact, total_units is NOT full neighbor count'})
        write(output/'progress.json',{'phase':'replay','tasks':number,'total_tasks':len(frozen),'pages':len(pages)})
        if number%10==0:print(json.dumps({'phase':'replay','tasks':number,'of':len(frozen),'pages':len(pages)}),flush=True)
    for db, evidence in connections.values():
        db.close();evidence.close()
    write(output/'pages.json',pages);write(output/'materials.json',published)
    # Freeze exactly what the builder could expose before opening the separate gold file.
    files = ['cohort.json','pages.json','materials.json']
    write(output/'page-seal.json', {'version':'investigation-replay-v2','phase':'GOLD_FREE_PAGES_SEALED',
        'files':{p:sha(output/p) for p in files},
        'sources':{str(p):sha(p) for p in (plan_path,config_path,result_path,observations_path)},
        'code':{str(p):sha(p) for p in [Path(__file__),Path(dynamic_view_v2.__file__),
                 Path(investigation_bundle.__file__),Path(__file__).with_name('investigation_reader.py'),
                 investigation_bundle.PUBLIC/'investigation.py']},
        'new_model_calls':0,'new_test_executions':0})
    return len(pages)


def score(run, output):
    seal = json.loads((output/'page-seal.json').read_text())
    if any(sha(output/p)!=h for p,h in seal['files'].items()):
        raise ValueError('Replay page seal changed')
    metrics_path=run/'host-comparison/metrics-D.json'
    metrics=json.loads(metrics_path.read_text())
    gold={tid:set(t['labels']['testcases']) for tid,t in metrics['tasks'].items()}
    predicted={(r['task_id'],r['method']):set(r['prediction']['testcases'])
               for r in metrics['rows'] if r['state']=='DETECT_SEALED'}
    pages=json.loads((output/'pages.json').read_text());summary={};scored=[]
    for cohort in ('recorded','frozen_candidates'):
        selected=[r for r in pages if r['cohort']==cohort and r['command']=='shared' and not r['pair']]
        result={'queries':len(selected)}
        for version in ('old','new','new_25'):
            exposures=set();sizes=[];shown=[];pair_gold=0;new_missed=set()
            for row in selected:
                key=row['task_id'],row['method'];visible=ids(row[version])
                sizes.append(byte_count(row[version]));shown.append(len(visible));pair_gold+=len(visible&gold[key[0]])
                exposures.update((*key,i) for i in visible)
                new_missed.update((*key,i) for i in visible & (gold[key[0]]-predicted.get(key,set())))
            correct={x for x in exposures if x[2] in gold[x[0]]}
            result[version]={'neighbor_exposures':sum(shown),'unique_task_method_neighbors':len(exposures),
                'correct_exposures':pair_gold,'unique_correct':len(correct),'unique_current_missed_correct':len(new_missed),
                'total_page_bytes':sum(sizes),'median_page_bytes':statistics.median(sizes) if sizes else 0,
                'median_neighbors_per_page':statistics.median(shown) if shown else 0,
                'correct_neighbor_yield':len(correct)/len(exposures) if exposures else None}
        old_set={(r['task_id'],r['method'],i) for r in selected for i in ids(r['old'])}
        new_set={(r['task_id'],r['method'],i) for r in selected for i in ids(r['new'])}
        result['newly_visible_correct']=[list(x) for x in sorted(new_set-old_set) if x[2] in gold[x[0]]]
        result['newly_visible_correct_currently_missed']=[x for x in result['newly_visible_correct']
                                                       if x[2] not in predicted.get(tuple(x[:2]),set())]
        summary[cohort]=result
    traces=[r for r in pages if r['cohort']=='recorded' and r['command']=='trace']
    summary['trace']={'queries':len(traces),**{v:{'pages_with_direct_edges':sum(any('caller' in i for i in r[v]['items']) for r in traces),
        'total_page_bytes':sum(byte_count(r[v]) for r in traces),
        'pages_with_key_paths':sum(any('key_path' in i for i in r[v]['items']) for r in traces)} for v in ('old','new')}}
    summary.update(new_model_calls=0,new_test_executions=0,metrics_sha256=sha(metrics_path),
        interpretation='Visibility and reading bytes only. Not prediction recall/precision or model tokens. '
        'Frozen candidate seeds include false positives. No newly visible neighbor is auto-selected. '
        'This development cohort has already informed the design; not a held-out efficacy test.')
    write(output/'visibility.json',summary)
    text='# V2 离线回放\n\n仅重放封存查询与 D 最终候选；未调用模型、未执行项目测试、未修改预测。先封存无 gold 页面，再加载宿主标签统计可见性。\n\n'
    text+='| 回放范围 | 页面 | 唯一邻居 | 其中正确 | 当前仍漏报的正确邻居 | 页面总字节 |\n|---|---|---:|---:|---:|---:|\n'
    for cohort,label in [('recorded','原始查询'),('frozen_candidates','全部封存候选作为种子')]:
        for version,title in [('old','旧首屏'),('new','v2首屏8条'),('new_25','v2显式25条')]:
            r=summary[cohort][version]
            text+=f"| {label}（{summary[cohort]['queries']}页） | {title} | {r['unique_task_method_neighbors']} | {r['unique_correct']} | {r['unique_current_missed_correct']} | {r['total_page_bytes']} |\n"
    text+='\n候选种子组的旧首屏按前25条原记录重建，内容与字节预算相同；页尾 total_units 仅为该前缀的单位数，不能用于全图邻居数统计。它带来的少数字节差异不改变可见行。原始查询组使用日志中的真实完整返回页。\n\n'
    text+=f"trace {len(traces)} 次原始查询：首屏包含调用边从 {summary['trace']['old']['pages_with_direct_edges']} 次变为 {summary['trace']['new']['pages_with_direct_edges']} 次；总阅读字节从 {summary['trace']['old']['total_page_bytes']} 变为 {summary['trace']['new']['total_page_bytes']}。\n\n"
    text+='原始 shared 查询中，默认 v2 新增可见的正确邻居：\n\n'
    for x in summary['recorded']['newly_visible_correct']:
        text+='- '+' / '.join(x)+'\n'
    text+='\n这些数值描述页面能展示什么，不代表模型已经找回，也不代表 Precision/Recall 提升。25条是显式扩大页面的敏感性分析，阅读/核查成本另计。完整路径按需 --with 展开，不在首屏字节中；调查记录和后续源码阅读也不计入此表。新方案用这些开发任务设计，正式验证必须使用同期 C/D，并单独报告留出任务。\n'
    (output/'REPORT.md').write_text(text)
    print(json.dumps(summary,ensure_ascii=False),flush=True)
    return summary


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['build','score','all'])
    parser.add_argument('--run',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--c-materials',type=Path)
    args=parser.parse_args()
    if args.command in ('build','all'):
        if args.c_materials is None:parser.error('--c-materials is required for build')
        build(args.run,args.output,args.c_materials)
    if args.command in ('score','all'):score(args.run,args.output)


if __name__=='__main__':main()
