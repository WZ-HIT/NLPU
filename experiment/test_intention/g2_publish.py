"""Publish G2 by changing only G's reader page default and matching guide text."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
from .static_ti_bundle import validate, sha, read_bytes
from .static_call_graph import write_json

BASE=Path('/data2/wangzuohit/NLPU-experiments/test-intention')
PARENT=BASE/'g-materials-20261119-v4'
OUTPUT=BASE/'g2-materials-20261120-v1'

def publish(output=OUTPUT):
    output=Path(output)
    if output.exists():raise ValueError('Use a fresh G2 publication')
    release=json.loads(read_bytes(PARENT/'acceptance.json'))
    assert release['status']=='PASS' and release['base_count']==22
    reader=Path(__file__).with_name('g2_reader.py')
    expected=Path(__file__).with_name('g_reader.py').read_text().replace(
        "(100 if args.command=='search' else 20)","(20 if args.command=='search' else 20)")
    assert reader.read_text()==expected,'G2 reader must differ only in default size'
    records={}
    for base,entry in release['artifacts'].items():
        source=PARENT/'materials'/base
        assert sha(source/'manifest.json')==entry['sha256']
        parent=validate(source)
        destination=output/'materials'/base
        shutil.copytree(source,destination)
        shutil.copyfile(reader,destination/'read.py')
        guide=(destination/'README.md').read_text()
        assert guide.count('Search defaults to 100 compact results')==1
        (destination/'README.md').write_text(guide.replace('Search defaults to 100 compact results','Search defaults to 20 compact results'))
        manifest={**parent,'material_group':'G2','search_default':20,
                  'g_parent_manifest_sha256':entry['sha256']}
        manifest['search_contract']={**parent['search_contract'],
            'result_navigation':'offset/limit; default 20; compact snippet <=120 characters'}
        manifest['files']={p.name:sha(p) for p in destination.iterdir() if p.name!='manifest.json'}
        write_json(destination/'manifest.json',manifest)
        validate(destination)
        unchanged=[]
        for name,digest in parent['files'].items():
            if name not in {'read.py','README.md'}:
                assert sha(destination/name)==digest
                unchanged.append(name)
        def search(*extra):
            result=subprocess.run([sys.executable,'-B',str(destination/'read.py'),'search',
                '--query','test','--search-field','identity',*extra],capture_output=True,text=True,check=True)
            return json.loads(result.stdout)
        first=search();explicit=search('--limit','100');second=search('--offset','20')
        assert len(first['items'])==min(20,first['total'])
        assert first['items']==explicit['items'][:20]
        assert first['total']==explicit['total']==second['total']
        assert second['items']==explicit['items'][20:40]
        assert first['next_offset']==(20 if first['total']>20 else None)
        records[base]={'sha256':sha(destination/'manifest.json'),'test_count':manifest['test_count'],
            'status':'PASS','unchanged_files':unchanged,'default_results':len(first['items']),
            'explicit_100_results':len(explicit['items']),'total_results':first['total']}
        print(json.dumps({'group':'G2','materials_done':len(records),'materials_expected':22,'base':base}),flush=True)
    write_json(output/'acceptance.json',{'status':'PASS','group':'G2','base_count':22,
        'test_count':sum(x['test_count'] for x in records.values()),'search_default':20,
        'parent':str(PARENT),'parent_acceptance_sha256':sha(PARENT/'acceptance.json'),
        'only_reader_and_guide_changed':True,'models_called':0,'tests_executed':0,'artifacts':records})
    return records

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,default=OUTPUT)
    publish(p.parse_args().output)
