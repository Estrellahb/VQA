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
        def derive(source, target, cutoff, *rest, **options):
            target.write_bytes(f'MOCK_PREFIX_{cutoff}'.encode())
            return 'copy' if cutoff is None else 'libx264'
        with patch.object(workflow,'probe',return_value={'duration':300,'width':1280,'height':720,'start':0,'audio':False}), patch.object(workflow,'derive_media',side_effect=derive):
            return workflow.prepare(args)

    def test_automatic_transport_checks_size_and_preserves_frozen_source(self):
        routes = self.root/'routes.json'
        workflow.save(routes, {'gemini-4-neon': {'base_url':'https://mock.invalid', 'protocol':'gemini_native',
                                                 'key_env':'MOCK_KEY', 'max_request_bytes':1048584}})
        args = workflow.parser().parse_args(['prepare','--case-dir',str(self.case),'--review-folder',str(self.review),
            '--run-dir',str(self.run_dir),'--base-url','https://mock.invalid','--judge-model','test-judge',
            '--routes',str(routes),'--auto-transport'])
        metadata = {'duration':300,'width':1280,'height':720,'start':0,'audio':False}
        def transport(source,target,cutoff,meta,limit,*,video_accel):
            self.assertEqual(source.read_bytes(),b'MOCK_VIDEO')
            self.assertIsNone(cutoff)
            self.assertEqual(limit,6)
            target.write_bytes(b'ok')
            return {'mode':'automatic_size_cap','byte_limit':limit,'encoder':'h264_nvenc'}
        def derive(source, target, *rest, **options):
            target.write_bytes(b'clip')
            return 'libx264'
        with patch.object(workflow,'probe',return_value=metadata), patch.object(workflow,'derive_media',side_effect=derive), patch.object(workflow,'prepare_transport',side_effect=transport) as auto:
            workflow.prepare(args)
        auto.assert_called_once()
        manifest,bundle=workflow.load_run(self.run_dir)
        self.assertEqual((self.run_dir/'source/video.mp4').read_bytes(),b'MOCK_VIDEO')
        self.assertEqual(manifest['media']['full']['transport']['byte_limit'],6)
        self.assertEqual(manifest['media']['full']['encoder'],'h264_nvenc')
        self.assertEqual(manifest['media']['full']['transport']['encoder'],'h264_nvenc')
        self.assertEqual(manifest['media']['10']['encoder'],'libx264')
        self.assertTrue(all('transport' not in item for key,item in manifest['media'].items() if key!='full'))

    def test_automatic_transport_holds_low_similarity_copy(self):
        source,target=self.root/'video.mp4',self.root/'out.mp4'
        source.write_bytes(b'original')
        meta={'duration':300,'width':1280,'height':720,'start':0,'audio':False}
        def derive(source, target, *rest, **options):
            target.write_bytes(b'clip')
            return 'libx264'
        with patch.object(workflow,'derive_media',side_effect=derive), patch.object(workflow,'probe',return_value=meta), patch.object(workflow,'transport_similarity',return_value=.8):
            with self.assertRaisesRegex(ValueError,'画质抽样'):
                workflow.prepare_transport(source,target,None,meta,10*1024**2)
        self.assertFalse(target.exists())
        self.assertEqual(source.read_bytes(),b'original')

    def test_auto_transport_retries_libx264_low_ssim_with_high_quality_profile(self):
        source, target = self.root/'video.mp4', self.root/'out.mp4'
        source.write_bytes(b'original')
        metadata = {'duration': 307, 'width': 1280, 'height': 720, 'start': 0, 'audio': True}
        byte_limit = 23 * 1024**2
        calls = []
        def derive(src, staged, cutoff, transcode, has_audio, crf, max_kbps, **options):
            calls.append((crf, max_kbps, options.get('x264_preset', 'fast'), options.get('audio_kbps', 96)))
            staged.write_bytes(b'x' * (1024**2))
            return 'libx264'
        with patch.object(workflow, 'derive_media', side_effect=derive), \
             patch.object(workflow, 'probe', return_value=metadata), \
             patch.object(workflow, 'transport_similarity', side_effect=[.9294, .9365]):
            report = workflow.prepare_transport(source, target, 307, metadata, byte_limit, video_accel='cpu')
        self.assertEqual(len(calls), 2)
        self.assertEqual((calls[0][0], calls[0][2], calls[0][3]), (25, 'fast', 96))
        self.assertEqual((calls[1][0], calls[1][2], calls[1][3]), (22, 'slow', 64))
        self.assertGreater(calls[1][1], calls[0][1])
        self.assertEqual(report['sample_ssim'], .9365)
        self.assertEqual(report['max_video_kbps'], calls[1][1])
        self.assertTrue(target.exists())

    def test_auto_transport_escalates_to_two_pass_ssim_after_1pass_hq_failure(self):
        source, target = self.root/'video.mp4', self.root/'out_2p.mp4'
        source.write_bytes(b'original')
        metadata = {'duration': 343, 'width': 1280, 'height': 720, 'start': 0, 'audio': True}
        byte_limit = 23 * 1024**2
        calls = []
        def derive(src, staged, cutoff, transcode, has_audio, crf, max_kbps, **options):
            calls.append((crf, max_kbps, options.get('x264_preset', 'fast'), options.get('audio_kbps', 96), options.get('x264_tune'), options.get('two_pass', False)))
            staged.write_bytes(b'x' * (1024**2))
            return 'libx264'
        with patch.object(workflow, 'derive_media', side_effect=derive), \
             patch.object(workflow, 'probe', return_value=metadata), \
             patch.object(workflow, 'transport_similarity', side_effect=[.9199, .9237, .9385]):
            report = workflow.prepare_transport(source, target, 343, metadata, byte_limit, video_accel='cpu')
        self.assertEqual(len(calls), 3)
        self.assertEqual((calls[2][2], calls[2][3], calls[2][4], calls[2][5]), ('slow', 64, 'ssim', True))
        self.assertGreaterEqual(calls[2][1], calls[1][1])
        self.assertEqual(report['sample_ssim'], .9385)
        self.assertTrue(target.exists())

    def test_derive_media_two_pass_ssim_emits_pass1_and_pass2_commands(self):
        source, target = self.root/'video.mp4', self.root/'out_2p_cmd.mp4'
        source.write_bytes(b'original')
        seen = []
        def fake_run(cmd, **kw):
            seen.append(cmd)
            if '-pass' in cmd and cmd[cmd.index('-pass') + 1] == '2':
                Path(cmd[-1]).write_bytes(b'mp4bytes')
        with patch.object(workflow.subprocess, 'run', side_effect=fake_run):
            enc = workflow.derive_media(source, target, None, True, True, 22, 470,
                                        video_accel='cpu', x264_preset='slow', audio_kbps=64,
                                        x264_tune='ssim', two_pass=True)
        self.assertEqual(enc, 'libx264')
        self.assertEqual(len(seen), 2)
        self.assertIn('-tune', seen[0]); self.assertEqual(seen[0][seen[0].index('-tune') + 1], 'ssim')
        self.assertEqual(seen[0][seen[0].index('-pass') + 1], '1')
        self.assertEqual(seen[1][seen[1].index('-pass') + 1], '2')
        self.assertEqual(seen[1][seen[1].index('-b:a') + 1], '64k')
        self.assertTrue(target.exists())

    def test_auto_transport_hq_retry_still_enforces_size_and_ssim_gates(self):
        source, target = self.root/'video.mp4', self.root/'out_fail.mp4'
        source.write_bytes(b'original')
        metadata = {'duration': 10, 'width': 1280, 'height': 720, 'start': 0, 'audio': True}
        byte_limit = 1024**2
        attempt = {'n': 0}
        def derive(src, staged, *rest, **options):
            attempt['n'] += 1
            staged.write_bytes(b'x' * (byte_limit + 1 if attempt['n'] == 2 else 1024))
            return 'libx264'
        with patch.object(workflow, 'derive_media', side_effect=derive), \
             patch.object(workflow, 'probe', return_value=metadata), \
             patch.object(workflow, 'transport_similarity', return_value=.9294):
            with self.assertRaisesRegex(ValueError, '超过视频体积上限'):
                workflow.prepare_transport(source, target, 10, metadata, byte_limit, video_accel='cpu')
        self.assertEqual(attempt['n'], 2)
        self.assertFalse(target.exists())

    def test_auto_transport_retries_nvenc_size_and_ssim_failure_with_cpu(self):
        source, target = self.root/'video.mp4', self.root/'out.mp4'
        metadata = {'duration': 10, 'width': 1280, 'height': 720, 'start': 0, 'audio': False}
        byte_limit = 1024**2
        for oversized in (True, False):
            with self.subTest(oversized=oversized):
                def derive(source, staged, *rest, video_accel, **options):
                    if video_accel == 'auto':
                        staged.write_bytes(b'0' * (byte_limit + 1) if oversized else b'gpu')
                        return 'h264_nvenc'
                    staged.write_bytes(b'cpu')
                    return 'libx264'

                with patch.object(workflow, 'derive_media', side_effect=derive) as encode, \
                     patch.object(workflow, 'probe', return_value=metadata), \
                     patch.object(workflow, 'transport_similarity', side_effect=[.96] if oversized else [.8, .96]):
                    report = workflow.prepare_transport(source, target, None, metadata, byte_limit, video_accel='auto')
                self.assertEqual([call.kwargs['video_accel'] for call in encode.call_args_list], ['auto', 'cpu'])
                self.assertEqual(report['encoder'], 'libx264')
                self.assertEqual(report['sample_ssim'], .96)
                self.assertEqual(target.read_bytes(), b'cpu')

    def test_auto_retries_failed_nvenc_encode_without_publishing_partial_output(self):
        source, target = self.root/'video.mp4', self.root/'prefix.mp4'
        metadata = {'width': 1280, 'height': 720}
        def transcode(command, **options):
            staged = Path(command[-1])
            if 'h264_nvenc' in command:
                staged.write_bytes(b'partial')
                raise subprocess.CalledProcessError(1, command, stderr='NVENC unavailable')
            self.assertFalse(staged.exists())
            self.assertFalse(target.exists())
            staged.write_bytes(b'cpu')

        with patch.object(workflow, 'nvenc_available', return_value=True), \
             patch.object(workflow.subprocess, 'run', side_effect=transcode) as process:
            encoder = workflow.derive_media(source, target, None, True, False,
                                            video_accel='auto', source_metadata=metadata)
        self.assertEqual(encoder, 'libx264')
        self.assertEqual(target.read_bytes(), b'cpu')
        commands = [call.args[0] for call in process.call_args_list]
        self.assertEqual([command[command.index('-c:v') + 1] for command in commands], ['h264_nvenc', 'libx264'])
        self.assertIn('-hwaccel', commands[0])
        self.assertNotIn('-hwaccel', commands[1])

    def test_transport_normalization_rechecks_output_start(self):
        args = workflow.parser().parse_args(['prepare', '--case-dir', str(self.case), '--review-folder', str(self.review),
            '--run-dir', str(self.run_dir), '--base-url', 'https://mock.invalid', '--judge-model', 'test-judge',
            '--transcode', '--normalize-small-start'])
        metadata = {'duration': 300, 'width': 1280, 'height': 720, 'start': .043, 'audio': True}
        with patch.object(workflow, 'probe', return_value=metadata), patch.object(workflow, 'derive_media'):
            with self.assertRaisesRegex(ValueError, 'Normalized transport timeline'):
                workflow.prepare(args)
        args.run_dir = self.root/'different-run'
        metadata['start'] = .06
        with patch.object(workflow, 'probe', return_value=metadata), patch.object(workflow, 'derive_media') as derive:
            with self.assertRaisesRegex(ValueError, 'Video timeline mismatch'):
                workflow.prepare(args)
            derive.assert_not_called()

    def test_paused_carbon_error_is_preserved_and_does_not_block_selected_models(self):
        self.prepare()
        manifest, bundle = workflow.load_run(self.run_dir)
        plan = bundle['plan']
        carbon = next(call for call in plan['calls'] if call['model'] == 'gemini-4-carbon')
        records_path = self.run_dir / manifest['result_dir'] / 'records.json'
        failed = {carbon['call_id']: {'status': 'error', 'error': 'Gemini HTTP 404'}}
        workflow.save(records_path, failed)
        selected = ('gemini-4-argon', 'gemini-4-neon')
        all_models = workflow.ConcurrentRunner(None, plan['config'], [bundle], self.run_dir/'results', lambda _: None)
        self.assertIn(carbon['call_id'], all_models.resume_blocks[bundle['name']]['gemini-4-carbon'])
        with patch.object(all_models, 'solve', return_value=None) as solve, contextlib.redirect_stdout(io.StringIO()):
            all_models.video_round(bundle)
        self.assertEqual({call.args[1]['model'] for call in solve.call_args_list}, set(plan['models']))
        self.assertNotIn(carbon['call_id'], {call.args[1]['call_id'] for call in solve.call_args_list})
        self.assertTrue(all_models.has_gaps)
        self.assertFalse(all_models.stop_event.is_set())
        runner = workflow.ConcurrentRunner(None, plan['config'], [bundle], self.run_dir/'results',
                                           lambda _: None, execution_models=selected)
        with patch.object(runner, 'solve', return_value=None) as solve:
            runner.video_round(bundle)
        self.assertEqual({call.args[1]['model'] for call in solve.call_args_list}, set(selected))
        self.assertEqual(workflow.read(records_path), failed)
        self.assertEqual(workflow.protocol.summarize(plan, failed)['verified_gate'], 'undetermined')

    def test_snapshot_replace_retries_windows_sharing_violation(self):
        source, target = self.root/'source', self.root/'target'
        source.write_text('snapshot', encoding='utf-8')
        original = Path.replace
        blocked = PermissionError('sharing violation')
        blocked.winerror = 32
        attempts = iter((False, True))
        def replace(path, destination):
            if not next(attempts):
                raise blocked
            return original(path, destination)
        with patch.object(Path, 'replace', replace):
            workflow.replace_snapshot(source, target)
        self.assertEqual(target.read_text(encoding='utf-8'), 'snapshot')

    def test_failed_judge_recovery_consumes_authorization_and_saves_transport_error(self):
        record = {'recovery_authorized': {'action': 'retry_missing_judge_once'}}
        error = RuntimeError('Gemini HTTP 401')
        error.transport_details = {'http_status': 401, 'request_id': 'offline-example'}
        runner = workflow.ConcurrentRunner.__new__(workflow.ConcurrentRunner)
        with patch.object(runner, 'persist') as persist, patch.object(runner, 'grade', side_effect=error):
            with self.assertRaises(RuntimeError):
                runner.recover_grade({}, {}, record, [])
        self.assertEqual(persist.call_count, 2)
        self.assertNotIn('recovery_authorized', record)
        self.assertEqual(record['judge_error'], 'Gemini HTTP 401')
        self.assertEqual(record['judge_transport_error'], error.transport_details)
        self.assertIn('failed_at', record['recovery_attempt'])

    def test_manual_retry_archives_errors_and_preserves_answers_and_budget(self):
        from reconcile_solver import prepare_manual_retry
        self.prepare()
        manifest, bundle = workflow.load_run(self.run_dir)
        calls = [c for c in bundle['plan']['calls'] if c['model'] == 'gemini-4-argon'][:4]
        failed, missing_grade, unknown, graded = [c['call_id'] for c in calls]
        bundle['records'].update({
            failed: {'status': 'error', 'error': 'Gemini HTTP 401'},
            missing_grade: {'status': 'ok', 'answer_text': 'saved', 'answer_sha256': 'digest',
                            'solver_raw': {'responseId': 'existing'}, 'judge_error': 'Gemini HTTP 400'},
            unknown: {'status': 'running', 'solver_request': {'contents': []}},
            graded: {'status': 'ok', 'grade': {'verdict': 'incorrect'}},
        })
        budget_before = workflow.read(self.run_dir/'budget.json')
        selected = ['gemini-4-argon']
        counts = prepare_manual_retry(self.run_dir, manifest, bundle, selected)
        self.assertEqual(counts, {'solver': 1, 'judge': 1})
        records = bundle['records']
        self.assertNotIn(failed, records)
        self.assertEqual(records[missing_grade]['solver_raw'], {'responseId': 'existing'})
        self.assertEqual(records[missing_grade]['recovery_authorized']['action'], 'retry_missing_judge_once')
        self.assertEqual(records[unknown]['status'], 'running')
        self.assertEqual(records[graded]['grade']['verdict'], 'incorrect')
        self.assertEqual(workflow.read(self.run_dir/'budget.json'), budget_before)
        self.assertEqual(len(list((self.run_dir/'failed_attempts').glob('resume-*/*.json'))), 2)
        self.assertEqual(prepare_manual_retry(self.run_dir, manifest, bundle, selected), {'solver': 0, 'judge': 0})

    def test_independent_calls_continue_after_timeout_and_resume_only_gaps(self):
        self.prepare('--models', 'gemini-4-argon')
        class Unstable(FakeClient):
            def __init__(self):
                super().__init__()
                self.fail_once = {'solver', 'judge'}
            def request(self, path, body):
                stage = 'solver' if path.startswith('/v1beta') else 'judge'
                with self.lock:
                    if stage in self.fail_once:
                        self.fail_once.remove(stage)
                        raise TimeoutError('temporary')
                return super().request(path, body)
        with contextlib.redirect_stdout(io.StringIO()):
            first = workflow.execute(self.run_dir, client=Unstable())
        manifest, bundle = workflow.load_run(self.run_dir)
        records = bundle['records']
        failed = [cid for cid, row in records.items() if row['status'] == 'error']
        completed = {cid: row for cid, row in records.items() if row.get('grade')}
        ungraded = {cid: row['solver_raw'] for cid, row in records.items() if row.get('judge_error')}
        self.assertEqual(first['state'], 'partial')
        self.assertEqual(len(ungraded), 1)
        self.assertEqual(len(failed), 1)
        self.assertGreater(len(completed), 1)
        self.assertEqual({row['round'] for row in records.values()}, {1})
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.execute(self.run_dir, client=FakeClient(), retry_failures=True)
        after = workflow.load_run(self.run_dir)[1]['records']
        self.assertIn('grade', after[failed[0]])
        self.assertEqual({row['round'] for row in after.values()}, {1, 2})
        self.assertEqual({cid: after[cid] for cid in completed}, completed)
        for cid, raw in ungraded.items():
            self.assertEqual(after[cid]['solver_raw'], raw)
            self.assertIn('grade', after[cid])

    def test_two_passing_rounds_do_not_restart_a_partially_attempted_third(self):
        self.prepare('--models', 'gemini-4-argon')
        self.execute(FakeClient())
        manifest, bundle = workflow.load_run(self.run_dir)
        plan = bundle['plan']
        self.assertEqual({row['round'] for row in bundle['records'].values()}, {1, 2})
        third = next(call for call in plan['calls'] if call['model'] == 'gemini-4-argon' and call['round'] == 3)
        bundle['records'][third['call_id']] = {**third, 'plan_id': plan['plan_id'], 'status': 'error', 'error': 'Network timeout'}
        workflow.save(self.run_dir/manifest['result_dir']/'records.json', bundle['records'])
        resumed = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.execute(self.run_dir, client=resumed, retry_failures=True)
        self.assertEqual(resumed.calls, [])

    def test_operator_stop_saves_inflight_answer_and_defers_judge(self):
        self.prepare('--models', 'gemini-4-argon', '--workers', '1')
        marker = self.root/'operator-stop'
        class StopOnAnswer(FakeClient):
            def request(self, path, body):
                response = super().request(path, body)
                marker.touch()
                return response
        client = StopOnAnswer()
        with contextlib.redirect_stdout(io.StringIO()):
            result = workflow.execute(self.run_dir, client=client, stop_file=marker)
        self.assertEqual(result['state'], 'stopped')
        self.assertEqual(result['requests'], 1)
        self.assertEqual(len(client.calls), 1)
        record = next(iter(workflow.load_run(self.run_dir)[1]['records'].values()))
        self.assertEqual(record['status'], 'ok')
        self.assertTrue(record['solver_raw'])
        self.assertNotIn('grade', record)

    def test_truncated_judge_retries_twice_then_uses_fallback_once(self):
        self.prepare('--models', 'gemini-4-argon', '--workers', '1')
        _, bundle = workflow.load_run(self.run_dir)
        models = []
        class TruncatedJudge(FakeClient):
            def request(self, path, body):
                if path == '/v1/chat/completions':
                    models.append(body['model'])
                    if len(models) <= 3:
                        return {'model': body['model'], 'choices':[{'finish_reason':'length'}]}, {}
                return super().request(path, body)
        bounded = workflow.BudgetClient(TruncatedJudge(), self.run_dir, 600)
        runner = workflow.ConcurrentRunner(bounded, bundle['plan']['config'], [bundle], self.run_dir/'results',
                                           lambda _: None, judge_fallback_model='gemini-3.7-flash')
        call = bundle['plan']['calls'][0]
        with contextlib.redirect_stdout(io.StringIO()):
            runner.solve(bundle, call)
        record = workflow.load_run(self.run_dir)[1]['records'][call['call_id']]
        self.assertEqual(models, ['test-judge'] * 3 + ['gemini-3.7-flash'])
        self.assertEqual(bounded.usage['requests'], 5)
        self.assertEqual(record['grade']['model'], 'gemini-3.7-flash')
        self.assertEqual(record['grade']['verdict'], 'incorrect')
        self.assertEqual([a['response']['choices'][0]['finish_reason'] for a in record['judge_attempts']],
                         ['length', 'length', 'length', 'stop'])
        self.assertTrue(record['solver_raw'])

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
        self.assertEqual(argon['identity_status'],'requested')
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
        client = FakeClient(fail=True)
        result = self.execute(client)
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(result['requests'], 1)
        self.assertEqual(result['auto_gate'], 'undetermined')
        _, bundle = workflow.load_run(self.run_dir)
        failed_id, failure = next(iter(bundle['records'].items()))
        self.execute(FakeClient())
        after = workflow.load_run(self.run_dir)[1]['records']
        self.assertEqual(after[failed_id], failure)
        self.assertGreater(len(after), 1)

    def test_judge_saturation_warns_and_solvers_keep_saving(self):
        self.prepare('--models', 'gemini-4-argon', '--workers', '1')
        class SaturatedJudge(FakeClient):
            judge_calls = 0
            def request(self, path, body):
                if path == '/v1/chat/completions':
                    self.judge_calls += 1
                    error = RuntimeError('Gemini HTTP 400')
                    error.transport_details = {'http_status': 400, 'error_body': '{"code":"upstream_rate_limit"}'}
                    raise error
                return super().request(path, body)
        client = SaturatedJudge()
        result = self.execute(client)
        self.assertEqual(result['state'], 'partial')
        self.assertEqual(client.judge_calls, 1)
        _, bundle = workflow.load_run(self.run_dir)
        self.assertEqual(len(bundle['records']), bundle['plan']['instances_per_round'])
        self.assertTrue(all(row.get('solver_raw') and not row.get('grade') for row in bundle['records'].values()))

    def test_payload_rejection_pauses_model_and_preserves_failure_on_resume(self):
        self.prepare('--models', 'gemini-4-argon', 'gemini-4-carbon', '--workers', '1')
        argon_path = '/v1beta/models/gemini-4-argon:generateContent'

        class OversizedArgon(FakeClient):
            def request(self, path, body):
                if path == argon_path:
                    self.calls.append((path, body))
                    error = RuntimeError('Gemini HTTP 413')
                    error.transport_details = {'http_status': 413, 'request_id': 'offline-size-rejection'}
                    raise error
                return super().request(path, body)

        client = OversizedArgon()
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.execute(self.run_dir, client=client, round_ceiling=1)
        self.assertEqual(sum(path == argon_path for path, _ in client.calls), 1)
        records = workflow.load_run(self.run_dir)[1]['records']
        rejected = {key: row for key, row in records.items() if row['model'] == 'gemini-4-argon'}
        self.assertEqual(len(rejected), 1)
        self.assertTrue(any(row.get('grade') for row in records.values() if row['model'] == 'gemini-4-carbon'))
        resumed = FakeClient()
        with contextlib.redirect_stdout(io.StringIO()):
            workflow.execute(self.run_dir, client=resumed, retry_failures=True, round_ceiling=1)
        self.assertFalse(any(path == argon_path for path, _ in resumed.calls))
        after = workflow.load_run(self.run_dir)[1]['records']
        self.assertEqual({key: row for key, row in after.items() if row['model'] == 'gemini-4-argon'}, rejected)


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
        self.assertEqual(plan['config']['solver_identity_policy'],'requested')

    def test_downgraded_flash_model_version_is_rejected_without_judge_billing(self):
        self.prepare('--models', 'gemini-4-argon', 'gemini-4-neon', '--plan-models', 'gemini-4-argon', 'gemini-4-neon',
                     '--solver-identity-policy', 'strict', '--workers', '1')

        class DowngradedClient(FakeClient):
            def request(self, path, body):
                raw, headers = super().request(path, body)
                if path.startswith('/v1beta/models/'):
                    raw['modelVersion'] = '3.1-flash-lite-05-2026'
                return raw, headers

        client = DowngradedClient()
        with contextlib.redirect_stdout(io.StringIO()):
            result = workflow.execute(self.run_dir, client=client, round_ceiling=2)
        self.assertEqual(result['state'], 'blocked')
        self.assertEqual(len(client.calls), 1)
        self.assertFalse(any(path == '/v1/chat/completions' for path, _ in client.calls))
        records = workflow.load_run(self.run_dir)[1]['records']
        self.assertEqual(len(records), 1)
        only = next(iter(records.values()))
        self.assertEqual(only['status'], 'error')
        self.assertEqual(only['identity_status'], 'mismatch')
        self.assertEqual(only['reported_model_version'], '3.1-flash-lite-05-2026')
        self.assertNotIn('grade', only)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'),'ffmpeg required')
    def test_real_prefix_has_no_later_video_frames(self):
        source = self.root/'tiny.mp4'; target = self.root/'prefix.mp4'
        subprocess.run(['ffmpeg','-nostdin','-v','error','-f','lavfi','-i','testsrc2=size=128x72:rate=10:duration=2',
            '-f','lavfi','-i','sine=frequency=400:duration=2','-c:v','libx264','-c:a','aac','-shortest',str(source)],check=True)
        with patch.object(workflow, 'nvenc_available', return_value=True) as hardware:
            self.assertEqual(workflow.derive_media(source,target,.55,False,True,video_accel='auto'), 'libx264')
        hardware.assert_not_called()
        self.assertLess(workflow.probe(target)['duration'],.7)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe'), 'ffmpeg required')
    def test_nvenc_720p_prefix_keeps_duration_boundary_and_ssim(self):
        if not workflow.nvenc_available():
            self.skipTest('Working NVENC hardware required')
        source, target = self.root/'video.mp4', self.root/'prefix.mp4'
        subprocess.run(['ffmpeg', '-nostdin', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=size=1280x720:rate=10:duration=6', '-c:v', 'libx264',
                        '-pix_fmt', 'yuv420p', str(source)], check=True)
        report = workflow.prepare_transport(source, target, 4.5, workflow.probe(source),
                                            2*1024**2, video_accel='nvenc')
        self.assertEqual(report['encoder'], 'h264_nvenc')
        self.assertAlmostEqual(report['duration_sec'], 4.5, delta=.1)
        self.assertGreaterEqual(report['sample_ssim'], .93)
        frames = subprocess.check_output(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                                          '-show_entries', 'frame=best_effort_timestamp_time',
                                          '-of', 'csv=p=0', str(target)], text=True)
        self.assertAlmostEqual(max(float(line.split(',')[0]) for line in frames.splitlines() if line), 4.4)


    def test_effective_workers_cap_only_clamps_downward(self):
        import os
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop('VQA_WORKERS_CAP', None)
            self.assertEqual(workflow.effective_workers(10), 10)
        with patch.dict(os.environ, {'VQA_WORKERS_CAP': '2'}):
            self.assertEqual(workflow.effective_workers(10), 2)
        with patch.dict(os.environ, {'VQA_WORKERS_CAP': '1'}):
            self.assertEqual(workflow.effective_workers(10), 1)
        with patch.dict(os.environ, {'VQA_WORKERS_CAP': '99'}):
            self.assertEqual(workflow.effective_workers(10), 10)
        with patch.dict(os.environ, {'VQA_WORKERS_CAP': '0'}):
            self.assertEqual(workflow.effective_workers(10), 10)
        with patch.dict(os.environ, {'VQA_WORKERS_CAP': 'abc'}):
            self.assertEqual(workflow.effective_workers(10), 10)


    def test_solver_max_output_tokens_default_and_override(self):
        self.prepare('--models', 'gemini-4-argon')
        _, bundle = workflow.load_run(self.run_dir)
        self.assertEqual(bundle['plan']['config']['solver_max_output_tokens'], 24576)
        shutil.rmtree(self.run_dir)
        self.prepare('--models', 'gemini-4-argon', '--solver-max-output-tokens', '32768')
        _, bundle = workflow.load_run(self.run_dir)
        self.assertEqual(bundle['plan']['config']['solver_max_output_tokens'], 32768)
        shutil.rmtree(self.run_dir)
        with self.assertRaises(ValueError):
            self.prepare('--models', 'gemini-4-argon', '--solver-max-output-tokens', '0')


if __name__ == '__main__': unittest.main()
