"""Audited one-off retry of terminal technical errors, preserving failed attempts."""
import argparse,json
from pathlib import Path
import run as workflow

def reconcile(root,reason,call_ids=None,extra_budget=True):
 root=Path(root).resolve()
 if not reason.strip():raise ValueError('Reason required')
 with workflow.run_lock(root):
  manifest,b=workflow.load_run(root);ids=[cid for cid,r in b['records'].items() if r['status']=='error' and not r.get('answer_text')]
  if call_ids is not None:
   if not set(call_ids) <= set(ids):raise ValueError('Selected calls must be terminal solver errors with no answer')
   ids=list(dict.fromkeys(call_ids))
  if not ids:raise ValueError('No terminal solver errors to reconcile')
  for cid in ids:
   dest=root/'failed_attempts'/(cid+'.json')
   if dest.exists():raise ValueError('Repeated technical failure: inspect stored response before further retries')
  for cid in ids:
   record=b['records'].pop(cid)
   workflow.save(root/'failed_attempts'/(cid+'.json'),{'record':record,'reason':reason,'reconciled_at':workflow.now(),'original_raw_available':bool(record.get('solver_raw'))})
  manifest.setdefault('budget_amendments',[]).append({'time':workflow.now(),'action':'retry_terminal_solver_error_once','reason':reason,'call_ids':ids,'extra_requests':len(ids)*2 if extra_budget else 0})
  workflow.save(root/manifest['result_dir']/'records.json',b['records']);workflow.save(root/'run.json',manifest)
  return {'technical_solver_retries':len(ids),'successful_answers_resubmitted':0}
def reconcile_unsent(root, reason):
    if not reason.strip():
        raise ValueError('Reason required')
    root = Path(root).resolve()
    with workflow.run_lock(root):
        manifest, bundle = workflow.load_run(root)
        records = bundle['records']
        ids = [cid for cid, record in records.items() if record.get('status') == 'running'
               and not any(key in record for key in ('solver_request', 'solver_raw', 'answer_text'))]
        if not ids:
            raise ValueError('No unsent solver records to reconcile')
        for cid in ids:
            dest = root/'failed_attempts'/(cid+'.json')
            if dest.exists():
                raise ValueError('Prior recovery already recorded: '+cid)
        for cid in ids:
            workflow.save(root/'failed_attempts'/(cid+'.json'), {
                'record': records.pop(cid), 'reason': reason, 'reconciled_at': workflow.now(),
                'action': 'requeue_before_request_persisted',
            })
        workflow.save(root/manifest['result_dir']/'records.json', records)
        workflow.refresh_status(root, 'prepared')
        return {'unsent_requeued': ids, 'extra_http_limit': 0}

def prepare_manual_retry(root, manifest, bundle, selected_models, round_ceiling=None):
    """Archive failed attempts before one operator-requested resume, under the run lock."""
    from uuid import uuid4

    records = bundle['records']
    archived_at = workflow.now()
    archive = root/'failed_attempts'/('resume-'+uuid4().hex)
    counts = {'solver': 0, 'judge': 0}
    calls = {call['call_id']: call for call in bundle['plan']['calls']}
    for cid, record in list(records.items()):
        if calls[cid]['model'] not in selected_models or (round_ceiling is not None and calls[cid]['round'] > round_ceiling):
            continue
        status = record.get('status')
        failure = record.get('error', '')
        unusable_raw = failure.startswith(('Invalid response:', 'Generation missing or incomplete',
                                           'Incomplete chat response', 'JSONDecodeError'))
        no_solver_result = not record.get('answer_text') and (not record.get('solver_raw') or unusable_raw)
        can_requeue = no_solver_result and (status == 'error' or (
            status == 'running' and not record.get('solver_request')))
        can_regrade = (status == 'ok' and record.get('answer_text') and record.get('solver_raw')
                       and not record.get('grade') and not record.get('human_review')
                       and not record.get('recovery_authorized'))
        if not (can_requeue or can_regrade):
            continue
        action = 'retry_solver' if can_requeue else 'retry_missing_judge_once'
        workflow.save(archive/(cid+'.json'), {'record': record, 'action': action, 'archived_at': archived_at})
        if can_requeue:
            del records[cid]
            counts['solver'] += 1
        else:
            record['recovery_authorized'] = {'action': action, 'answer_sha256': record['answer_sha256'],
                                             'reason': 'Operator requested resume', 'authorized_at': archived_at}
            counts['judge'] += 1
    if any(counts.values()):
        workflow.save(root/manifest['result_dir']/'records.json', records)
    return counts

if __name__=='__main__':
 p=argparse.ArgumentParser();p.add_argument('--run-dir',type=Path,required=True);p.add_argument('--reason',required=True);a=p.parse_args();print(json.dumps(reconcile(a.run_dir,a.reason)))
