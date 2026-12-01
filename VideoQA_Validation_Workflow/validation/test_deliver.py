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

    def _build_case_zip_with_dialogue(self, d1_answer: str, d2_prior_answer: str, *, fenced: bool = True, with_thought: bool = True, models=None, returned_version_override: str | None = None) -> Path:
        import zipfile
        from types import SimpleNamespace
        case_dir = self.fixture.root / 'case_pack_fixture'
        if case_dir.exists():
            shutil.rmtree(case_dir)
        rollout_dir = case_dir / 'rollout' / self.fixture.card['video_id']
        rollout_dir.mkdir(parents=True)
        shutil.copy2(self.fixture.tool_zip, case_dir / self.fixture.tool_zip.name)
        with zipfile.ZipFile(self.fixture.tool_zip) as inner:
            card_bytes = inner.read('questions.json')
        (rollout_dir / 'questions.json').write_bytes(card_bytes)
        (case_dir / 'qc-report.md').write_text('Original platform report fixture.\n', encoding='utf-8')
        items = deliver.case_pack.answer_items(json.loads(card_bytes))
        card = json.loads(card_bytes)
        deps_map = {q['question_id']: q.get('depends_on_question_ids', []) for group in card['dialogues'] for q in group}
        csv_rows = []
        for model in (models or deliver.score_workbook.MODELS):
            for rnd in ('round-01', 'round-02'):
                rdir = rollout_dir / model / rnd
                rdir.mkdir(parents=True)
                for item in items:
                    judgement = '错误' if item == 'Q1' else '正确'
                    score = '0' if item == 'Q1' else '1'
                    csv_rows.append({'model': model, 'round': rnd, 'item_id': item, 'judgement': judgement,
                                     'score': score, 'evidence': '不支持' if score == '0' else '充分', 'reason': 'Fixture reason'})
                    item_deps = deps_map.get(item, [])
                    if item_deps:
                        prior_turns = [{'question_id': dep, 'question_text': f'{dep}?',
                                        'answer_text': d2_prior_answer if dep == 'D1' else f'Answer for {dep}'}
                                       for dep in item_deps]
                        payload = {'question': f'{item}?', 'cutoff_sec': None, 'prior_generated_turns': prior_turns}
                        prompt_text = 'Prompt header\nINPUT DATA:\n' + json.dumps(payload, ensure_ascii=False)
                    else:
                        prompt_text = f'Prompt for {item}'
                    req = {'model': model, 'contents': [{'role': 'user', 'parts': [{'text': prompt_text}]}],
                           'generationConfig': {'temperature': 0.7}}
                    if item == 'D1':
                        json_body = json.dumps({'answer_text': d1_answer}, ensure_ascii=False)
                        if fenced:
                            json_body = f'```json\n{json_body}\n```'
                        parts = ([{'thought': True, 'text': 'internal {unparsed thought'}] if with_thought else []) + [{'text': json_body}]
                    else:
                        parts = [{'text': json.dumps({'answer_text': f'Answer for {item}'}, ensure_ascii=False)}]
                    res = {'candidates': [{'content': {'parts': parts}, 'finishReason': 'STOP'}],
                           'modelVersion': returned_version_override or model, 'responseId': f'REAL-{model}-{rnd}-{item}'}
                    (rdir / f'{item}.request.json').write_text(json.dumps(req, ensure_ascii=False), encoding='utf-8')
                    (rdir / f'{item}.response.json').write_text(json.dumps(res, ensure_ascii=False), encoding='utf-8')
        csv_path = rollout_dir / 'scores_input.csv'
        with csv_path.open('w', encoding='utf-8-sig', newline='') as fh:
            w = csv.DictWriter(fh, deliver.score_workbook.FIELDS)
            w.writeheader()
            w.writerows(csv_rows)
        deliver.score_workbook.build_scores(csv_path, rollout_dir / 'scores.xlsx', len(items))
        out_zip = self.fixture.root / 'case_pack_out.zip'
        if out_zip.exists():
            out_zip.unlink()
        with zipfile.ZipFile(out_zip, 'w', zipfile.ZIP_DEFLATED) as outer:
            outer.write(case_dir / self.fixture.tool_zip.name, self.fixture.tool_zip.name, compress_type=zipfile.ZIP_STORED)
            outer.write(case_dir / 'qc-report.md', 'qc-report.md')
            for file in sorted(rollout_dir.rglob('*')):
                if file.is_file() and (file.name in ('questions.json', 'scores.xlsx') or file.name.endswith(('.request.json', '.response.json'))):
                    outer.write(file, 'rollout/' + file.relative_to(case_dir / 'rollout').as_posix())
        return out_zip

    def test_case_pack_accepts_thought_parts_fenced_json_and_escaped_dialogue_prior(self):
        tricky = 'He said "keep the sketch"\nline two with \\ backslash'
        out_zip = self._build_case_zip_with_dialogue(tricky, tricky, fenced=True, with_thought=True)
        report = deliver.case_pack.inspect_case(out_zip, manual_report_binding=True)
        self.assertEqual(report['issues'], [])
        self.assertTrue(report['formal_ready'])

    def test_case_pack_rejects_mismatched_dialogue_prior_even_with_json_payload(self):
        out_zip = self._build_case_zip_with_dialogue('Actual "quoted" turn 1 answer', 'Tampered prior answer', fenced=True, with_thought=True)
        report = deliver.case_pack.inspect_case(out_zip, manual_report_binding=True)
        self.assertFalse(report['formal_ready'])
        self.assertTrue(any('actual prior answer missing from dialogue request' in i for i in report['issues']))

    def test_case_pack_accepts_two_model_argon_neon_and_rejects_downgraded_model_version(self):
        two_models = ('gemini-4-argon', 'gemini-4-neon')
        out_zip = self._build_case_zip_with_dialogue('Turn 1 answer', 'Turn 1 answer', models=two_models)
        report = deliver.case_pack.inspect_case(out_zip, manual_report_binding=True)
        self.assertEqual(report['issues'], [])
        self.assertTrue(report['formal_ready'])
        self.assertEqual(set(report['model_rounds']), set(two_models))

        bad_zip = self._build_case_zip_with_dialogue('Turn 1 answer', 'Turn 1 answer', models=two_models,
                                                     returned_version_override='3.1-flash-lite-05-2026')
        bad_report = deliver.case_pack.inspect_case(bad_zip, manual_report_binding=True)
        self.assertFalse(bad_report['formal_ready'])
        self.assertTrue(any('response modelVersion mismatch' in i for i in bad_report['issues']))


if __name__ == '__main__':
    unittest.main()
