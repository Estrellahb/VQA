import json,unittest,zipfile
import test_run
from supplement import pack
class SupplementTest(unittest.TestCase):
 def test_completed_supplement_contains_real_pairs_and_pending_scores(self):
  case=test_run.OrchestrationTest();case.setUp();self.addCleanup(case.doCleanups)
  case.prepare('--models','gemini-4-neon','--workers','1')
  import run as workflow
  m,b=workflow.load_run(case.run_dir);old=b['plan'];cfg={**old['config'],'round_limit':2}
  plan=workflow.protocol.build_plan(b['card'],b['audit'],old['video_sha256'],old['card_sha256'],old['audit_sha256'],cfg)
  workflow.save(case.run_dir/m['result_dir']/'plan.json',plan);m['plan_id']=plan['plan_id'];workflow.save(case.run_dir/'run.json',m)
  case.execute(test_run.FakeClient());output=case.root/'supplement.zip'
  r=pack(case.run_dir,case.case,output)
  self.assertEqual(r['successful_answer_instances'],24)
  self.assertFalse(r['formal_submission_ready'])
  with zipfile.ZipFile(output) as z:
   self.assertEqual(sum(n.endswith('.request.json') for n in z.namelist()),24)
   self.assertEqual(sum(n.endswith('.response.json') for n in z.namelist()),24)
   self.assertIn('review_answers.csv',z.namelist())
   self.assertTrue(any(n.endswith('/scores.xlsx') for n in z.namelist()))
 def test_merges_separate_round_three_preserving_original_plans(self):
  import run as workflow
  import shutil,contextlib,io,csv
  case=test_run.OrchestrationTest();case.setUp();self.addCleanup(case.doCleanups)
  case.prepare('--models','gemini-4-neon','--workers','1')
  m,b=workflow.load_run(case.run_dir);old=b['plan']
  def set_plan(root,start,end):
   manifest=workflow.read(root/'run.json');cfg={**old['config'],'start_round':start,'round_limit':end}
   plan=workflow.protocol.build_plan(b['card'],b['audit'],old['video_sha256'],old['card_sha256'],old['audit_sha256'],cfg)
   workflow.save(root/manifest['result_dir']/'plan.json',plan);workflow.save(root/manifest['result_dir']/'records.json',{})
   manifest['plan_id']=plan['plan_id'];workflow.save(root/'run.json',manifest)
  extra=case.root/'round3';shutil.copytree(case.run_dir,extra)
  set_plan(case.run_dir,1,2);set_plan(extra,3,3)
  case.execute(test_run.FakeClient())
  with contextlib.redirect_stdout(io.StringIO()):workflow.execute(extra,client=test_run.FakeClient())
  output=case.root/'merged.zip';result=pack(case.run_dir,case.case,output,additional_runs=[extra])
  self.assertEqual(result['successful_answer_instances'],36);self.assertEqual(result['rounds_per_model'],3)
  with zipfile.ZipFile(output) as z:
   self.assertEqual(sum(n.endswith('.response.json') for n in z.namelist()),36)
   csv_path=next(n for n in z.namelist() if n.endswith('/scores_input.csv'))
   rows=list(csv.DictReader(io.StringIO(z.read(csv_path).decode('utf-8-sig'))));self.assertEqual(len(rows),36)
   self.assertIn('validation_evidence/extensions/round3/plan.json',z.namelist())
if __name__=='__main__':unittest.main()
