"""Project supplement records onto an existing dashboard; never alter old answers."""
import argparse,json,re,time
from pathlib import Path
import run as workflow

def publish(panel,runs):
 panel=Path(panel);target=panel/'combined_status.json';backup=panel/'combined_status.before_neon_gateway.json'
 if not backup.exists():backup.write_bytes(target.read_bytes())
 data=workflow.read(backup);added=0;pending=0;states=[];seen=set();expected=set();model_rounds={};video_states={}
 for root in runs:
  root=Path(root)
  if not (root/'run.json').exists():continue
  manifest=workflow.read(root/'run.json');folder=root/manifest['result_dir'];plan=workflow.read(folder/'plan.json');records=workflow.read(folder/'records.json');summary=workflow.protocol.summarize(plan,records)
  card=workflow.read(root/manifest['source']['card_path']);audit=workflow.read(root/manifest['source']['audit_path'])
  v=next(v for v in data['videos'] if v['id']==plan['video_id']);active=plan['config']['active_models']
  if v['id'] not in seen:
   v['models']=[m for m in v['models'] if m['id'] not in active];v['answers']=[a for a in v['answers'] if a['model'] not in active];seen.add(v['id'])
  planned={c['call_id'] for c in plan['calls'] if c['model'] in active and plan['config'].get('start_round',1)<=c['round']<=plan['config']['round_limit']}
  if expected & planned:raise ValueError('Overlapping runs cannot be merged')
  expected.update(planned)
  for m in summary['models']:
   if m['model'] not in active:continue
   aggregate=model_rounds.setdefault((v['id'],m['model']),{})
   for r in m['rounds']:
    if plan['config'].get('start_round',1)<=r['round']<=plan['config']['round_limit']:aggregate[r['round']]=r
   rounds=[]
   for r in sorted(aggregate.values(),key=lambda r:r['round']):
    running=any(x['model']==m['model'] and x['round']==r['round'] and x['status']=='running' for x in records.values())
    rounds.append({'round':r['round'],'status':'running' if running else r['auto_outcome'],'correct':sum(u['auto_outcome']=='correct' for u in r['units']) if r['attempted'] else None,'incorrect':sum(u['auto_outcome']=='incorrect' for u in r['units']) if r['attempted'] else None,'incomplete':sum(u['auto_outcome']=='incomplete' for u in r['units']) if r['attempted'] else None})
   v['models']=[x for x in v['models'] if x['id']!=m['model']]
   stats=workflow.protocol._stats(sorted(aggregate.values(),key=lambda r:r['round']),'auto_outcome',consecutive_required=True)
   v['models'].append({'id':m['model'],'label':'Neon','auto_gate':stats['gate'],'verified_gate':m['verified_gate'],'rounds':rounds,'success_rounds':stats['success_rounds'],'failure_rounds':stats['failure_rounds'],'review_pending':m['human_review_pending']});pending+=m['human_review_pending']
  qmap={q['question_id']:q for q in workflow.protocol._questions(card)};amap={a['question_id']:a for a in audit['questions']}
  for cid,r in records.items():
   q=qmap[r['question_id']];a=next(x for x in q.get('instances',[q]) if x.get('instance_id','single')==r['instance_id']);ar=amap[r['question_id']];ar=next(x for x in ar['instances'] if x['instance_id']==r['instance_id']) if 'instances' in q else ar
   grade=r.get('grade',{});added+=r['status']=='ok'
   v['answers'].append({'call_id':cid,'model':r['model'],'round':r['round'],'question_id':r['question_id'],'instance_id':r['instance_id'],'status':r['status'],'candidate_answer':r.get('answer_text'),'question':q['question_text'],'question_zh':q['question_text_zh'],'reference_answer':a['answer_text'],'reference_answer_zh':a['answer_text_zh'],'required_claims':ar['answer_rubric']['required_claims'],'judge':grade,'error':r.get('error',r.get('judge_error')),'answer_sha256':r.get('answer_sha256'),'review':{'status':'pending'} if grade.get('verdict') in ('incorrect','uncertain','invalid_reference') else {},'reported_model_version':r.get('reported_model_version')})
  state='running' if (root/'.validation.lock').exists() else workflow.read(root/'summary.json').get('state','prepared');states.append(state)
  vs=video_states.setdefault(v['id'],[]);vs.append(state)
  v['run_status']='running' if 'running' in vs else 'blocked' if 'blocked' in vs else state;v['last_activity_at']=workflow.now();v['run_message']='Neon补测；旧Argon/Carbon保留'
  v['auto_gate']='pass' if all(m['auto_gate']=='pass' for m in v['models']) else 'undetermined'
  budget=workflow.read(root/'budget.json')
  for key in ['requests','input_tokens','output_tokens','total_tokens']:data.setdefault('usage',{})[key]=(data.get('usage',{}).get(key) or 0)+(budget.get(key) or 0)
 data.update(updated_at=workflow.now(),status='running' if 'running' in states else 'blocked' if 'blocked' in states else 'complete',message=f'Neon补测：已取得 {added}/{len(expected)} 个答案；待复核/评分异常 {pending} 项。按已授权轮次执行，模型按请求名归档。')
 data['source']['identity_note']='模型归属按请求名；原始响应不改写。'
 for m in data['source'].get('models',[]):
  if m.get('requested') in workflow.protocol.MODELS:m.update(status='requested',error=None)
  if m.get('requested')=='gemini-4-neon':m.update(route='Gemini native · 18620 direct')
 workflow.save(target,data)
 html=panel/'index.html';text=html.read_text();embedded=json.dumps(data,ensure_ascii=False).replace('<','\\u003c');text=re.sub(r'(<script id="initialStatus" type="application/json">).*?(</script>)',lambda m:m[1]+embedded+m[2],text,flags=re.S);temp=panel/'index.html.tmp';temp.write_text(text);temp.replace(html)
 return data['message']
if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--panel',type=Path,required=True);p.add_argument('--runs',nargs='+',type=Path,required=True);p.add_argument('--watch',action='store_true');a=p.parse_args()
 while True:
  try:message=publish(a.panel,a.runs)
  except (OSError,ValueError,KeyError) as e:message=type(e).__name__
  if not a.watch:print(message);break
  time.sleep(3)
