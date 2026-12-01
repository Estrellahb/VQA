import unittest,json
import test_run
import run as workflow
from reconcile_solver import reconcile
class SolverRecoveryTest(unittest.TestCase):
 def test_archives_terminal_failure_and_keeps_successes_single(self):
  case=test_run.OrchestrationTest();case.setUp();self.addCleanup(case.doCleanups)
  case.prepare('--models','gemini-4-neon','--workers','1','--max-requests','48')
  result=case.execute(test_run.FakeClient(fail=True));self.assertEqual(result['state'],'blocked')
  receipt=reconcile(case.run_dir,'Offline test: terminal failed response, one retry')
  self.assertEqual(receipt['successful_answers_resubmitted'],0)
  self.assertEqual(len(list((case.run_dir/'failed_attempts').glob('*.json'))),1)
  client=test_run.FakeClient();done=case.execute(client);self.assertEqual(done['state'],'complete')
  self.assertEqual(sum(path.startswith('/v1beta/models/') for path,body in client.calls),24)
  self.assertEqual(done['requests'],49)
if __name__=='__main__':unittest.main()
