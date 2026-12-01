"""Offline runner integration tests. Mock replies; never touches real run/panel paths."""
import base64
import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest

import protocol_v3 as protocol
from eval_runner_v3 import Runner, identity_matches, sha, save
from test_protocol_v3 import fixture


class FakeClient:
    def __init__(self, mode='correct'):
        self.mode, self.calls = mode, []
        self.lock = threading.Lock()

    def request(self, path, body):
        with self.lock:
            self.calls.append((path, copy.deepcopy(body)))
        if path.startswith('/v1beta/models/'):
            if self.mode == 'http_failure': raise RuntimeError('Gemini HTTP 401')
            prompt = body['contents'][0]['parts'][1]['text']
            payload = json.loads(prompt.split('INPUT DATA:\n')[1])
            media = base64.b64decode(body['contents'][0]['parts'][0]['inlineData']['data']).decode()
            answer = 'Mock generated ' + media + ' answer: ' + payload['question']
            returned = 'gemini-4-carbon' if self.mode == 'solver_identity' else path.split('/models/')[1].split(':')[0]
            finish = 'MAX_TOKENS' if self.mode == 'truncated' else 'STOP'
            return ({'modelVersion': returned, 'candidates': [{'finishReason': finish,
                     'content': {'parts': [{'text': json.dumps({'answer_text': answer})}]}}],
                     'usageMetadata': {'promptTokenCount': 10, 'candidatesTokenCount': 5, 'totalTokenCount': 15}}, {})
        assert path == '/v1/chat/completions'
        if self.mode == 'judge_failure': raise RuntimeError('Gemini HTTP 503')
        payload = json.loads(body['messages'][0]['content'].split('INPUT DATA:\n')[1])
        verdict = ('invalid_reference' if self.mode == 'invalid_reference' else
                   'uncertain' if self.mode == 'uncertain' and 'Q1?' in payload['question'] else
                   'incorrect' if self.mode == 'incorrect' and 'Q1?' in payload['question'] else 'correct')
        grade = {'verdict': verdict, 'reason': 'Mock semantic judgment', 'matched_claims': [],
                 'missing_claims': [], 'contradictions': []}
        if self.mode == 'malformed_judge': grade['reason'] = None
        return ({'model': 'gpt-4.1-mini' if self.mode == 'judge_identity' else 'gpt-4.1-2025-04-14',
                 'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(grade)}}],
                 'usage': {'prompt_tokens': 10, 'completion_tokens': 5, 'total_tokens': 15}}, {})


class RunnerV3Test(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='videoqa-mock-runner-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = {'endpoint': 'https://mock.invalid', 'models': list(protocol.MODELS), 'max_rounds': 5,
                       'mode': 'full_five_rounds', 'identity_status': 'unresolved', 'identity_verified': False,
                       'identity_checks': {'gemini-4-argon': {'status': 'verified', 'verified': True}},
                       'judge_model': 'gpt-4.1', 'solver_temperature': .7, 'solver_max_output_tokens': 8192,
                       'fps': 4, 'max_inline_bytes': 1024 * 1024, 'active_models': ['gemini-4-argon'],
                       'round_limit': 1, 'max_requests': 48, 'workers': 1,
                       'retry_policy': 'one attempt; failures require reconciliation'}
        self.bundles = []
        for name in ['lego_mock', 'relay_mock']:
            folder = self.root / name; folder.mkdir()
            card, audit = fixture(); card['video_id'] = name
            paths = {'video': folder / 'original.mp4', 'card_path': folder / 'card.json', 'audit_path': folder / 'audit.json'}
            paths['video'].write_bytes((name + ':ORIGINAL_VIDEO').encode())
            save(paths['card_path'], card); save(paths['audit_path'], audit)
            media = {}
            for key in ['full', '10', '30']:
                file = folder / (key + '.mp4'); file.write_bytes((name + ':MEDIA_' + key).encode())
                media[key] = {'path': str(file), 'sha256': sha(file), 'bytes': file.stat().st_size, 'boundary_verified': True}
            cfg = {**self.config, 'derived_media': {k: {f: item[f] for f in ['sha256', 'bytes', 'boundary_verified']} for k, item in media.items()}}
            plan = protocol.build_plan(card, audit, sha(paths['video']), sha(paths['card_path']), sha(paths['audit_path']), cfg)
            self.bundles.append({'name': name, 'label': name, **paths, 'card': card, 'audit': audit, 'media': media, 'plan': plan})
        self.updates = []

    def runner(self, client, cfg=None, bundles=None):
        return Runner(client, self.config if cfg is None else cfg, self.bundles if bundles is None else bundles,
                      self.root / 'mock_results', lambda r: self.updates.append((r.state, r.calls)))

    def run_quiet(self, runner):
        with contextlib.redirect_stdout(io.StringIO()): runner.run()

    def configure_rounds(self, mode='threshold_only', models=None):
        self.bundles = self.bundles[:1]
        self.config.update(mode=mode, round_limit=5, max_requests=360,
                           active_models=models or ['gemini-4-argon'])
        for b in self.bundles:
            cfg = {**self.config, 'derived_media': {k: {f: item[f] for f in ['sha256', 'bytes', 'boundary_verified']}
                                                   for k, item in b['media'].items()}}
            b['plan'] = protocol.build_plan(b['card'], b['audit'], sha(b['video']), sha(b['card_path']), sha(b['audit_path']), cfg)

    def test_two_complete_auto_failed_rounds_stop_spending_without_formal_pass(self):
        self.configure_rounds()
        client = FakeClient('incorrect'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'complete')
        self.assertEqual(len(client.calls), 2 * 12 * 2)
        b = self.bundles[0]
        model = protocol.summarize(b['plan'], b['records'])['models'][0]
        self.assertEqual(model['auto']['failure_rounds'], 2)
        self.assertEqual(model['verified_gate'], 'undetermined')
        self.assertEqual(model['human_review_pending'], 2)
        self.assertEqual({r['round'] for r in b['records'].values()}, {1, 2})

    def test_early_stop_is_per_model_and_resume_does_not_bill_new_rounds(self):
        self.configure_rounds(models=['gemini-4-argon', 'gemini-4-carbon'])
        first_client = FakeClient('incorrect'); first = self.runner(first_client); self.run_quiet(first)
        self.assertEqual(len(first_client.calls), 2 * 2 * 12 * 2)
        b = self.bundles[0]
        for model in self.config['active_models']:
            self.assertEqual({r['round'] for r in b['records'].values() if r['model'] == model}, {1, 2})
        resumed_client = FakeClient('incorrect'); resumed = self.runner(resumed_client); self.run_quiet(resumed)
        self.assertEqual(resumed.state, 'complete')
        self.assertFalse(resumed_client.calls)

    def test_four_successful_rounds_stop_before_fifth_in_threshold_mode(self):
        self.configure_rounds()
        client = FakeClient(); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 4 * 12 * 2)
        b = self.bundles[0]
        model = protocol.summarize(b['plan'], b['records'])['models'][0]
        self.assertEqual(model['verified_gate'], 'fail')
        self.assertEqual(model['auto']['success_rounds'], 4)

    def test_uncertain_judgments_do_not_count_as_failed_rounds_or_trigger_early_stop(self):
        self.configure_rounds()
        client = FakeClient('uncertain'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 5 * 12 * 2)
        b = self.bundles[0]
        model = protocol.summarize(b['plan'], b['records'])['models'][0]
        self.assertEqual(model['auto_gate'], 'undetermined')
        self.assertEqual(model['auto']['failure_rounds'], 0)
        self.assertEqual(model['auto']['incomplete_rounds'], 5)

    def test_explicit_full_five_round_mode_does_not_early_stop(self):
        self.configure_rounds(mode='full_five_rounds')
        client = FakeClient('incorrect'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 5 * 12 * 2)

    def assert_rejected_without_request(self, cfg=None, bundles=None):
        client = FakeClient()
        try:
            runner = self.runner(client, cfg, bundles)
        except ValueError:
            self.assertFalse(client.calls); return
        self.run_quiet(runner)
        self.assertFalse(client.calls)
        self.assertEqual(runner.state, 'blocked')

    def test_real_pilot_shape_24_solver_24_judge_and_strict_input_isolation(self):
        client = FakeClient(); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'complete')
        solves = [(path, body) for path, body in client.calls if path.startswith('/v1beta/')]
        judges = [(path, body) for path, body in client.calls if path == '/v1/chat/completions']
        self.assertEqual((len(solves), len(judges)), (24, 24))
        for path, body in solves:
            self.assertIn('gemini-4-argon:', path)
            self.assertNotIn('carbon', path); self.assertNotIn('neon', path)
            payload = json.loads(body['contents'][0]['parts'][1]['text'].split('INPUT DATA:\n')[1])
            text = json.dumps(payload, ensure_ascii=False)
            for forbidden in ['reference_answer', 'AUTHOR_ONLY', 'REFERENCE_ONLY', '不可传给求解者']:
                self.assertNotIn(forbidden, text)
            clip = base64.b64decode(body['contents'][0]['parts'][0]['inlineData']['data']).decode()
            self.assertTrue(clip.endswith(':MEDIA_' + ('full' if payload['cutoff_sec'] is None else str(payload['cutoff_sec']))))
            if 'D4?' in payload['question']:
                self.assertEqual([x['question_id'] for x in payload['prior_generated_turns']], ['D1', 'D2', 'D3'])
                origin = clip.split(':')[0]
                self.assertTrue(all(('Mock generated ' + origin) in x['answer_text'] for x in payload['prior_generated_turns']))
        for _, body in judges:
            payload = json.loads(body['messages'][0]['content'].split('INPUT DATA:\n')[1])
            self.assertEqual(payload['answer_rubric']['required_claims'], ['REFERENCE_ONLY_FACT'])
            self.assertNotIn('gemini-4-', json.dumps(payload))
        for bundle in self.bundles:
            stored = json.loads((self.root / 'mock_results' / bundle['name'] / 'records.json').read_text())
            self.assertEqual(len(stored), 12)
            self.assertTrue(all(r['round'] == 1 and r['model'] == 'gemini-4-argon' for r in stored.values()))
            for record in stored.values():
                self.assertEqual(record['solver_request']['model'], record['model'])
                self.assertEqual(record['solver_request']['contents'][0]['parts'][0]['inlineData']['data'], '[VIDEO_BASE64_OMITTED]')
                self.assertIn('candidates', record['solver_raw'])
            report = protocol.summarize(bundle['plan'], stored)
            self.assertEqual(report['models'][0]['auto']['success_rounds'], 1)
            self.assertEqual(report['verified_gate'], 'undetermined')
            self.assertEqual(report['models'][1]['auto']['completed_rounds'], 0)
            self.assertEqual(report['models'][2]['auto']['completed_rounds'], 0)

    def test_wrong_answer_does_not_short_circuit_the_round_or_formally_pass(self):
        client = FakeClient('incorrect'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 48)
        for b in self.bundles:
            model = protocol.summarize(b['plan'], b['records'])['models'][0]
            self.assertEqual(model['auto']['failure_rounds'], 1)
            self.assertEqual(model['verified']['completed_rounds'], 0)
            self.assertEqual(model['human_review_pending'], 1)
            self.assertEqual(model['verified_gate'], 'undetermined')

    def test_technical_failure_stops_without_incorrect_grade_or_retry(self):
        client = FakeClient('http_failure'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked'); self.assertEqual(len(client.calls), 1)
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'error'); self.assertNotIn('grade', first)
        model = protocol.summarize(self.bundles[0]['plan'], self.bundles[0]['records'])['models'][0]
        self.assertEqual(model['auto']['failure_rounds'], 0)

    def test_judge_failure_preserves_real_answer_and_does_not_count_it_wrong(self):
        client = FakeClient('judge_failure'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 2); self.assertEqual(runner.state, 'blocked')
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'ok'); self.assertIn('solver_raw', first)
        self.assertIn('judge_error', first); self.assertNotIn('grade', first)

    def test_reference_doubt_stops_future_billing(self):
        client = FakeClient('invalid_reference'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked'); self.assertEqual(len(client.calls), 2)
        report = protocol.summarize(self.bundles[0]['plan'], self.bundles[0]['records'])
        self.assertTrue(report['invalid_reference_unresolved'])
        self.assertEqual(report['verified_gate'], 'undetermined')

    def test_empty_solver_json_is_technical_error_not_identity_mismatch(self):
        class EmptySolverClient(FakeClient):
            def request(self, path, body):
                self.calls.append((path, body))
                if path.startswith('/v1beta/'):
                    return {}, {}
                return super().request(path, body)
        client = EmptySolverClient()
        runner = self.runner(client)
        self.run_quiet(runner)
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'error')
        self.assertEqual(first['error'], 'Invalid response: empty solver response')
        self.assertNotEqual(first.get('identity_status'), 'mismatch')

    def test_truncated_thought_only_stream_is_technical_error_not_identity_mismatch(self):
        class TruncatedThoughtClient(FakeClient):
            def request(self, path, body):
                self.calls.append((path, body))
                if path.startswith('/v1beta/'):
                    return {'candidates': [{'content': {'parts': [{'thought': True, 'text': 'halfway thought...'}]}}], 'usageMetadata': {}}, {}
                return super().request(path, body)
        client = TruncatedThoughtClient()
        runner = self.runner(client)
        self.run_quiet(runner)
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'error')
        self.assertEqual(first['error'], 'Invalid response: truncated thought-only stream')
        self.assertNotEqual(first.get('identity_status'), 'mismatch')

    def test_nonempty_response_missing_or_wrong_model_still_blocks_as_mismatch(self):
        class MissingModelVersionClient(FakeClient):
            def request(self, path, body):
                self.calls.append((path, body))
                if path.startswith('/v1beta/'):
                    return {'candidates': [{'content': {'parts': [{'text': '{"answer_text": "hi"}'}]}}]}, {}
                return super().request(path, body)
        client = MissingModelVersionClient()
        runner = self.runner(client)
        self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked')
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'error')
        self.assertEqual(first['identity_status'], 'mismatch')

    def test_solver_identity_mismatch_is_not_an_answer(self):
        client = FakeClient('solver_identity'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked'); self.assertEqual(len(client.calls), 1)
        first = next(iter(self.bundles[0]['records'].values()))
        self.assertEqual(first['status'], 'error'); self.assertEqual(first['identity_status'], 'mismatch')

    def test_judge_variant_does_not_impersonate_requested_judge(self):
        self.assertFalse(identity_matches('gpt-4.1', 'gpt-4.1-mini'))
        self.assertTrue(identity_matches('gpt-4.1', 'gpt-4.1-2025-04-14'))
        self.assertFalse(identity_matches('gemini-4-argon', 'gemini-4-argon-lite'))
        client = FakeClient('judge_identity'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked'); self.assertEqual(len(client.calls), 2)
        self.assertNotIn('grade', next(iter(self.bundles[0]['records'].values())))

    def test_truncation_is_not_a_wrong_answer(self):
        client = FakeClient('truncated'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(len(client.calls), 1); self.assertEqual(runner.state, 'blocked')
        self.assertNotIn('grade', next(iter(self.bundles[0]['records'].values())))

    def test_runtime_solver_setting_cannot_differ_from_frozen_plan(self):
        self.assert_rejected_without_request(cfg={**self.config, 'fps': 1})

    def test_unfrozen_media_cannot_self_certify_its_hash(self):
        b = self.bundles[0]; replacement = self.root / 'replacement.mp4'; replacement.write_bytes(b'DIFFERENT_VALID_SELF_HASH')
        b['media']['full'] = {'path': str(replacement), 'sha256': sha(replacement), 'bytes': replacement.stat().st_size, 'boundary_verified': True}
        self.assert_rejected_without_request()

    def test_changed_source_rejected(self):
        self.bundles[0]['video'].write_bytes(b'changed source')
        self.assert_rejected_without_request()

    def test_unverified_boundary_rejected_before_any_request(self):
        self.bundles[0]['media']['full']['boundary_verified'] = False
        self.assert_rejected_without_request()

    def test_wrong_prefix_cannot_replace_frozen_prefix(self):
        self.bundles[0]['media']['10'] = copy.deepcopy(self.bundles[0]['media']['30'])
        self.assert_rejected_without_request()

    def test_good_resume_never_rebills_completed_calls(self):
        first = self.runner(FakeClient()); self.run_quiet(first)
        second_client = FakeClient(); second = self.runner(second_client); self.run_quiet(second)
        self.assertEqual(second.state, 'complete'); self.assertFalse(second_client.calls)

    def test_two_workers_publish_stable_locked_snapshots(self):
        self.config['workers'] = 2
        for b in self.bundles:
            cfg = {**self.config, 'derived_media': {k: {f: item[f] for f in ['sha256', 'bytes', 'boundary_verified']}
                                                   for k, item in b['media'].items()}}
            b['plan'] = protocol.build_plan(b['card'], b['audit'], sha(b['video']), sha(b['card_path']), sha(b['audit_path']), cfg)
        client = FakeClient(); runner = self.runner(client)
        snapshots = []
        def update(r):
            self.assertTrue(r.lock._is_owned())
            before = protocol.digest([b['records'] for b in r.bundles])
            time.sleep(.002)  # Let the other worker attempt an update while publication owns the lock.
            self.assertEqual(before, protocol.digest([b['records'] for b in r.bundles]))
            snapshots.append(before)
        runner.update = update
        self.run_quiet(runner)
        self.assertEqual(runner.state, 'complete')
        self.assertEqual(len(client.calls), 48)
        self.assertEqual(runner.usage['total_tokens'], 48 * 15)
        self.assertGreater(len(snapshots), 20)

    def test_stale_resume_grade_is_not_skipped_as_complete(self):
        first = self.runner(FakeClient()); self.run_quiet(first)
        file = self.root / 'mock_results' / 'lego_mock' / 'records.json'
        records = json.loads(file.read_text()); next(iter(records.values()))['grade']['answer_sha256'] = '0' * 64
        save(file, records)
        self.assert_rejected_without_request()

    def test_malformed_judge_reason_is_not_a_completed_judgment(self):
        client = FakeClient('malformed_judge'); runner = self.runner(client); self.run_quiet(runner)
        self.assertEqual(runner.state, 'blocked'); self.assertEqual(len(client.calls), 2)


if __name__ == '__main__': unittest.main()
