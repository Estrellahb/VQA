#!/usr/bin/env python3
"""Freeze an additional-model run from verified legacy inputs; execute with run.py."""
import argparse
import json
import os
from pathlib import Path
import shutil
import run as workflow


def prepare(old_plan, source, media, root, models, routes, rounds=2, workers=1, allow_prefix_reencode=False, start_round=1):
    root, source = Path(root).resolve(), Path(source).resolve()
    if root.exists(): raise ValueError('Extension requires a new directory')
    if not 1 <= start_round <= rounds <= 5 or not 1 <= workers <= 16: raise ValueError('Invalid limits')
    old = workflow.read(old_plan)
    workflow.protocol.validate_plan(old)
    paths = {'video': source/'video.mp4', 'card_path': source/'questions.bilingual.json',
             'audit_path': source/'audit.json', 'english': source/'questions.english.json'}
    for key, field in [('video','video_sha256'),('card_path','card_sha256'),('audit_path','audit_sha256')]:
        if workflow.sha(paths[key]) != old[field]: raise ValueError('Legacy source changed: '+key)
    card, audit = workflow.read(paths['card_path']), workflow.read(paths['audit_path'])
    if workflow.english_card(card) != workflow.read(paths['english']): raise ValueError('English projection differs')
    frozen = old['config']['derived_media']
    if set(media) != set(frozen): raise ValueError('Media set differs')
    for key,item in media.items():
        changed=any(item[k] != frozen[key][k] for k in ('sha256','bytes','boundary_verified'))
        if workflow.sha(item['path']) != item['sha256'] or (changed and not (allow_prefix_reencode and key!='full')):
            raise ValueError('Legacy media differs: '+key)
        if changed:
            meta=workflow.probe(item['path'])
            if min(meta['width'],meta['height'])<720 or meta['audio'] or meta['start']!=0:
                raise ValueError('Reencoded prefix must retain 720p silent timeline')
            import subprocess
            probe=subprocess.run(['ffprobe','-v','error','-select_streams','v:0','-show_entries','frame=best_effort_timestamp_time','-of','csv=p=0',str(item['path'])],capture_output=True,text=True,check=True)
            times=[float(line.split(',')[0]) for line in probe.stdout.splitlines() if line.split(',')[0].strip()]
            if not times or min(times)<0 or max(times)>float(key)+.000001 or max(times)<float(key)-.1:
                raise ValueError('Reencoded prefix frame boundary differs')

    cfg = {**old['config'], 'active_models':models, 'solver_identity_policy':'requested',
           'model_routes':workflow.validate_routes(routes), 'round_limit':rounds,
           'workers':workers, 'start_round':start_round, 'max_requests':len(models)*(rounds-start_round+1)*old['instances_per_round']*2,
           'run_label':'Additional model on frozen legacy demo', 'pilot_scope':'Additional model only; no inherited scores'}
    cfg.pop('identity_checks',None)
    cfg['derived_media']={k:{f:v[f] for f in ('sha256','bytes','boundary_verified')} for k,v in media.items()}
    if allow_prefix_reencode:cfg['media_policy']+='; prefixes explicitly reencoded at original dimensions/fps; no previous scores inherited'
    # Build before writing, so incompatible schema fails without partial output.
    plan = workflow.protocol.build_plan(card,audit,old['video_sha256'],old['card_sha256'],old['audit_sha256'],cfg)
    (root/'source').mkdir(parents=True); (root/'media').mkdir()
    names={'video':'video.mp4','card_path':'questions.bilingual.json','audit_path':'audit.production.json','english':'questions.json'}
    for key,path in paths.items():
        target=root/'source'/names[key]
        if key=='video': os.link(path,target)
        else: shutil.copy2(path,target)
    local_media={}
    for key,item in media.items():
        target=root/'media'/(key+'.mp4'); os.link(item['path'],target)
        local_media[key]={**item,'path':str(target.relative_to(root))}
    result='results/'+card['video_id']
    workflow.save(root/result/'plan.json',plan); workflow.save(root/result/'records.json',{})
    manifest={'version':1,'video_id':card['video_id'],'created_at':workflow.now(),
              'plan_id':plan['plan_id'],'result_dir':result,'media':local_media,
              'english_sha256':workflow.sha(paths['english']),
              'source':{k:'source/'+names[k] for k in paths},
              'legacy_plan':str(Path(old_plan).resolve()),'legacy_plan_sha256':workflow.sha(old_plan),
              'solver_calls_at_two_rounds':len(models)*2*old['instances_per_round'],
              'request_budget_including_judge':cfg['max_requests']}
    workflow.save(root/'run.json',manifest)
    workflow.save(root/'budget.json',dict(requests=0,successful_responses=0,input_tokens=0,output_tokens=0,total_tokens=0))
    return workflow.refresh_status(root,'prepared')

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ('old-plan','source','media-map','run-dir','routes'):p.add_argument('--'+flag,type=Path,required=True)
    p.add_argument('--models',nargs='+',required=True)
    p.add_argument('--rounds',type=int,default=2);p.add_argument('--workers',type=int,default=1)
    p.add_argument('--start-round',type=int,default=1);p.add_argument('--allow-prefix-reencode',action='store_true')
    a=p.parse_args()
    print(json.dumps(prepare(a.old_plan,a.source,workflow.read(a.media_map),a.run_dir,a.models,workflow.read(a.routes),a.rounds,a.workers,a.allow_prefix_reencode,a.start_round),ensure_ascii=False))
