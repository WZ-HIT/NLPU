"""B0 is frozen B byte for byte; B1 changes scoring weights only, offline."""
import ast
import importlib.util
import json
from pathlib import Path
import shutil
from . import first30
from .stage_b_bundle import checked

BASE=Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PARENT=BASE/'stage-c-bc-20261110-v1'
OUTPUT=BASE/'b0-b1-materials-20261120-v1'
CALIBRATION=BASE/'weight-audit-four-repos-20261119-v1/computed-weights.json'
WEIGHTS={'identity':7,'path':4,'owner':2,'dependencies':5,'facts.calls':8,
         'facts.assignments':4,'facts.assertions':4,'facts.conditions':2,'facts.mock':1,'facts.parameters':2}

def weighted_source(source):
    """Keep snippet priority on B's original weights; only relevance weights change."""
    tree=ast.parse(source)
    assignment=next(n for n in tree.body if isinstance(n,ast.Assign) and
                    any(isinstance(t,ast.Name) and t.id=='WEIGHTS' for t in n.targets))
    original=ast.literal_eval(assignment.value)
    new={**original,**WEIGHTS}
    lines=source.splitlines(keepends=True)
    before=''.join(lines[:assignment.lineno-1]);after=''.join(lines[assignment.end_lineno:])
    result=before+'WEIGHTS = '+repr(new)+'\nPREVIEW_WEIGHTS = '+repr(original)+'\n'+after
    marker="-WEIGHTS.get(h[0]['field'], 1)"
    assert result.count(marker)==1
    result=result.replace(marker,"-PREVIEW_WEIGHTS.get(h[0]['field'], 1)")
    return result,original,new

def publish(output=OUTPUT):
    output=Path(output)
    if output.exists():raise ValueError('Use fresh B0/B1 materials')
    assert json.loads(CALIBRATION.read_text())['primary_pr_macro']==WEIGHTS
    plan=json.loads((PARENT/'plan.json').read_text())
    bases=sorted({r['base_sha'] for r in plan['targets'] if r['group']=='B'})
    assert len(bases)==22
    records={}
    for base in bases:
        source=PARENT/'execution-root/experiment-artifacts/matched/B'/base
        manifest=checked(source);assert manifest['material_group']=='B'
        assert manifest['representation_format']=='matched-intention-v1'
        pair={}
        for group in ['B0','B1']:
            target=output/'materials'/group/base
            shutil.copytree(source,target)
            if group=='B1':
                text,original,new=weighted_source((target/'search_view.py').read_text())
                (target/'search_view.py').write_text(text)
                contract=json.loads((target/'field-contract.json').read_text())
                assert contract['weights']==original
                contract.update(weights=new,preview_weights=original)
                (target/'field-contract.json').write_text(json.dumps(contract,ensure_ascii=False,indent=2)+'\n')
                updated={**manifest,'search_weight_version':'four-repo-pr-macro-weights-v1'}
                updated['files']={**manifest['files'],**{n:first30.sha(target/n) for n in ['search_view.py','field-contract.json']}}
                (target/'manifest.json').write_text(json.dumps(updated,ensure_ascii=False,indent=2)+'\n')
            checked(target)
            for name,digest in manifest['files'].items():
                if group=='B0' or name not in {'search_view.py','field-contract.json'}:
                    assert first30.sha(target/name)==digest
            if group=='B0':assert first30.sha(target/'manifest.json')==first30.sha(source/'manifest.json')
            pair[group]={'sha256':first30.sha(target/'manifest.json'),'tests':manifest['test_count'],
                         'parent_sha256':first30.sha(source/'manifest.json')}
        records[base]=pair
        print(json.dumps({'materials_done':len(records),'expected':22,'models_called':0}),flush=True)
    report={'status':'PASS','base_count':22,'groups':['B0','B1'],'artifacts':records,
            'B0_byte_identical_to_B':True,'B1_changed_files':['search_view.py','field-contract.json','manifest.json'],
            'B1_scoring_weights':WEIGHTS,'snippet_priority_unchanged':True,'models_called':0,
            'calibration_sha256':first30.sha(CALIBRATION)}
    (output/'acceptance.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n')
    return report

if __name__=='__main__':publish()
