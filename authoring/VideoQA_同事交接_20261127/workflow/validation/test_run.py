"""Offline orchestration tests. Temporary inputs and fake network only."""
import contextlib
import copy
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import zipfile

import run as workflow
from test_protocol_v3 import fixture
from import_edits import english_card


class FakeClient:
    def __init__(self, fail=False):
        self.fail = fail
        self.calls = []
        self.lock = threading.Lock()
        self.active = self.peak = 0

    def request(self, path, body):
        with self.lock:
            self.calls.append((path, copy.deepcopy(body)))
            self.active += 1; self.peak = max(self.peak, self.active)
        time.sleep(.005)
        with self.lock: self.active -= 1
        if self.fail:
            raise RuntimeError('Gemini HTTP 503')
        if path.startswith('/v1beta/models/'):
            payload = json.loads(body['contents'][0]['parts'][1]['text'].split('INPUT DATA:\n')[1])
            answer = 'Actual generated answer for '+payload['question']
            return {'modelVersion': path.split('/models/')[1].split(':')[0], 'candidates': [{'finishReason': 'STOP', 'content': {'parts': [{'text': json.dumps({'answer_text': answer})}]}}]}, {}
        payload = json.loads(body['messages'][0]['content'].split('INPUT DATA:\n')[1])
        verdict = 'incorrect' if 'Q1?' in payload['question'] else 'correct'
        grade = {'verdict': verdict, 'reason': 'Mock result', 'matched_claims': [], 'missing_claims': [], 'contradictions': []}
        return {'model': 'test-judge', 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(grade)}}]}, {}


class OrchestrationTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='videoqa-scripted-test-'); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.case = self.root/'case'; self.case.mkdir()
        self.review = self.root/'review'; self.review.mkdir()
        card, audit = fixture()
        workflow.save(self.review/'questions.bilingual.json', card)
        workflow.save(self.review/'audit.production.json', audit)
        with zipfile.ZipFile(self.case/'example_video_VideoQA.zip','w') as archive:
            archive.writestr('video.mp4', b'MOCK_VIDEO')
            archive.writestr('questions.json', json.dumps(english_card(card)))
        self.run_dir = self.root/'run'

    def prepare(self, *extra):
        args = workflow.parser().parse_args(['prepare','--case-dir',str(self.case),'--review-folder',str(self.review),
            '--run-dir',str(self.run_dir),'--base-url','https://mock.invalid','--judge-model','test-judge',*extra])
        with patch.object(workflow,'probe',return_value={'duration':300,'width':1280,'height':720,'start':0,'audio':False}), patch.object(workflow,'derive_media',side_effect=lambda source,target,cutoff,*x:target.write_bytes(('MOCK_PREFIX_'+str(cutoff)).encode())):
            return workflow.prepare(args)

    def execute(self, client):
        with contextlib.redirect_stdout(io.StringIO()):
            return workflow.execute(self.run_dir, client=client)

    def test_prepare_freezes_relative_inputs_and_counts(self):
        result = self.prepare()
        self.assertEqual(result['solver_calls_at_two_rounds'],72)
        self.assertEqual(result['request_budget_including_judge'],360)
        manifest,bundle = workflow.load_run(self.run_dir)
        self.assertEqual(bundle['plan']['instances_per_round'],12)
        self.assertEqual(set(bundle['media']),{'full','10','30'})
        self.assertTrue((self.run_dir/'status.html').exists())
        relocated = self.root/'relocated'; shutil.copytree(self.run_dir,relocated)
        self.assertEqual(workflow.load_run(relocated)[1]['plan'],bundle['plan'])

    def test_parallel_early_stop_no_reference_leakage_and_idempotent_resume(self):
        self.prepare('--models','gemini-4-argon','gemini-4-carbon')
        client = FakeClient(); result = self.execute(client)
        self.assertEqual(result['requests'],96) # 2 models * 2 rounds * 12 instances * (solver+judge)
        self.assertGreater(client.peak,1); self.assertLessEqual(client.peak,4)
        manifest,bundle = workflow.load_run(self.run_dir)
        self.assertEqual(len(bundle['records']),48)
        for path,body in client.calls:
            if not path.startswith('/v1beta/models/'): continue
            payload = json.loads(body['contents'][0]['parts'][1]['text'].split('INPUT DATA:\n')[1])
            text = json.dumps(payload)
            for secret in ['REFERENCE_ONLY_FACT','AUTHOR_ONLY_EVIDENCE','不可传给求解者']:
                self.assertNotIn(secret,text)
            for prior in payload['prior_generated_turns']:
                self.assertTrue(prior['answer_text'].startswith('Actual generated answer'))
        summary = workflow.read(self.run_dir/'summary.json')
        self.assertEqual(summary['verified_gate'],'undetermined')
        self.assertEqual(summary['models'][0]['human_review_pending'],2)
        resumed = FakeClient(); self.assertEqual(self.execute(resumed)['requests'],96)
        self.assertEqual(resumed.calls,[])

    def test_human_corrections_resume_additional_rounds(self):
        self.prepare('--models','gemini-4-argon')
        self.execute(FakeClient())
        manifest,bundle = workflow.load_run(self.run_dir)
        records = bundle['records']
        for record in records.values():
            if record['question_id'] == 'Q1':
                record['human_review'] = {**record['grade'], 'source':'human', 'reviewer':'Test reviewer', 'verdict':'correct'}
        workflow.save(self.run_dir/manifest['result_dir']/'records.json', records)
        client = FakeClient(); result = self.execute(client)
        self.assertEqual(result['requests'],96)
        self.assertEqual(len(client.calls),48)
        rounds = {r['round'] for r in workflow.load_run(self.run_dir)[1]['records'].values()}
        self.assertEqual(rounds,{1,2,3,4})

    def test_resolved_uncertain_response_resumes_without_replaying_solver(self):
        self.prepare('--models','gemini-4-argon','--workers','1')
        manifest,bundle = workflow.load_run(self.run_dir)
        client = FakeClient()
        bounded = workflow.BudgetClient(client, self.run_dir, bundle['plan']['config']['max_requests'])
        runner = workflow.ConcurrentRunner(bounded, bundle['plan']['config'], [bundle], self.run_dir/'results', lambda r:None)
        call = next(c for c in bundle['plan']['calls'] if c['model']=='gemini-4-argon' and c['round']==1 and c['question_id']=='Q1')
        with contextlib.redirect_stdout(io.StringIO()): runner.solve(bundle,call)
        record = bundle['records'][call['call_id']]
        record['grade']['verdict'] = 'uncertain'
        record['human_review'] = {**record['grade'], 'source':'human', 'reviewer':'Test reviewer', 'verdict':'correct'}
        workflow.save(self.run_dir/manifest['result_dir']/'records.json',bundle['records'])
        resumed = FakeClient(); result = self.execute(resumed)
        self.assertEqual(result['requests'],72) # Round 1 complete, then two complete failed rounds.
        self.assertEqual(len(resumed.calls),70) # The resolved initial solver and judge are not replayed.
        self.assertEqual(workflow.load_run(self.run_dir)[1]['records'][call['call_id']]['grade']['verdict'],'uncertain')

    def test_compact_status_contains_per_model_counts_under_active_lock(self):
        self.prepare('--models','gemini-4-argon')
        self.execute(FakeClient())
        with workflow.run_lock(self.run_dir): result = workflow.status(self.run_dir)
        self.assertEqual(len(result['models']),3)
        argon = result['models'][0]
        self.assertEqual(argon['completed_rounds'],2)
        self.assertEqual(argon['success_rounds'],0)
        self.assertEqual(argon['failure_rounds'],2)
        self.assertEqual(argon['human_review_pending'],2)
        self.assertEqual(argon['identity_status'],'unresolved')
        self.assertEqual(result['exception_count'],2)
        self.assertEqual(len(result['exception_call_ids']),2)
        self.assertTrue((self.run_dir/'summary.json').exists())
        self.assertNotIn('rounds', workflow.read(self.run_dir/'summary.json')['models'][0])

    def test_changed_prompt_blocks_resume_before_network(self):
        self.prepare()
        client = FakeClient()
        with patch.object(workflow.protocol, 'SOLVER_PROMPT', 'Changed prompt'):
            with self.assertRaisesRegex(ValueError,'prompt differs'):
                self.execute(client)
        self.assertEqual(client.calls, [])

    def test_uncertain_human_override_cannot_fall_back_to_automatic_failure(self):
        self.prepare('--models','gemini-4-argon')
        self.execute(FakeClient())
        manifest,bundle = workflow.load_run(self.run_dir)
        for record in bundle['records'].values():
            if record['question_id'] == 'Q1':
                record['human_review'] = {**record['grade'], 'source':'human', 'reviewer':'Test reviewer', 'verdict':'uncertain'}
        workflow.save(self.run_dir/manifest['result_dir']/'records.json', bundle['records'])
        report = workflow.protocol.summarize(bundle['plan'], bundle['records'])
        self.assertFalse(workflow.ConcurrentRunner.spending_decided(report['models'][0]))
        client = FakeClient()
        with self.assertRaisesRegex(ValueError,'human review requires reconciliation'):
            self.execute(client)
        self.assertEqual(client.calls,[])

    def test_failed_request_not_wrong_or_rebilled(self):
        self.prepare('--models','gemini-4-argon','--workers','1')
        client = FakeClient(fail=True); result = self.execute(client)
        self.assertEqual(result['state'],'blocked'); self.assertEqual(result['requests'],1)
        self.assertEqual(result['auto_gate'],'undetermined')
        fresh = FakeClient()
        with self.assertRaisesRegex(ValueError,'reconciliation'):
            self.execute(fresh)
        self.assertEqual(fresh.calls,[])

    def test_budget_is_cumulative_and_persisted_before_failure(self):
        self.prepare('--models','gemini-4-argon','--workers','1','--max-requests','3')
        result = self.execute(FakeClient())
        self.assertEqual(result['state'],'blocked'); self.assertEqual(result['requests'],3)
        self.assertEqual(workflow.read(self.run_dir/'budget.json')['requests'],3)
        wrapper = workflow.BudgetClient(FakeClient(),self.run_dir,3)
        with self.assertRaisesRegex(RuntimeError,'budget'):
            wrapper.request('/fake',{})

    def test_changed_source_and_second_process_are_blocked(self):
        self.prepare()
        with workflow.run_lock(self.run_dir):
            with self.assertRaisesRegex(ValueError,'lock'):
                with workflow.run_lock(self.run_dir): pass
        (self.run_dir/'source/video.mp4').write_bytes(b'CHANGED')
        with self.assertRaisesRegex(ValueError,'video changed'):
            self.execute(FakeClient())

    def test_changed_manifest_media_cannot_bypass_plan(self):
        self.prepare()
        manifest = workflow.read(self.run_dir/'run.json')
        media = self.run_dir/manifest['media']['full']['path']; media.write_bytes(b'REPLACED')
        manifest['media']['full']['sha256'] = workflow.sha(media)
        manifest['media']['full']['bytes'] = media.stat().st_size
        workflow.save(self.run_dir/'run.json',manifest)
        with self.assertRaisesRegex(ValueError,'Derived media metadata'):
            self.execute(FakeClient())

    def test_card_projection_mismatch_rejected_before_directory_creation(self):
        path = self.review/'questions.bilingual.json'; card = workflow.read(path)
        card['questions'][0]['question_text'] = 'Changed question?'; workflow.save(path,card)
        with self.assertRaisesRegex(ValueError,'does not match'):
            self.prepare()
        self.assertFalse(self.run_dir.exists())

    def test_request_budget_has_no_secrets(self):
        self.prepare()
        for file in ['run.json','budget.json']:
            self.assertNotIn('api_key',(self.run_dir/file).read_text())
        plan = workflow.read(self.run_dir/'results/example_video/plan.json')
        self.assertEqual(plan['config']['identity_verified'],False)
        self.assertEqual(plan['config']['solver_identity_policy'],'strict')

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'ffmpeg required')
    def test_real_prefix_has_no_later_video_frames(self):
        source = self.root/'tiny.mp4'; target = self.root/'prefix.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=128x72:rate=10:duration=2',
            '-f','lavfi','-i','sine=frequency=400:duration=2','-c:v','libx264','-c:a','aac','-shortest',str(source)],check=True)
        workflow.derive_media(source,target,.55,False,True)
        self.assertLess(workflow.probe(target)['duration'],.7)


if __name__ == '__main__': unittest.main()
