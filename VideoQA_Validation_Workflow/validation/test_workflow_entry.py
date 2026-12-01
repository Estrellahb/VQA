"""Temporary offline integration for the standalone launcher; no real API calls."""
import contextlib,csv,io,json,sys,tempfile,unittest,zipfile
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import workflow as app
import test_run
from test_protocol_v3 import fixture
from build_review import rubric_digest
from import_edits import english_card

class EntryTest(unittest.TestCase):
 def setUp(self):
  self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
  self.root=Path(self.temp.name);self.patch=patch.object(app,'BASE',self.root);self.patch.start();self.addCleanup(self.patch.stop)
  app.paths();(self.root/'config').mkdir()
  app.save(self.root/'config/settings.json',dict(base_url='https://mock.invalid',judge_model='test-judge',workers=4,max_inline_mb=64,max_requests=600,transcode=False))
  app.save(self.root/'config/routes.json',{})
  card,audit=fixture();card_bytes=(json.dumps(card)+'\n').encode()
  import hashlib
  audit['language_review']={'reviewed_card_sha256':hashlib.sha256(card_bytes).hexdigest(),'reviewed_rubric_sha256':rubric_digest(audit)}
  self.zip=self.root/'inbox/reviewed.zip'
  with zipfile.ZipFile(self.zip,'w') as z:
   z.writestr('final/video.mp4',b'MOCK_VIDEO');z.writestr('final/questions.bilingual.json',card_bytes)
   z.writestr('final/questions.json',json.dumps(english_card(card)))
   z.writestr('final/audit.production.json',json.dumps(audit))
  self.probe=patch.object(app.engine,'probe',return_value=dict(duration=300,width=1280,height=720,start=0,audio=False));self.probe.start();self.addCleanup(self.probe.stop)
  def derive(source,target,cutoff,*args,**options):
   target.write_bytes(('MOCK_'+str(cutoff)).encode())
   return 'copy' if cutoff is None else 'libx264'
  self.media=patch.object(app.engine,'derive_media',side_effect=derive);self.media.start();self.addCleanup(self.media.stop)
 def test_zip_prepare_resume_review_and_final_case(self):
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   self.assertEqual(first['state'],'prepared')
   with self.assertRaisesRegex(ValueError,'already has job'):app.start(offline=True)
   fake=test_run.FakeClient()
   with patch.object(app.engine,'Client',return_value=fake),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    result=app.resume(name)
   self.assertEqual(result['state'],'awaiting_review_or_completion')
   self.assertFalse(list((self.root/'ready').iterdir()))
   snap=self.root/'jobs'/name/result['snapshot'];decisions=snap/'decisions.csv'
   with decisions.open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f));fields=list(rows[0])
   for r in rows:r.update(verdict='incorrect',reason='Human test fixture confirmation',evidence='不支持')
   with decisions.open('w',encoding='utf-8-sig',newline='') as f:
    writer=csv.DictWriter(f,fields);writer.writeheader();writer.writerows(rows)
   waiting=app.finish(name,decisions=decisions,reviewer='Test fixture reviewer')
   self.assertEqual(waiting['state'],'awaiting_qc_confirmation')
   self.assertFalse(list((self.root/'ready').iterdir()))
   qc=self.root/'qc-report.md';qc.write_text('Unit test original report fixture only.')
   complete=app.finish(name,report=qc,confirmed=True)
   self.assertEqual(complete['state'],'ready');self.assertTrue((self.root/complete['output']).is_file())
   # Three models, two rounds, twelve instances, solver+judge; no duplicates.
   self.assertEqual(len(fake.calls),144)
 def test_change_judge_retains_only_solver_results_and_spent_budget(self):
  first=app.start(offline=True);name=first['id'];job=app.job_path(name)
  old=app.run_path(job);manifest,bundle=app.engine.load_run(old)
  old_plan=bundle['plan'];call=old_plan['calls'][0];cid=call['call_id'];answer='saved video answer'
  record={k:call[k] for k in ('call_id','model','round','question_id','instance_id','cutoff_sec')}
  record.update(plan_id=old_plan['plan_id'],status='ok',answer_text=answer,
                answer_sha256=app.engine.protocol.answer_sha256(answer),
                solver_request={'model':call['model']},solver_raw={'responseId':'original'},
                judge_raw={'responseId':'old judge'},grade={'verdict':'incorrect'})
  app.save(old/manifest['result_dir']/'records.json',{cid:record})
  budget=app.read(old/'budget.json');budget['requests']=2;app.save(old/'budget.json',budget)
  app.change_judge(name,'qwen3.8-flash')
  new=app.run_path(job);new_manifest,new_bundle=app.engine.load_run(new)
  new_record=new_bundle['records'][cid]
  self.assertEqual(new_bundle['plan']['config']['judge_model'],'qwen3.8-flash')
  self.assertEqual(new_bundle['plan']['calls'],old_plan['calls'])
  self.assertEqual(new_record['original_solver_plan_id'],old_plan['plan_id'])
  self.assertEqual(new_record['solver_raw'],record['solver_raw'])
  self.assertNotIn('grade',new_record)
  self.assertNotIn('judge_raw',new_record)
  self.assertEqual(app.read(old/manifest['result_dir']/'records.json')[cid],record)
  self.assertEqual(app.read(new/'budget.json'),budget)

 def test_carbon_route_change_does_not_discard_qwen_grades_or_budget(self):
  route={'base_url':'https://api.example.invalid','key_env':'GEMINI_API_KEY','protocol':'gemini_native',
         'max_request_bytes':104857600,'use_proxy':False}
  selected=['gemini-4-argon','gemini-4-carbon','gemini-4-neon']
  app.save(self.root/'config/routes.json',{'gemini-4-carbon':route})
  cfg=app.read(self.root/'config/settings.json');cfg['execution_models']=selected;app.save(self.root/'config/settings.json',cfg)
  first=app.start(offline=True);name=first['id'];job=app.job_path(name);old=app.run_path(job)
  manifest,bundle=app.engine.load_run(old);old_plan=bundle['plan'];old_plan['config']['model_routes']['gemini-4-carbon']={**route,'base_url':'http://gateway.example.invalid:18620/v1beta','key_env':'NEON_API_KEY','allow_http':True}
  old_plan.pop('plan_id');old_plan['plan_id']=app.engine.protocol.digest(old_plan)
  manifest['plan_id']=old_plan['plan_id'];app.save(old/'run.json',manifest);app.save(old/manifest['result_dir']/'plan.json',old_plan)
  call=old_plan['calls'][0];cid=call['call_id'];answer='saved answer';digest=app.engine.protocol.answer_sha256(answer)
  record={k:call[k] for k in ('call_id','model','round','question_id','instance_id','cutoff_sec')}
  record.update(plan_id=old_plan['plan_id'],status='ok',answer_text=answer,answer_sha256=digest,
                solver_request={'model':call['model']},solver_raw={'responseId':'original'},
                grade={'plan_id':old_plan['plan_id'],'call_id':cid,'answer_sha256':digest,'source':'model',
                       'model':'test-judge','verdict':'correct','reason':'fixture','matched_claims':[],
                       'missing_claims':[],'contradictions':[]})
  app.save(old/manifest['result_dir']/'records.json',{cid:record})
  budget=app.read(old/'budget.json');budget['requests']=2;app.save(old/'budget.json',budget)
  migrated=app.change_judge(name,'test-judge',refresh_carbon=True)
  new=app.run_path(job);_,m=app.engine.load_run(new)
  self.assertEqual(m['plan']['config']['model_routes']['gemini-4-carbon'],route)
  self.assertEqual(m['records'][cid]['grade']['verdict'],'correct')
  self.assertEqual(m['records'][cid]['grade']['original_grade_plan_id'],old_plan['plan_id'])
  self.assertEqual(migrated['execution_models'],selected)
  self.assertEqual(app.read(new/'budget.json'),budget)

 def test_any_model_two_round_pass_archives_with_no_qc_or_human_decisions(self):
  class CarbonOnly(test_run.FakeClient):
   def request(self,path,body):
    raw,headers=super().request(path,body)
    if path.startswith('/v1beta/models/'):
     text=raw['candidates'][0]['content']['parts'][0]['text'];answer=json.loads(text)
     answer['answer_text']+=' '+raw['modelVersion']
     raw['candidates'][0]['content']['parts'][0]['text']=json.dumps(answer)
    else:
     payload=json.loads(body['messages'][0]['content'].split('INPUT DATA:\n')[1]); choice=raw['choices'][0]['message']
     grade=json.loads(choice['content']);grade['verdict']='incorrect' if ('gemini-4-carbon' in payload['candidate_answer'] and 'Q1?' in payload['question']) else 'correct';choice['content']=json.dumps(grade)
    return raw,headers
  cfg=app.read(self.root/'config/settings.json');cfg['result_policy']='two_rounds_any_model';app.save(self.root/'config/settings.json',cfg)
  first=app.start(offline=True); name=first['id']; client=CarbonOnly()
  with contextlib.redirect_stdout(io.StringIO()), patch.object(app.engine,'Client',return_value=client), patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
   result=app.resume(name)
   self.assertEqual(app.resume(name)['result_output'],result['result_output'])
  self.assertEqual(result['state'],'result_pass')
  self.assertEqual(result['result_outcome']['passing_models'],['gemini-4-carbon'])
  self.assertEqual(len(client.calls),144)
  with zipfile.ZipFile(self.root/result['result_output']) as archive:
   self.assertIsNone(archive.testzip())
   self.assertEqual(json.loads(archive.read('evaluation.json'))['status'],'pass')
   self.assertIn('records/records.json',archive.namelist())
   self.assertIn('decisions.csv',archive.namelist())
   self.assertNotIn('qc-report.md',archive.namelist())
  self.assertEqual(list((self.root/'ready').iterdir()),[])

 def test_two_rounds_policy_allows_finish_to_ready_only_after_review_and_qc(self):
  cfg=app.read(self.root/'config/settings.json');cfg['result_policy']='two_rounds_any_model';app.save(self.root/'config/settings.json',cfg)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   fake=test_run.FakeClient()
   with patch.object(app.engine,'Client',return_value=fake),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    result=app.resume(name)
  self.assertEqual(result['state'],'result_pass')
  self.assertTrue((self.root/result['result_output']).is_file())
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  qc=self.root/'qc-report.md';qc.write_text('Unit test original report fixture only.')
  still_unreviewed=app.finish(name,report=qc,confirmed=True)
  self.assertEqual(still_unreviewed['state'],'result_pass')
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  snap=self.root/'jobs'/name/still_unreviewed['snapshot'];decisions=snap/'decisions.csv'
  with decisions.open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f));fields=list(rows[0])
  for r in rows:r.update(verdict='incorrect',reason='Human test fixture confirmation',evidence='不支持')
  with decisions.open('w',encoding='utf-8-sig',newline='') as f:
   writer=csv.DictWriter(f,fields);writer.writeheader();writer.writerows(rows)
  # Clear saved QC confirmation to verify missing QC still blocks ready under two_rounds_any_model.
  job_file=self.root/'jobs'/name/'job.json';jd=app.read(job_file);jd.pop('qc_confirmation',None);app.save(job_file,jd)
  waiting=app.finish(name,decisions=decisions,reviewer='Test fixture reviewer')
  self.assertEqual(waiting['state'],'awaiting_qc_confirmation')
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  complete=app.finish(name,report=qc,confirmed=True)
  self.assertEqual(complete['state'],'ready')
  self.assertTrue((self.root/complete['output']).is_file())
  self.assertTrue((self.root/complete['result_output']).is_file())
  self.assertEqual(len(fake.calls),144)

 def test_two_model_argon_neon_end_to_end_without_carbon(self):
  cfg=app.read(self.root/'config/settings.json')
  cfg.update(execution_models=['gemini-4-argon','gemini-4-neon'],solver_identity_policy='strict',result_policy='two_rounds_any_model')
  app.save(self.root/'config/settings.json',cfg)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   job=app.job_path(name);_,bundle=app.engine.load_run(app.run_path(job))
   self.assertEqual(bundle['plan']['models'],['gemini-4-argon','gemini-4-neon'])
   self.assertFalse(any(c['model']=='gemini-4-carbon' for c in bundle['plan']['calls']))
   fake=test_run.FakeClient()
   with patch.object(app.engine,'Client',return_value=fake),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    result=app.resume(name)
    again=app.resume(name)
  self.assertEqual(result['state'],'result_pass')
  self.assertEqual(again['result_output'],result['result_output'])
  self.assertEqual(len(fake.calls),96)
  self.assertFalse(any('gemini-4-carbon' in path for path,_ in fake.calls))
  with zipfile.ZipFile(self.root/result['result_output']) as archive:
   self.assertFalse(any('gemini-4-carbon' in m for m in archive.namelist()))
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  qc=self.root/'qc-report.md';qc.write_text('Unit test original report fixture only.')
  self.assertEqual(app.finish(name,report=qc,confirmed=True)['state'],'result_pass')
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  snap=self.root/'jobs'/name/result['snapshot'];decisions=snap/'decisions.csv'
  with decisions.open(encoding='utf-8-sig',newline='') as f:rows=list(csv.DictReader(f));fields=list(rows[0])
  self.assertTrue(all(r['model'] in ('gemini-4-argon','gemini-4-neon') for r in rows))
  for r in rows:r.update(verdict='incorrect',reason='Human test fixture confirmation',evidence='不支持')
  with decisions.open('w',encoding='utf-8-sig',newline='') as f:
   writer=csv.DictWriter(f,fields);writer.writeheader();writer.writerows(rows)
  job_file=self.root/'jobs'/name/'job.json';jd=app.read(job_file);jd.pop('qc_confirmation',None);app.save(job_file,jd)
  self.assertEqual(app.finish(name,decisions=decisions,reviewer='Test fixture reviewer')['state'],'awaiting_qc_confirmation')
  self.assertEqual(list((self.root/'ready').iterdir()),[])
  complete=app.finish(name,report=qc,confirmed=True)
  self.assertEqual(complete['state'],'ready')
  with zipfile.ZipFile(self.root/complete['output']) as outer:
   self.assertFalse(any('gemini-4-carbon' in m for m in outer.namelist()))

 def test_add_carbon_backfill_retains_argon_neon_without_replaying(self):
  cfg=app.read(self.root/'config/settings.json')
  cfg.update(execution_models=['gemini-4-argon','gemini-4-neon'],solver_identity_policy='strict',result_policy='two_rounds_any_model')
  app.save(self.root/'config/settings.json',cfg)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   fake1=test_run.FakeClient()
   with patch.object(app.engine,'Client',return_value=fake1),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    res1=app.resume(name)
  self.assertEqual(res1['state'],'result_pass')
  self.assertEqual(len(fake1.calls),96)
  cfg['execution_models']=['gemini-4-argon','gemini-4-carbon','gemini-4-neon']
  app.save(self.root/'config/settings.json',cfg)
  migrated=app.add_carbon(name)
  self.assertEqual(migrated['state'],'prepared')
  self.assertEqual(migrated['execution_models'],['gemini-4-argon','gemini-4-carbon','gemini-4-neon'])
  fake2=test_run.FakeClient()
  with contextlib.redirect_stdout(io.StringIO()), patch.object(app.engine,'Client',return_value=fake2),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
   res2=app.resume(name)
  self.assertEqual(res2['state'],'result_pass')
  # Only gemini-4-carbon solver+judge calls (48) executed; zero replay of argon/neon!
  self.assertEqual(len(fake2.calls),48)
  self.assertFalse(any('gemini-4-argon' in p or 'gemini-4-neon' in p for p,_ in fake2.calls))
  self.assertTrue(any('gemini-4-carbon' in p for p,_ in fake2.calls))
  with zipfile.ZipFile(self.root/res2['result_output']) as archive:
   self.assertEqual(set(json.loads(archive.read('evaluation.json'))['automatic_round_outcomes'].keys()),
                    {'gemini-4-argon','gemini-4-carbon','gemini-4-neon'})
   self.assertTrue(any('gemini-4-carbon' in m for m in archive.namelist()))

 def test_drop_carbon_retains_argon_neon_and_archives_without_replaying(self):
  cfg=app.read(self.root/'config/settings.json')
  cfg.update(execution_models=['gemini-4-argon','gemini-4-carbon','gemini-4-neon'],solver_identity_policy='strict',result_policy='two_rounds_any_model')
  app.save(self.root/'config/settings.json',cfg)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   fake1=test_run.FakeClient()
   with patch.object(app.engine,'Client',return_value=fake1),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    res1=app.resume(name)
  self.assertEqual(res1['state'],'result_pass')
  cfg['execution_models']=['gemini-4-argon','gemini-4-neon']
  app.save(self.root/'config/settings.json',cfg)
  migrated=app.drop_carbon(name)
  self.assertEqual(migrated['state'],'prepared')
  self.assertEqual(migrated['execution_models'],['gemini-4-argon','gemini-4-neon'])
  fake2=test_run.FakeClient()
  with contextlib.redirect_stdout(io.StringIO()), patch.object(app.engine,'Client',return_value=fake2),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
   res2=app.resume(name)
  self.assertEqual(res2['state'],'result_pass')
  # Zero replay: all argon & neon answers/grades already retained -> 0 network calls!
  self.assertEqual(len(fake2.calls),0)
  with zipfile.ZipFile(self.root/res2['result_output']) as archive:
   self.assertEqual(set(json.loads(archive.read('evaluation.json'))['automatic_round_outcomes'].keys()),
                    {'gemini-4-argon','gemini-4-neon'})
   self.assertFalse(any('rollout/' in m and 'gemini-4-carbon' in m for m in archive.namelist()))

 def test_bump_max_tokens_retains_verified_records_and_retries_only_gaps(self):
  cfg=app.read(self.root/'config/settings.json')
  cfg.update(execution_models=['gemini-4-argon'],solver_identity_policy='strict',
             result_policy='two_rounds_any_model',solver_max_output_tokens=8192)
  app.save(self.root/'config/settings.json',cfg)
  class FailOnceMaxTokens(test_run.FakeClient):
   def __init__(self):
    super().__init__()
    self.failed=False
   def request(self,path,body):
    with self.lock:
     if path.startswith('/v1beta') and not self.failed:
      self.failed=True
      self.calls.append((path,body))
      return {'modelVersion':'gemini-4-argon','candidates':[{'finishReason':'MAX_TOKENS','content':{'role':'model'}}]}, {}
    return super().request(path,body)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   fake1=FailOnceMaxTokens()
   with patch.object(app.engine,'Client',return_value=fake1),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    res1=app.resume(name)
  self.assertEqual(res1['state'],'partial')
  spent_before=app.read(app.run_path(app.job_path(name))/'budget.json')['requests']
  migrated=app.bump_max_tokens(name,24576)
  self.assertEqual(migrated['state'],'prepared')
  self.assertTrue(migrated['run_directory'].startswith('run-maxtok-'))
  again_mig=app.bump_max_tokens(name,24576)
  self.assertEqual(again_mig['run_directory'],migrated['run_directory'])
  new_run=app.run_path(app.job_path(name))
  _,bundle=app.engine.load_run(new_run)
  self.assertEqual(bundle['plan']['config']['solver_max_output_tokens'],24576)
  self.assertEqual(app.read(new_run/'budget.json')['requests'],spent_before)
  fake2=test_run.FakeClient()
  with contextlib.redirect_stdout(io.StringIO()), patch.object(app.engine,'Client',return_value=fake2),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
   res2=app.resume(name,retry_failures=True)
  self.assertEqual(res2['state'],'result_pass')
  solver_bodies=[body for path,body in fake2.calls if path.startswith('/v1beta')]
  self.assertTrue(solver_bodies)
  self.assertTrue(all(b['generationConfig']['maxOutputTokens']==24576 for b in solver_bodies))
  self.assertEqual(len(fake1.calls)+len(fake2.calls),49)

 def test_explicit_missing_review_override_preserves_original_files(self):
  with zipfile.ZipFile(self.zip) as z:items={n:z.read(n) for n in z.namelist()}
  audit=json.loads(items['final/audit.production.json']);audit['language_review'].clear()
  items['final/audit.production.json']=json.dumps(audit).encode()
  with zipfile.ZipFile(self.zip,'w') as z:
   for n,b in items.items():z.writestr(n,b)
  with self.assertRaisesRegex(ValueError,'binding is stale'):app.start(offline=True)
  job=next((self.root/'jobs').glob('*/job.json')).parent
  state=app.resume(job.name,offline=True,accept_missing_review_binding=True)
  run=app.run_path(job); manifest,bundle=app.engine.load_run(run)
  self.assertEqual(state['state'],'prepared')
  self.assertEqual(manifest['review_binding_override']['type'],'operator_accepted_missing_annotation')
  self.assertEqual((run/'source/audit.production.json').read_bytes(),items['final/audit.production.json'])
  self.assertEqual((run/'source/questions.bilingual.json').read_bytes(),items['final/questions.bilingual.json'])
  self.assertEqual(app.read(run/'budget.json')['requests'],0)

 def test_stale_returned_rubric_stops_before_network(self):
  with zipfile.ZipFile(self.zip) as z:items={n:z.read(n) for n in z.namelist()}
  card=json.loads(items['final/questions.bilingual.json']);card['video_title']='Changed title'
  items['final/questions.bilingual.json']=json.dumps(card).encode();items['final/questions.json']=json.dumps(english_card(card)).encode()
  with zipfile.ZipFile(self.zip,'w') as z:
   for n,b in items.items():z.writestr(n,b)
  with patch.object(app.engine,'execute') as network:
   with self.assertRaisesRegex(ValueError,'binding is stale'):app.start()
   job=next((self.root/'jobs').glob('*/job.json')).parent
   with self.assertRaisesRegex(ValueError,'binding is stale'):
    app.resume(job.name,offline=True,accept_missing_review_binding=True)
   network.assert_not_called()
  self.assertFalse(list((self.root/'ready').iterdir()))

 def test_resume_subset_models_prunes_broken_argon_and_packages_clean_results_zip(self):
  cfg=app.read(self.root/'config/settings.json')
  cfg.update(execution_models=['gemini-4-neon','gemini-4-argon','gemini-4-carbon'],
             solver_identity_policy='strict',result_policy='two_rounds_any_model')
  app.save(self.root/'config/settings.json',cfg)
  class PartialArgonAndOneNeonFail(test_run.FakeClient):
   def __init__(self):
    super().__init__()
    self.neon_failed=False
   def request(self,path,body):
    if 'gemini-4-argon' in path:
     raise RuntimeError('Gemini HTTP 500')
    if 'gemini-4-neon' in path and not self.neon_failed:
     self.neon_failed=True
     raise RuntimeError('Gemini HTTP 500')
    return super().request(path,body)
  with contextlib.redirect_stdout(io.StringIO()):
   first=app.start(offline=True);name=first['id']
   fake1=PartialArgonAndOneNeonFail()
   with patch.object(app.engine,'Client',return_value=fake1),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
    res1=app.resume(name)
  self.assertEqual(res1['state'],'partial')
  self.assertIsNone(res1.get('result_output'))
  # Now abandon gemini-4-argon and resume ONLY gemini-4-neon + gemini-4-carbon with retry_failures=True
  fake2=test_run.FakeClient()
  env_mock={'SOLVER_BASE_URL':'https://mock.invalid','SOLVER_API_KEY':'mock-key'}
  with contextlib.redirect_stdout(io.StringIO()), patch.dict(app.os.environ,env_mock,clear=False), patch.object(app.engine,'Client',return_value=fake2),patch.object(app.engine,'load_credentials',return_value=('fake','https://mock.invalid')):
   res2=app.resume(name,retry_failures=True,models=['gemini-4-neon','gemini-4-carbon'])
  self.assertEqual(res2['state'],'result_pass')
  self.assertTrue((self.root/res2['result_output']).is_file())
  # Zero calls to dropped argon, zero replay of already-complete carbon!
  self.assertFalse(any('gemini-4-argon' in p for p,_ in fake2.calls))
  self.assertFalse(any('gemini-4-carbon' in p for p,_ in fake2.calls))
  self.assertTrue(any('gemini-4-neon' in p for p,_ in fake2.calls))
  # Packaged results/*.zip must be completely free of argon in plan, records, evaluation.json, and rollout/scores
  with zipfile.ZipFile(self.root/res2['result_output']) as archive:
   ev=json.loads(archive.read('evaluation.json'))
   self.assertEqual(set(ev['automatic_round_outcomes'].keys()),{'gemini-4-neon','gemini-4-carbon'})
   self.assertEqual(ev['status'],'pass')
   plan_in_zip=json.loads(archive.read('records/plan.json'))
   self.assertEqual(plan_in_zip['models'],['gemini-4-neon','gemini-4-carbon'])
   recs_in_zip=json.loads(archive.read('records/records.json'))
   self.assertFalse(any(r.get('model')=='gemini-4-argon' for r in recs_in_zip.values()))
   self.assertFalse(any('rollout/' in m and 'gemini-4-argon' in m for m in archive.namelist()))
   csv_members=[m for m in archive.namelist() if m.endswith('scores_input.csv')]
   self.assertEqual(len(csv_members),1)
   self.assertNotIn('gemini-4-argon',archive.read(csv_members[0]).decode('utf-8-sig'))
   # Prior unpruned run preserved in history/
   self.assertTrue(any(m.startswith('history/run/') for m in archive.namelist()))

 def test_auto_gemini_fps_resolves_by_video_duration(self):
  self.assertEqual(app.normalize_gemini_fps('auto'), 'auto')
  self.assertEqual(app.normalize_gemini_fps('AUTO'), 'auto')
  self.assertEqual(app.resolve_effective_gemini_fps('auto', 599.9), 1.0)
  self.assertEqual(app.resolve_effective_gemini_fps('auto', 600.0), 0.5)
  self.assertEqual(app.resolve_effective_gemini_fps('auto', 780.0), 0.5)
  with self.assertRaises(ValueError):
   app.normalize_gemini_fps('bad-fps')

  # 1) Short video (300s < 600s) with gemini_fps='auto' -> freezes fps=1.0
  with contextlib.redirect_stdout(io.StringIO()):
   short_res = app.start(offline=True, gemini_fps='auto')
  short_job = app.job_path(short_res['id'])
  short_jdata = app.read(short_job / 'job.json')
  self.assertEqual(short_jdata['gemini_fps'], 1.0)
  self.assertEqual(short_jdata['gemini_fps_policy'], 'auto')
  self.assertIn('--gemini-fps auto', short_jdata['cli_command'])
  _, short_bundle = app.engine.load_run(app.run_path(short_job))
  self.assertEqual(short_bundle['plan']['config']['fps'], 1.0)

  # 2) Long video (650s >= 600s) with gemini_fps='auto' -> freezes fps=0.5
  import hashlib
  card, audit = fixture()
  card['duration_sec'] = 650.0
  card_bytes = (json.dumps(card) + '\n').encode()
  audit['language_review'] = {
   'reviewed_card_sha256': hashlib.sha256(card_bytes).hexdigest(),
   'reviewed_rubric_sha256': rubric_digest(audit),
  }
  long_zip = self.root / 'inbox/reviewed_long.zip'
  with zipfile.ZipFile(long_zip, 'w') as z:
   z.writestr('final/video.mp4', b'MOCK_LONG_VIDEO')
   z.writestr('final/questions.bilingual.json', card_bytes)
   z.writestr('final/questions.json', json.dumps(english_card(card)))
   z.writestr('final/audit.production.json', json.dumps(audit))
  with patch.object(app.engine, 'probe', return_value=dict(duration=650.0, width=1280, height=720, start=0, audio=False)):
   with contextlib.redirect_stdout(io.StringIO()):
    long_res = app.start(source=long_zip, offline=True, gemini_fps='auto')
  long_job = app.job_path(long_res['id'])
  long_jdata = app.read(long_job / 'job.json')
  self.assertEqual(long_jdata['gemini_fps'], 0.5)
  self.assertEqual(long_jdata['gemini_fps_policy'], 'auto')
  self.assertIn('--gemini-fps auto', long_jdata['cli_command'])
  _, long_bundle = app.engine.load_run(app.run_path(long_job))
  self.assertEqual(long_bundle['plan']['config']['fps'], 0.5)

if __name__=='__main__':unittest.main()

class EncodingTest(unittest.TestCase):
 def test_status_writer_explicit_utf8_under_windows_locale(self):
  original=Path.write_text
  def windows_default(path,text,encoding=None,**kwargs):
   return original(path,text,encoding=encoding or 'gbk',**kwargs)
  with tempfile.TemporaryDirectory() as directory, patch.object(Path,'write_text',windows_default):
   path=Path(directory)/'job.json'
   app.save(path,{'input_filename':'reviewer_文化与政治_024.zip'})
   self.assertEqual(app.read(path)['input_filename'],'reviewer_文化与政治_024.zip')

class RunVersionTest(unittest.TestCase):
 def test_run_version_selection_and_escape_guard(self):
  with tempfile.TemporaryDirectory() as directory:
   job=Path(directory)
   app.save(job/'job.json',{'run_directory':'run-compressed-v2'})
   self.assertEqual(app.run_path(job),job/'run-compressed-v2')
   app.save(job/'job.json',{'run_directory':'../outside'})
   with self.assertRaises(ValueError):app.run_path(job)
 def test_crf_option(self):
  args=app.engine.parser().parse_args(['prepare','--case-dir','a','--review-folder','b','--run-dir','c','--base-url','https://mock.invalid','--judge-model','judge','--transcode','--crf','27'])
  self.assertEqual(args.crf,27)

class CarbonRouteTest(unittest.TestCase):
 def test_default_carbon_runs_with_old_gateway_and_skips_stale_team_route(self):
  selected=['gemini-4-argon','gemini-4-carbon','gemini-4-neon']
  with tempfile.TemporaryDirectory() as directory:
   root=Path(directory)
   app.save(root/'run.json',{'result_dir':'results'})
   def freeze(route):
    app.save(root/'results/plan.json',{'config':{'model_routes':{'gemini-4-carbon':route}}})
   freeze({'base_url':'https://api.example.invalid','key_env':'GEMINI_API_KEY'})
   self.assertEqual(app.models_for_resume(root,selected),selected)
   freeze({'base_url':'http://gateway.example.invalid:18620/v1beta','key_env':'NEON_API_KEY'})
   with contextlib.redirect_stdout(io.StringIO()):
    self.assertEqual(app.models_for_resume(root,selected),['gemini-4-argon','gemini-4-neon'])
