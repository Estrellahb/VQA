"""No-network tests for deterministic score projection and frozen log export."""
import copy
import csv
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/'validation'), str(ROOT/'api'), str(ROOT/'production'/'review')]

from export_rollout import run, sha
from import_edits import english_card
from protocol_v3 import answer_sha256, build_plan
from test_protocol_v3 import fixture


class ExportRolloutTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.card, self.audit = fixture()
        self.card_path = self.root/'questions.bilingual.json'
        self.audit_path = self.root/'audit.production.json'
        self.video = self.root/'video.mp4'
        self.video.write_bytes(b'SYNTHETIC TEST VIDEO; not a deliverable')
        self.card_path.write_text(json.dumps(self.card), encoding='utf-8')
        self.audit_path.write_text(json.dumps(self.audit), encoding='utf-8')
        self.tool_zip = self.root/'example_VideoQA.zip'
        with zipfile.ZipFile(self.tool_zip, 'w') as archive:
            archive.write(self.video, 'video.mp4')
            archive.writestr('questions.json', json.dumps(english_card(self.card)))
        self.plan = build_plan(self.card, self.audit, sha(self.video), sha(self.card_path), sha(self.audit_path),
                               {'identity_status': 'verified', 'identity_verified': True})
        self.calls = [c for c in self.plan['calls'] if c['model'] == 'gemini-4-argon' and c['round'] == 1]
        self.records = {}
        for call in self.calls:
            answer = 'Synthetic answer for '+call['question_id']
            grade = {'plan_id': self.plan['plan_id'], 'call_id': call['call_id'],
                     'answer_sha256': answer_sha256(answer), 'verdict': 'correct',
                     'reason': 'Test semantic result', 'source': 'model',
                     'matched_claims': [], 'missing_claims': [], 'contradictions': []}
            record = {k: call[k] for k in ('call_id', 'model', 'round', 'question_id', 'instance_id', 'cutoff_sec')}
            record.update(plan_id=self.plan['plan_id'], status='ok', answer_text=answer,
                          answer_sha256=answer_sha256(answer), grade=grade,
                          solver_request={'model': call['model'], 'contents': [{'parts': [{'text': call['question_text']}]}],
                                          'generationConfig': {'temperature': 0.2}},
                          solver_raw={'modelVersion': call['model'], 'responseId': 'SIMULATED-UNIT',
                                      'usageMetadata': {'promptTokenCount': 100}, 'unknown_original_field': {'kept': True}})
            self.records[call['call_id']] = record
        self.run_dir = self.root/'run'
        self.run_dir.mkdir()
        self.output = self.root/'rollout'
        self.args = SimpleNamespace(output=self.output, tool_zip=self.tool_zip, bilingual_card=self.card_path,
                                    audit=self.audit_path, run_dir=self.run_dir)

    def export(self):
        (self.run_dir/'plan.json').write_text(json.dumps(self.plan), encoding='utf-8')
        (self.run_dir/'records.json').write_text(json.dumps(self.records), encoding='utf-8')
        result = run(self.args)
        with (self.output/self.card['video_id']/'scores_input.csv').open(encoding='utf-8-sig', newline='') as stream:
            rows = {r['item_id']: r for r in csv.DictReader(stream)}
        return result, rows

    def record(self, question_id='Q1'):
        return next(r for r in self.records.values() if r['question_id'] == question_id)

    def test_correct_scores_and_raw_log_fields_are_written_by_script(self):
        result, rows = self.export()
        self.assertEqual(result['scored_rows'], 12)
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows['Q1']['score'], '1')
        self.assertEqual(rows['Q1']['judgement'], '正确')
        self.assertEqual(rows['Q1']['evidence'], '待评价')
        self.assertEqual(rows['Q1']['suggested_verdict'], 'correct')
        response = self.output/self.card['video_id']/'gemini-4-argon'/'round-01'/'Q1.response.json'
        self.assertEqual(json.loads(response.read_text()), self.record()['solver_raw'])
        self.assertEqual(set(rows)&{'M1_a', 'M1_b', 'M2_a', 'M2_b'}, {'M1_a', 'M1_b', 'M2_a', 'M2_b'})
        with zipfile.ZipFile(self.tool_zip) as archive:
            self.assertEqual((self.output/self.card['video_id']/'questions.json').read_bytes(), archive.read('questions.json'))

    def test_automatic_wrong_stays_pending(self):
        self.record()['grade']['verdict'] = 'incorrect'
        result, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score']), ('待复核', ''))
        self.assertEqual(rows['Q1']['suggested_verdict'], 'incorrect')
        self.assertEqual(result['review_pending'], 1)

    def test_bound_human_review_can_write_zero_and_explicit_evidence(self):
        record = self.record()
        record['grade']['verdict'] = 'incorrect'
        record['human_review'] = dict(record['grade'], source='human', reviewer='Unit test reviewer', evidence='不支持')
        _, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score'], rows['Q1']['evidence']), ('错误', '0', '不支持'))

    def test_stale_human_review_does_not_write_zero(self):
        record = self.record()
        record['grade']['verdict'] = 'incorrect'
        record['human_review'] = dict(record['grade'], source='human', reviewer='Unit test reviewer', answer_sha256='0'*64)
        _, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score']), ('待复核', ''))

    def test_uncertain_and_invalid_reference_stay_pending(self):
        self.record()['grade']['verdict'] = 'uncertain'
        self.record('Q2')['grade']['verdict'] = 'invalid_reference'
        _, rows = self.export()
        for qid in ('Q1', 'Q2'):
            self.assertEqual((rows[qid]['judgement'], rows[qid]['score']), ('待复核', ''))

    def test_missing_and_failed_calls_are_incomplete(self):
        record = self.record()
        del self.records[record['call_id']]
        self.record('Q2')['status'] = 'error'
        _, rows = self.export()
        for qid in ('Q1', 'Q2'):
            self.assertEqual((rows[qid]['judgement'], rows[qid]['score']), ('未完成', ''))

    def test_judge_failure_is_incomplete_even_when_solver_succeeded(self):
        self.record().pop('grade')
        self.record()['judge_error'] = 'RuntimeError'
        _, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score']), ('未完成', ''))

    def test_stale_grade_is_not_transcribed(self):
        self.record()['grade']['answer_sha256'] = '0'*64
        _, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score']), ('待复核', ''))

    def test_malformed_grade_is_not_transcribed(self):
        self.record()['grade'] = 'incorrect'
        _, rows = self.export()
        self.assertEqual((rows['Q1']['judgement'], rows['Q1']['score']), ('待复核', ''))
        self.assertEqual(rows['Q1']['suggested_verdict'], '')

    def test_foreign_call_rejected_before_any_export_files(self):
        self.records['FOREIGN_CALL'] = copy.deepcopy(self.record())
        with self.assertRaisesRegex(ValueError, 'another plan'):
            self.export()
        self.assertFalse(self.output.exists())

    def test_changed_answer_rejected_before_any_export_files(self):
        self.record()['answer_text'] += ' altered'
        with self.assertRaisesRegex(ValueError, 'answer_hash_mismatch'):
            self.export()
        self.assertFalse(self.output.exists())

    def test_missing_original_request_rejected_before_any_export_files(self):
        self.record().pop('solver_request')
        with self.assertRaisesRegex(ValueError, 'original request/response missing'):
            self.export()
        self.assertFalse(self.output.exists())

    def test_existing_export_cannot_be_overwritten(self):
        self.export()
        with self.assertRaisesRegex(ValueError, 'already contains records'):
            self.export()


if __name__ == '__main__':
    unittest.main()

class ItemIdTest(unittest.TestCase):
    def test_instance_ids_are_unique_across_question_parents(self):
        from case_pack import answer_item_ids
        card = {'questions': [{'question_id': q, 'instances': [{'instance_id': 'I1'}]}
                              for q in ('Q02', 'Q04')], 'dialogues': []}
        self.assertEqual(answer_item_ids(card), {('Q02', 'I1'): 'Q02__I1', ('Q04', 'I1'): 'Q04__I1'})
