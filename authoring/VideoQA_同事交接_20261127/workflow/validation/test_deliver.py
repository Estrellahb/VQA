"""Offline handoff integration: no network, no real scores or deliverables."""
import copy
import csv
import json
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import deliver
import test_export_rollout


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.fixture = test_export_rollout.ExportRolloutTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        f = self.fixture
        self.root = f.root/'frozen'
        self.source = self.root/'source'; self.source.mkdir(parents=True)
        for file in (f.video, f.card_path, f.audit_path):
            shutil.copy2(file, self.source/file.name)
        self.results = self.root/'results'/f.card['video_id']; self.results.mkdir(parents=True)
        self.case = f.root/'case'; self.case.mkdir()
        shutil.copy2(f.tool_zip, self.case/f.tool_zip.name)
        self.persist()

    def persist(self):
        deliver.save(self.results/'plan.json', self.fixture.plan)
        deliver.save(self.results/'records.json', self.fixture.records)

    def ctx(self):
        return deliver.context(self.root)

    def edits(self, rows):
        file = self.fixture.root/'review.csv'
        with file.open('w', encoding='utf-8-sig', newline='') as h:
            w = csv.DictWriter(h, deliver.REVIEW_FIELDS); w.writeheader(); w.writerows(rows)
        return file

    def review_row(self, record, verdict='incorrect'):
        call = next(c for c in self.fixture.plan['calls'] if c['call_id'] == record['call_id'])
        question = next(q for q in deliver.protocol._questions(self.fixture.card) if q['question_id'] == call['question_id'])
        return dict(plan_id=self.fixture.plan['plan_id'], call_id=record['call_id'],
            answer_sha256=record['answer_sha256'], verdict=verdict, reason='Human supplied test decision', evidence='不支持',
            candidate_answer=record['answer_text'], question=call['question_text'], reference_answer=question['answer_text'],
            model=call['model'], round=call['round'], item_id=call['question_id'])

    def test_export_creates_entire_score_bundle_without_model(self):
        output = self.fixture.root/'exported'
        result = deliver.export_case(self.ctx(), self.case, output)
        self.assertEqual(result['score_rows'], 12)
        folder = output/'rollout'/self.fixture.card['video_id']
        self.assertTrue((folder/'scores.xlsx').is_file())
        expected = deliver.score_workbook.read_csv(folder/'scores_input.csv')
        self.assertEqual(expected, deliver.case_pack.score_rows((folder/'scores.xlsx').read_bytes()))
        self.assertTrue(all(r['score'] == '1' for r in expected))

    def test_only_exceptions_export_by_default(self):
        self.fixture.record()['grade']['verdict'] = 'incorrect'; self.persist()
        path = self.fixture.root/'exceptions.csv'
        result = deliver.review_export(self.ctx(), path)
        self.assertEqual(result['review_rows'], 1)
        with path.open(encoding='utf-8-sig') as h: row = next(csv.DictReader(h))
        self.assertEqual(row['verdict'], '')
        self.assertEqual(row['suggested_verdict'], 'incorrect')
        self.assertEqual(row['candidate_answer'], self.fixture.record()['answer_text'])

    def test_review_is_bound_and_original_model_grade_survives(self):
        self.fixture.record()['grade']['verdict'] = 'incorrect'; self.persist()
        before = copy.deepcopy(self.fixture.record()['grade'])
        file = self.edits([self.review_row(self.fixture.record(), 'correct')])
        result = deliver.review_import(self.ctx(), file, 'Test reviewer')
        self.assertEqual(result['applied_rows'], 1)
        after = self.ctx().records[self.fixture.record()['call_id']]
        self.assertEqual(after['grade'], before)
        self.assertEqual(after['human_review']['verdict'], 'correct')
        deliver.review_import(self.ctx(), file, 'Test reviewer')
        self.assertNotIn('human_review_history', self.ctx().records[after['call_id']])

    def test_stale_review_rejects_all_rows_atomically(self):
        rows = [self.review_row(self.fixture.record()), self.review_row(self.fixture.record('Q2'))]
        rows[1]['answer_sha256'] = '0'*64
        before = (self.results/'records.json').read_bytes()
        with self.assertRaisesRegex(ValueError, 'stale'):
            deliver.review_import(self.ctx(), self.edits(rows), 'Test reviewer')
        self.assertEqual(before, (self.results/'records.json').read_bytes())

    def test_source_change_rejected(self):
        (self.source/'audit.production.json').write_text('{}')
        with self.assertRaisesRegex(ValueError, 'source changed'):
            self.ctx()

    def test_edited_displayed_answer_cannot_be_reviewed_as_original(self):
        row = self.review_row(self.fixture.record())
        row['candidate_answer'] = 'Edited answer not returned by the model'
        with self.assertRaisesRegex(ValueError, 'displayed'):
            deliver.review_import(self.ctx(), self.edits([row]), 'Test reviewer')

    def test_auto_or_partial_models_cannot_finalize(self):
        with self.assertRaisesRegex(ValueError, 'verified gate'):
            deliver.finalize(self.ctx(), self.case, self.fixture.root/'fake.zip', True)

    def test_edited_raw_response_cannot_finalize(self):
        output = self.fixture.root/'exported'
        ctx = self.ctx()
        deliver.export_case(ctx, self.case, output)
        # Only bypass the aggregate gate inside this unit test to isolate raw-log binding.
        ctx.report['verified_gate'] = 'pass'
        response = next(output.rglob('*.response.json')); response.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'request/response differs'):
            deliver.finalize(ctx, output, self.fixture.root/'fake.zip', True)


if __name__ == '__main__':
    unittest.main()
