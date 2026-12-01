import unittest
import test_run
import run as workflow
from reconcile_judge import reconcile

class RecoveryTest(unittest.TestCase):
 def test_retry_missing_judge_never_repeats_solver(self):
  case=test_run.OrchestrationTest();case.setUp();self.addCleanup(case.doCleanups)
  case.prepare('--models','gemini-4-neon','--workers','1','--max-requests','160')
  class Once(test_run.FakeClient):
   failed=False
   def request(self,path,body):
    if path=='/v1/chat/completions' and not self.failed:
     self.failed=True;raise RuntimeError('Gemini HTTP 503')
    return super().request(path,body)
  client=Once();initial=case.execute(client);self.assertEqual(initial['state'],'partial')
  _, before=workflow.load_run(case.run_dir)
  saved={cid:r['solver_raw'] for cid,r in before['records'].items() if r.get('solver_raw')}
  self.assertGreater(len(saved),1)
  solver_count=sum(p.startswith('/v1beta/models/') for p,b in client.calls)
  receipt=reconcile(case.run_dir,'Offline test: saved answers retained, judge-only retry',extra_budget=False)
  self.assertEqual(receipt['solver_retries'],0)
  finished=case.execute(client);self.assertEqual(finished['state'],'complete')
  self.assertEqual(sum(p.startswith('/v1beta/models/') for p,b in client.calls),solver_count+len(saved))
  self.assertEqual(finished['requests'],initial['requests']+3*len(saved))
  _,bundle=workflow.load_run(case.run_dir)
  self.assertEqual({cid:bundle['records'][cid]['solver_raw'] for cid in saved},saved)
  self.assertTrue(all(bundle['records'][cid].get('grade') and bundle['records'][cid].get('recovery_history') for cid in saved))
  self.assertEqual({r['round'] for r in bundle['records'].values()}, {1, 2})

 def test_fenced_grade_parses_but_truncated_grade_is_rejected(self):
  import json
  from eval_runner_v3 import parse_grade_response
  grade={'verdict':'correct','reason':'Matches','matched_claims':['same'],'missing_claims':[],'contradictions':[]}
  raw={'choices':[{'finish_reason':'stop','message':{'content':'```json\n'+json.dumps(grade)+'\n```'}}]}
  self.assertEqual(parse_grade_response(raw),grade)
  raw['choices'][0]['finish_reason']='length'
  with self.assertRaises(ValueError):parse_grade_response(raw)
if __name__=='__main__':unittest.main()
