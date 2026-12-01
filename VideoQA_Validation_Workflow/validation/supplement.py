#!/usr/bin/env python3
"""Package a completed additional-model run for review, without claiming formal acceptance."""
import argparse,json,re,shutil,zipfile,csv,tempfile
from types import SimpleNamespace
from pathlib import Path
import run as workflow
import deliver

def pack(run_dir,case_dir,output,history=None,panel=None,additional_runs=()):
 run_dir=Path(run_dir).resolve();output=Path(output).resolve()
 if output.exists():raise ValueError('Output exists; do not overwrite a delivered package')
 with workflow.run_lock(run_dir):
  manifest,bundle=workflow.load_run(run_dir);ctx=deliver.context(run_dir)
  cfg=ctx.plan['config'];calls=[c for c in ctx.plan['calls'] if c['model'] in cfg['active_models'] and cfg.get('start_round',1)<=c['round']<=cfg['round_limit']]
  if any(not (ctx.records.get(c['call_id'],{}).get('status')=='ok' and ctx.records[c['call_id']].get('grade')) for c in calls):
   raise ValueError('Requested supplement has missing answers/grades; keep technical failures outside completed package')
  stage=run_dir/'supplement'
  if stage.exists():raise ValueError('Supplement already exists; inspect previous export')
  deliver.export_case(ctx,Path(case_dir),stage)
  deliver.review_export(ctx,stage/'review_answers.csv',all_answers=True)
  raw=stage/'validation_evidence';raw.mkdir()
  for name in ['plan.json','records.json','summary.json']:shutil.copy2(ctx.folder/name,raw/name)
  shutil.copy2(run_dir/'status.html',stage/'status.html')
  for name in ['run.json','budget.json']:shutil.copy2(run_dir/name,raw/name)
  shutil.copy2(ctx.paths['card'],stage/'questions.bilingual.json')
  shutil.copy2(ctx.paths['audit'],raw/'audit.production.json')
  contexts=[ctx]
  for extra_root in additional_runs:
   extra_root=Path(extra_root).resolve()
   with workflow.run_lock(extra_root):
    workflow.load_run(extra_root);extra=deliver.context(extra_root);ec=extra.plan['config']
    for key in ['video_sha256','card_sha256','audit_sha256','solver_prompt_sha256','judge_prompt_sha256']:
     if extra.plan[key]!=ctx.plan[key]:raise ValueError('Extension has changed content or prompt: '+key)
    if ec['derived_media']!=cfg['derived_media']:raise ValueError('Cannot merge different media variants')
    more=[c for c in extra.plan['calls'] if c['model'] in ec['active_models'] and ec.get('start_round',1)<=c['round']<=ec['round_limit']]
    if {c['call_id'] for c in calls}&{c['call_id'] for c in more}:raise ValueError('Overlapping model rounds')
    if any(not(extra.records.get(c['call_id'],{}).get('status')=='ok' and extra.records[c['call_id']].get('grade')) for c in more):raise ValueError('Extension incomplete')
    with tempfile.TemporaryDirectory(prefix='merge-rollout-') as tmp:
     result=deliver.export_rollout.run(SimpleNamespace(tool_zip=deliver.inner_zip(Path(case_dir)),bilingual_card=extra.paths['card'],audit=extra.paths['audit'],run_dir=extra.folder,output=Path(tmp)))
     source=Path(result['output']);dest=stage/'rollout'/ctx.plan['video_id']
     if (source/'questions.json').read_bytes()!=(dest/'questions.json').read_bytes():raise ValueError('Extension English differs')
     for model in ec['active_models']:
      if (source/model).exists():
       for rnd in (source/model).iterdir():
        target=dest/model/rnd.name
        if target.exists():raise ValueError('Duplicate round folder')
        shutil.copytree(rnd,target)
     with (dest/'scores_input.csv').open(encoding='utf-8-sig',newline='') as f:reader=csv.DictReader(f);fields=reader.fieldnames;rows=list(reader)
     with (source/'scores_input.csv').open(encoding='utf-8-sig',newline='') as f:rows+=list(csv.DictReader(f))
     with (dest/'scores_input.csv').open('w',encoding='utf-8-sig',newline='') as f:writer=csv.DictWriter(f,fields);writer.writeheader();writer.writerows(rows)
     deliver.score_workbook.build_scores(dest/'scores_input.csv',dest/'scores_merged.xlsx',ctx.plan['instances_per_round'])
     (dest/'scores_merged.xlsx').replace(dest/'scores.xlsx')
    dest=raw/'extensions'/extra_root.name;dest.mkdir(parents=True)
    for name in ['plan.json','records.json','summary.json']:shutil.copy2(extra.folder/name,dest/name)
    for name in ['run.json','budget.json']:shutil.copy2(extra_root/name,dest/name)
    deliver.review_export(extra,stage/('review_answers_'+extra_root.name+'.csv'),all_answers=True)
    contexts.append(extra);calls+=more
  if (run_dir/'failed_attempts').exists():shutil.copytree(run_dir/'failed_attempts',raw/'failed_attempts')
  combined_models=[]
  for model in cfg['active_models']:
   rounds={}
   for part in contexts:
    pc=part.plan['config'];m=next(x for x in part.report['models'] if x['model']==model)
    for rnd in m['rounds']:
     if pc.get('start_round',1)<=rnd['round']<=pc['round_limit']:rounds[rnd['round']]=rnd
   stats=workflow.protocol._stats(sorted(rounds.values(),key=lambda r:r['round']),'auto_outcome',consecutive_required=True)
   combined_models.append({'model':model,'auto':stats,'auto_gate':stats['gate']})
  if history:
   hp=Path(history);old=workflow.read(hp/'plan.json')
   for key in ['video_sha256','card_sha256','audit_sha256']:
    if old[key]!=ctx.plan[key]:raise ValueError('Historical results differ from frozen version')
   dest=stage/'historical_argon_carbon';dest.mkdir()
   for name in ['plan.json','records.json','summary.json']:shutil.copy2(hp/name,dest/name)
  if panel:
   panel=Path(panel);data=workflow.read(panel/'combined_status.json')
   data['videos']=[v for v in data['videos'] if v['id']==ctx.plan['video_id']]
   if len(data['videos'])!=1:raise ValueError('Dashboard video missing')
   data['status']='complete';data['message']='Neon补测完成；自动判分供审核，非正式验收case。'
   html=(panel/'index.html').read_text();embedded=json.dumps(data,ensure_ascii=False).replace('<','\\u003c')
   html=re.sub(r'(<script id="initialStatus" type="application/json">).*?(</script>)',lambda m:m[1]+embedded+m[2],html,flags=re.S)
   (stage/'results.html').write_text(html,encoding='utf-8')
   workflow.save(stage/'combined_status.json',data)
  info={'video_id':ctx.plan['video_id'],'type':'neon_supplement_for_review','successful_answer_instances':len(calls),
        'requested_models':cfg['active_models'],'rounds_per_model':len({c['round'] for c in calls}),
        'human_review_pending':sum(m['human_review_pending'] for part in contexts for m in part.report['models']),
        'models':combined_models,
        'media_policy':cfg.get('media_policy'),'formal_submission_ready':False,'qc_report_present':(stage/'qc-report.md').is_file()}
  workflow.save(stage/'supplement_summary.json',info)
  (stage/'READ_ME.txt').write_text('Neon 补测审核包（不是三模型正式验收 case）\n\n双击 results.html 可查看离线结果面板（如已附面板）。\n内层 *_VideoQA.zip 含原视频和同版英文题卡。\nrollout 包含本次 Neon 逐题实际请求、完整响应和 scores.xlsx；validation_evidence 保留真实自动判分及原始记录。\nreview_answers*.csv 分批保留本次全部回答及各自计划绑定，可供复核。自动错误/不确定项未伪装为人工确认，正式分数保持待复核。\nhistorical_argon_carbon 是同题版既有真实结果的原样副本；历史记录若缺原请求，不重新编造。\n本包未提供已核验的同版平台原始 qc-report.md，不是可直接提交的完整case。\nRelay沿用旧测试的720p约4fps压缩采样代理，属于诊断输入。\n模型归属按请求名记录，返回JSON保持原样。\n',encoding='utf-8')
  output.parent.mkdir(parents=True,exist_ok=True)
  with zipfile.ZipFile(output,'x',compression=zipfile.ZIP_DEFLATED) as z:
   for f in sorted(stage.rglob('*')):
    if f.is_file():z.write(f,f.relative_to(stage).as_posix(),compress_type=zipfile.ZIP_STORED if f.suffix=='.zip' else zipfile.ZIP_DEFLATED)
  with zipfile.ZipFile(output) as z:
   if z.testzip():raise ValueError('ZIP CRC failed')
   requests=[x for x in z.namelist() if x.endswith('.request.json')];responses=[x for x in z.namelist() if x.endswith('.response.json')]
   if len(requests)!=len(calls) or len(responses)!=len(calls):raise ValueError('Request/response count differs')
  return {**info,'output':str(output)}
if __name__=='__main__':
 p=argparse.ArgumentParser(description=__doc__)
 for name in ['run-dir','case-dir','output']:p.add_argument('--'+name,type=Path,required=True)
 p.add_argument('--history',type=Path);p.add_argument('--panel',type=Path);p.add_argument('--additional-run',type=Path,action='append',default=[]);a=p.parse_args()
 print(json.dumps(pack(a.run_dir,a.case_dir,a.output,a.history,a.panel,a.additional_run),ensure_ascii=False))
