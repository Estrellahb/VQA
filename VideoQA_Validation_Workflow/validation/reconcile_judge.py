"""Explicit, audited retry of missing grades; never resubmit an existing solver answer."""
import argparse,json
from pathlib import Path
import run as workflow

def reconcile(root,reason,extra_budget=True):
 if not reason.strip():raise ValueError('Reconciliation reason required')
 root=Path(root).resolve()
 with workflow.run_lock(root):
  manifest,b=workflow.load_run(root);pending=[]
  for cid,r in b['records'].items():
   if r.get('status')=='ok' and not r.get('grade'):
    if r.get('recovery_authorized'):raise ValueError('Judge retry already authorized; resume existing task')
    if r.get('recovery_history'):raise ValueError('Repeated judge failure needs separate investigation, not another automatic retry')
    if not r.get('answer_text') or not r.get('solver_raw'):raise ValueError('Missing original solver answer')
    pending.append(cid)
  if not pending:raise ValueError('No missing grades to reconcile')
  receipt={'time':workflow.now(),'reason':reason,'call_ids':pending,'extra_requests':len(pending) if extra_budget else 0,'action':'retry_missing_judge_once'}
  for cid in pending:
   r=b['records'][cid]
   r.setdefault('recovery_history',[]).append({'time':receipt['time'],'reason':reason,'prior_judge_error':r.get('judge_error'),'prior_judge_raw':r.get('judge_raw'),'prior_judge_transport_error':r.get('judge_transport_error'),'answer_sha256':r['answer_sha256']})
   r['recovery_authorized']={'action':receipt['action'],'answer_sha256':r['answer_sha256'],'reason':reason}
  manifest.setdefault('budget_amendments',[]).append(receipt)
  workflow.save(root/manifest['result_dir']/'records.json',b['records']);workflow.save(root/'run.json',manifest)
  return {'missing_grades':len(pending),'solver_retries':0,'extra_http_limit':receipt['extra_requests']}
def parse_saved(root,reason):
 from eval_runner_v3 import parse_grade_response
 root=Path(root).resolve()
 with workflow.run_lock(root):
  manifest,b=workflow.load_run(root);parsed=[]
  for cid,r in b['records'].items():
   if r.get('status')!='ok' or r.get('grade') or not r.get('judge_raw'):continue
   g=parse_grade_response(r['judge_raw'])
   g.update(plan_id=b['plan']['plan_id'],call_id=cid,answer_sha256=r['answer_sha256'],source='model',model=r.get('judge_requested_model',b['plan']['config']['judge_model']),reported_model_version=r['judge_raw'].get('model'))
   r.setdefault('parse_recovery_history',[]).append({'reason':reason,'time':workflow.now(),'prior_error':r.get('judge_error')})
   r.update(grade=g,judge_usage=r['judge_raw'].get('usage',{}));r.pop('judge_error',None);r.pop('recovery_authorized',None);parsed.append(cid)
  workflow.save(root/manifest['result_dir']/'records.json',b['records'])
  return {'parsed_existing_responses':len(parsed),'http_requests':0}

if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--run-dir',type=Path,required=True);p.add_argument('--reason',required=True);p.add_argument('--parse-saved',action='store_true');a=p.parse_args();print(json.dumps((parse_saved if a.parse_saved else reconcile)(a.run_dir,a.reason)))
