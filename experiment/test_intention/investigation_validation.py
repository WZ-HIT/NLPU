"""Freeze a prospective contemporaneous C-v2/D-v2 plan; never launch a provider."""
import argparse
import json
from pathlib import Path
import random
import sys

from .stage_b_bundle import write
from .search_view import sha


def prepare(run, replay, output, project=None):
    project = project or Path(__file__).resolve().parents[2]
    if output.exists():
        raise ValueError('Refusing overwrite')
    page_seal = json.loads((replay/'page-seal.json').read_text())
    if any(sha(replay/p)!=h for p,h in page_seal['files'].items()):
        raise ValueError('Replay seal changed')
    visibility = json.loads((replay/'visibility.json').read_text())
    materials = json.loads((replay/'materials.json').read_text())
    refs = {}
    for row in materials:
        path = Path(row['path'])
        if sha(path) != row['sha256']:
            raise ValueError('V2 material changed')
        refs.setdefault(row['group'], {})[row['base_sha']] = {'path': str(path), 'sha256': row['sha256']}
    if set(refs) != {'C','D'} or set(refs['C']) != set(refs['D']):
        raise ValueError('Paired material scope differs')
    old = json.loads((run/'plan.json').read_text())
    blocks = sorted(old['targets'], key=lambda r:(r['task_id'],r['method']))
    if len({(r['task_id'],r['method']) for r in blocks}) != len(blocks):
        raise ValueError('Duplicate task/method block')
    rng = random.Random(20261116)
    rng.shuffle(blocks); schedule=[]
    for block, row in enumerate(blocks):
        order=['C','D']; rng.shuffle(order)
        for group in order:
            schedule.append({'order':len(schedule)+1,'paired_block':block,'group':group,
                             **{k:row[k] for k in ('task_id','base_sha','method','pr')},'repeat':1})
    output.mkdir(parents=True)
    sys.path.insert(0,str(project/'sdd-bench/scrapy-sdd'))
    from batch.stages import detect_prompt, matched_material_prompt
    prompts={}
    for group in ('C','D'):
        for method in old.get('methods', ['openspec','speckit','cc-sdd']):
            path=output/f'prompt-{group}-{method}.txt'
            path.write_text(detect_prompt(method,'testcase-v1')+matched_material_prompt(group,2))
            prompts[path.name]=sha(path)
    runtime = project/'sdd-bench/scrapy-sdd/batch'
    files=[Path(__file__),runtime/'stages.py',runtime/'public_detect/contract.py',
           runtime/'public_detect/investigation.py',runtime/'public_detect/decisions.py',
           runtime/'public_detect/judgment.py']
    plan={'version':'investigation-v2-paired-validation-v1',
        'status':'OFFLINE_PLAN_ONLY_NOT_STARTED','groups':['C','D'],
        'targets':schedule,'target_count':len(schedule),'independent_prs':len({r['pr'] for r in schedule}),
        'bases':len(refs['C']),'materials':refs,'prompt_files':prompts,
        'source_files':{str(p):sha(p) for p in files},
        'reference_plan':{'path':str(run/'plan.json'),'sha256':sha(run/'plan.json')},
        'replay':{'path':str(replay/'visibility.json'),'sha256':sha(replay/'visibility.json')},
        'settings':{k:old[k] for k in ('model','effort','rollout_per_target','timeout_seconds','formal_attempts','max_parallel')},
        'schedule_seed':20261116,'reused_predictions':0,'new_model_calls':0,
        'controlled_input':'Task title/body plus base-derived C/D bundles only. No host context, '
                           'labels, frozen candidates, replay pages or missed-neighbor lists.',
        'contrast':'C-v2 and D-v2 share task classification, static scope enumeration, judgment, '
                   'runtime, output protocol and audit tooling. D adds compact dynamic views and '
                   'query-or-skip/shared-neighbor audit obligations. This estimates their combined '
                   'effect, not call-graph representation alone.',
        'analysis':{'primary':['macro testcase recall','macro testcase precision','macro testcase F1'],
                    'secondary':['micro TP/FP/FN','Hit@k when applicable','positive/no-positive scope',
                                 'failure and budget exhaustion','query/skip reasons','page continuation',
                                 'neighbor checked/deferred','new TP linked to actually exposed neighbors',
                                 'complete/partial/missing token usage and cached-input subset'],
                    'pairing':'paired PR bootstrap, retaining all 3 SDDs per resampled PR; include failures',
                    'tokens':'provider input/output/cache separately; no zero-filling; '
                             'report tool bytes/audit overhead and jointly complete subset'},
        'limits':['These 30 PRs informed development; label results development replication, not held-out validation.',
                  'A separate held-out PR scope requires its own base-derived matched materials and frozen scope.',
                  'Existing historically generated C semantics are reused in both groups; no prediction reuse.'],
        'before_launch':['Freeze an isolated execution root with these reviewed sources/prompts/materials.',
                         'Verify source hashes, paired input identities, public helper availability and budgets.',
                         'Run offline/container acceptance without models and bind runtime/provider versions.',
                         'Check experiment-specific launch authorization; do not infer it from this planning command.']}
    write(output/'plan.json',plan)
    write(output/'seal.json',{'files':{p.name:sha(p) for p in output.iterdir() if p.is_file()},
                              'new_model_calls':0,'status':plan['status']})
    return {'plan':str(output/'plan.json'),'targets':len(schedule),'new_model_calls':0,'status':plan['status']}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run',type=Path,required=True)
    parser.add_argument('--replay',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    print(json.dumps(prepare(args.run,args.replay,args.output)))


if __name__=='__main__':main()
