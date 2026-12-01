#!/usr/bin/env python3
"""Archive production independently; optionally attach existing exact-version QC. No API calls."""
import argparse,datetime,hashlib,json,os,re,shutil,sqlite3,sys,tempfile,zipfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).parent/'app'))
sys.path.insert(0,str(Path(__file__).parent/'review'))
from protocol_v3 import summarize
from server import init_db
from build_review import build,validate_card,rubric_digest,digest

def dump(p,v):
 p.write_text(json.dumps(v,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def read(p):return json.loads(Path(p).read_text(encoding='utf-8'))
def now():return datetime.datetime.now(datetime.timezone.utc).isoformat()
def manual():return dict(owner='',note='',workflow_state='ready',official_qc_manual='unreviewed',models={m:dict(status='unreviewed',note='') for m in ['argon','carbon','neon']})
def ingest(root,v):
 root=Path(root).resolve();init_db(root)
 card=read(v['card_path']);audit=read(v['audit_path']);counts=validate_card(card)
 if not 300<=card['duration_sec']<=900:raise ValueError('Video duration outside 300–900 seconds')
 if not all(counts[f]>0 for f in ['ordinary','multi_time','dialogue']):raise ValueError('All three forms required')
 hashes={k:digest(Path(v[p])) for k,p in [('card','card_path'),('audit','audit_path'),('media','video_path'),('english','english_card_path')]}
 lang=audit.get('language_review',{})
 if lang.get('reviewed_card_sha256')!=hashes['card'] or lang.get('reviewed_rubric_sha256')!=rubric_digest(audit):raise ValueError('Language review is not bound to current card/rubric')
 if audit.get('gates',{}).get('language',{}).get('status')!='pass':raise ValueError('Language gate not passed')
 with sqlite3.connect(root/'registry.sqlite',timeout=60) as c:
  c.row_factory=sqlite3.Row;c.execute('BEGIN IMMEDIATE')
  rows=[dict(r) for r in c.execute('SELECT * FROM entries')]
  matching=[r for r in rows if json.loads(r['meta_json']).get('source_video_id')==v['source_video_id'] or r['media_sha256']==hashes['media']]
  for r in matching:
   meta=json.loads(r['meta_json'])
   if r['card_sha256']==hashes['card'] and r['media_sha256']==hashes['media'] and meta.get('audit_sha256')==hashes['audit'] and meta.get('english_sha256')==hashes['english']:
    if not (root/r['package_path']).is_file() or digest(root/r['package_path'])!=r['package_sha256']:raise ValueError('Existing archive missing or corrupt; repair explicitly')
    return r['video_id'],r['revision'],False
  vid=matching[0]['video_id'] if matching else f"VQA{max([int(r['video_id'][3:]) for r in rows]+[0])+1:06d}"
  rev=max([r['revision'] for r in matching]+[0])+1
  rel=Path('videos')/vid/f'r{rev:03d}';dest=root/rel;ziprel=Path('packages')/f'{vid}_r{rev:03d}.zip';zp=root/ziprel
  if dest.exists() or zp.exists():raise ValueError('Unregistered archive exists: inspect/recover it before retrying')
  (root/'.staging').mkdir(exist_ok=True)
  with tempfile.TemporaryDirectory(dir=root/'.staging') as td:
   stage=Path(td)/'payload';stage.mkdir()
   for key,name in [('video_path','video.mp4'),('card_path','questions.bilingual.json'),('english_card_path','questions.json'),('audit_path','audit.production.json')]:shutil.copyfile(v[key],stage/name)
   for key,name in [('video_path','video.mp4'),('card_path','questions.bilingual.json'),('english_card_path','questions.json'),('audit_path','audit.production.json')]:
    if digest(stage/name)!=digest(Path(v[key])):raise ValueError('Source changed while copying')
   item=dict(id=card['video_id'],label=v.get('label',v['title']),card_path='questions.bilingual.json',audit_path='audit.production.json',video_path='video.mp4',source_url=v.get('source_url',''))
   poster=v.get('paths',{}).get('poster')
   if poster and Path(poster).is_file():shutil.copyfile(poster,stage/'poster.jpg');item['poster_path']='poster.jpg'
   subtitles=Path(v['card_path']).parent/'subtitles.vtt'
   if subtitles.is_file():shutil.copyfile(subtitles,stage/'subtitles.vtt');item['subtitles_path']='subtitles.vtt'
   dump(stage/'language_review.json',lang)
   dump(stage/'review_manifest.json',dict(title=f'{vid} · {v["title"]}',videos=[item]))
   build(stage/'review_manifest.json',stage/'review.html')
   (stage/'README.txt').write_text('视频题目生产归档包（不是供应商平台的正式提交包）\n完整解压后，用 Chrome/Edge 打开 review.html。视频在同目录 video.mp4。\n每片10道题；同题多时点整体计1题，多轮对话每轮计1题。\n审核员可直接修改题目、答案、证据，丢弃或重写题目；请点击“导出修改稿”并回传 videoqa-review-edits.json。浏览器暂存不能代替导出。\n本包内 questions.json 为英文原题卡；questions.bilingual.json 为双语原题卡；页面修改不会覆盖这两个冻结文件。\n修改后旧审核和模型成绩不继承，作者须重新质检并以新版本入库。生产历史审核不等于正式验收。\n',encoding='utf-8')
   files={p.name:dict(sha256=digest(p),bytes=p.stat().st_size) for p in stage.iterdir() if p.is_file()}
   dump(stage/'manifest.json',dict(schema_version=1,video_id=vid,revision=rev,source_video_id=card['video_id'],title=v['title'],source_url=v.get('source_url'),created_at=now(),question_count=counts['scored'],instance_count=counts['instances'],files=files,kind='production_archive_not_formal_submission',qc_location=f'qc/{vid}/r{rev:03d}',official_qc='not_run'))
   tmpzip=Path(td)/'archive.zip'
   with zipfile.ZipFile(tmpzip,'w',compression=zipfile.ZIP_DEFLATED,allowZip64=True) as z:
    for p in sorted(stage.iterdir()):z.write(p,p.name,compress_type=zipfile.ZIP_STORED if p.suffix=='.mp4' else zipfile.ZIP_DEFLATED)
   with zipfile.ZipFile(tmpzip) as z:
    if z.testzip():raise ValueError('Archive CRC failed')
   dest.parent.mkdir(parents=True,exist_ok=True);zp.parent.mkdir(exist_ok=True)
   os.replace(stage,dest);os.replace(tmpzip,zp)
  meta=dict(source_video_id=v['source_video_id'],source_batch=v.get('source_batch'),review_path=str(rel/'review.html'),audit_sha256=hashes['audit'],english_sha256=hashes['english'],production_date=v.get('production_date'),official_qc='not_run',content_gates=v.get('content_gates',{}),models={m:dict(status='not_run',logs=[]) for m in ['argon','carbon','neon']})
  vals=(vid,rev,v['title'],v.get('source_url',''),counts['scored'],counts['instances'],str(ziprel),digest(zp),zp.stat().st_size,hashes['card'],hashes['media'],now(),json.dumps(meta,ensure_ascii=False),json.dumps(manual(),ensure_ascii=False),0)
  c.execute('INSERT INTO entries VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',vals)
 return vid,rev,True

def attach_qc(root,v,vid,rev):
 """Attach a snapshot only when all three frozen input hashes match this revision."""
 root=Path(root)
 with sqlite3.connect(root/'registry.sqlite') as c:
  c.row_factory=sqlite3.Row;c.execute('BEGIN IMMEDIATE')
  row=dict(c.execute('SELECT * FROM entries WHERE video_id=? AND revision=?',(vid,rev)).fetchone());meta=json.loads(row['meta_json'])
  for run in v.get('qc_runs',[]):
   plan=read(run['plan_path'])
   if any(plan.get(k)!=h for k,h in [('card_sha256',row['card_sha256']),('video_sha256',row['media_sha256']),('audit_sha256',meta['audit_sha256'])]):raise ValueError('QC version mismatch: results not attached')
   rid=run['run_id']
   if not re.fullmatch(r'[A-Za-z0-9_-]+',rid):raise ValueError('Unsafe run ID')
   # Content-addressed snapshots allow a later resumed run without replacing prior evidence.
   snapshot=hashlib.sha256((digest(Path(run['records_path']))+digest(Path(run['summary_path']))).encode()).hexdigest()[:16]
   rel=Path('qc')/vid/f'r{rev:03d}'/rid/snapshot;out=root/rel;out.mkdir(parents=True,exist_ok=True)
   logs=[]
   for key in ['records','summary','plan']:
    src=Path(run[key+'_path']);target=out/(key+'.json')
    if target.exists() and digest(target)!=digest(src):raise ValueError('Immutable QC snapshot collision')
    if not target.exists():shutil.copyfile(src,target)
    logs.append(dict(path=str(rel/target.name),label={'records':'回答与判分日志','summary':'轮次汇总','plan':'冻结测试计划'}[key],sha256=digest(target)))
   records=read(out/'records.json');computed=summarize(read(out/'plan.json'),records)
   dump(out/'recomputed_summary.json',computed)
   logs.append(dict(path=str(rel/'recomputed_summary.json'),label='台账重算汇总',sha256=digest(out/'recomputed_summary.json')))
   derived=[]
   for result in computed['models']:
    actual=[r for r in records.values() if r.get('model')==result['model']]
    answered=[r for r in actual if r.get('answer_text')]
    status=('auto_'+result['auto_gate']) if result['auto_gate'] in ['pass','fail'] else ('incomplete' if actual else 'not_run')
    derived.append(dict(model=result['model'],status=status,automatic_gate=result['auto_gate'],verified_gate=result['verified_gate'],identity=result['identity'],rounds=result['auto'],answer_count=len(answered),record_count=len(actual),model_log_exists=bool(actual)))
   for m in derived:
    key=m['model'].removeprefix('gemini-4-')
    if key not in ['argon','carbon','neon']:continue
    meta['models'][key]={k:val for k,val in m.items() if k!='log_files'}
    meta['models'][key]['logs']=logs if m.get('model_log_exists') else []
    meta['models'][key]['version_matches']=True
    if key=='carbon' and v.get('qc_user_state'):meta['models'][key]['paused_by_user']=True
  meta['qc_user_state']=v.get('qc_user_state','');meta['qc_imported_at']=now()
  c.execute('UPDATE entries SET meta_json=? WHERE video_id=? AND revision=?',(json.dumps(meta,ensure_ascii=False),vid,rev))

def main():
 p=argparse.ArgumentParser();p.add_argument('--root',required=True,type=Path);p.add_argument('--manifest',required=True,type=Path);p.add_argument('--attach-existing-qc',action='store_true');p.add_argument('--qc-only',action='store_true',help='Only refresh existing exact-version QC, never create production archives');a=p.parse_args()
 for v in read(a.manifest)['videos']:
  if a.qc_only:
   with sqlite3.connect(a.root/'registry.sqlite') as c:
    found=c.execute('SELECT video_id,revision FROM entries WHERE card_sha256=? AND media_sha256=? ORDER BY revision DESC',(digest(Path(v['card_path'])),digest(Path(v['video_path'])))).fetchone()
   if not found:raise ValueError('No exact production revision found')
   vid,rev=found;created=False
  else:vid,rev,created=ingest(a.root,v)
  if a.attach_existing_qc or a.qc_only:attach_qc(a.root,v,vid,rev)
  print(json.dumps(dict(video_id=vid,revision=rev,created=created,qc_attached=a.attach_existing_qc),ensure_ascii=False),flush=True)
if __name__=='__main__':main()
