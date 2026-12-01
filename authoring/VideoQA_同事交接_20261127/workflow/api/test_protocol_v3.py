import copy
import json
import unittest

from protocol_v3 import (MODELS, answer_sha256, build_plan, judge_payload,
                         solver_payload, summarize, validate_plan)


def fixture():
    def q(qid):
        return {'question_id': qid, 'question_text': 'Which outcome applies to ' + qid + '?',
                'answer_text': 'The complete reference for ' + qid,
                'question_text_zh': '不可传给求解者', 'answer_text_zh': '不可传给求解者',
                'evidence': [{'start_sec': 1, 'end_sec': 2, 'evidence_text': 'AUTHOR_ONLY_EVIDENCE'}]}
    ordinary = [q('Q' + str(i)) for i in range(1, 5)]
    multi = []
    for name in ['M1', 'M2']:
        parent = q(name)
        parent.pop('answer_text'); parent.pop('evidence')
        parent['instances'] = [dict(q(name), instance_id=name + '_a', query_time_sec=10),
                               dict(q(name), instance_id=name + '_b', query_time_sec=30)]
        multi.append(parent)
    group = [q('D' + str(i)) for i in range(1, 5)]
    group[0]['depends_on_question_ids'] = []
    group[1]['depends_on_question_ids'] = ['D1']
    group[2]['depends_on_question_ids'] = ['D2']
    group[3]['depends_on_question_ids'] = ['D1', 'D3']
    card = {'video_id': 'example_video', 'duration_sec': 300, 'questions': ordinary + multi, 'dialogues': [group]}
    rubric = {'required_claims': ['REFERENCE_ONLY_FACT'], 'acceptable_variants': ['A paraphrase'],
              'key_contradictions': ['Wrong object'], 'rejected_alternatives': []}
    audit = {'questions': []}
    for item in ordinary + multi + group:
        record = {'question_id': item['question_id'], 'answer_rubric': copy.deepcopy(rubric),
                  'audit_explanation': 'AUTHOR_ONLY_REASONING', 'instances': []}
        for instance in item.get('instances', []):
            record['instances'].append({'instance_id': instance['instance_id'], 'answer_rubric': copy.deepcopy(rubric)})
        audit['questions'].append(record)
    return card, audit


class ProtocolV3Test(unittest.TestCase):
    def setUp(self):
        self.card, self.audit = fixture()
        self.cfg = {'identity_status': 'verified', 'identity_verified': True}
        self.plan = self.make_plan()

    def make_plan(self, cfg=None):
        return build_plan(self.card, self.audit, 'a' * 64, 'b' * 64, 'c' * 64, self.cfg if cfg is None else cfg)

    def records(self, rounds=2, wrong='Q1', human=False, models=None):
        records = {}
        for call in self.plan['calls']:
            if call['round'] > rounds or (models and call['model'] not in models):
                continue
            answer = 'Candidate answer for ' + call['question_id']
            verdict = 'incorrect' if call['question_id'] == wrong else 'correct'
            grade = {'plan_id': self.plan['plan_id'], 'call_id': call['call_id'],
                     'answer_sha256': answer_sha256(answer), 'verdict': verdict, 'reason': 'Semantic test fixture',
                     'source': 'model', 'matched_claims': [], 'missing_claims': [], 'contradictions': []}
            rec = {k: call[k] for k in ('call_id', 'model', 'round', 'question_id', 'instance_id', 'cutoff_sec')}
            rec.update(plan_id=self.plan['plan_id'], status='ok', answer_text=answer,
                       answer_sha256=answer_sha256(answer), grade=grade)
            if human and verdict == 'incorrect':
                rec['human_review'] = dict(grade, source='human', reviewer='Test reviewer')
            records[call['call_id']] = rec
        return records

    def test_freezes_ten_parents_twelve_instances_five_rounds(self):
        self.assertEqual(len(self.plan['units']), 10)
        self.assertEqual(self.plan['instances_per_round'], 12)
        self.assertEqual(len(self.plan['calls']), 180)
        self.assertTrue(validate_plan(self.plan))
        payload = json.dumps(self.plan)
        for forbidden in ['reference_answer', 'AUTHOR_ONLY', 'REFERENCE_ONLY', '不可传给求解者']:
            self.assertNotIn(forbidden, payload)

    def test_old_23_of_40_rule_rejected(self):
        for cfg in [{'rounds': 4}, {'max_rounds': 4}, {'max_correct_per_model': 23}, {'pass_rule': '23/40'}]:
            with self.assertRaises(ValueError): self.make_plan(cfg)

    def test_automatic_errors_do_not_formally_pass_or_stop(self):
        report = summarize(self.plan, self.records())
        self.assertEqual(report['auto_gate'], 'pass')
        self.assertEqual(report['verified_gate'], 'undetermined')
        for model in report['models']:
            self.assertFalse(model['should_stop'])
            self.assertEqual(model['human_review_pending'], 2)
            self.assertEqual(model['auto']['five_round_success_rate'], None)
            self.assertEqual(model['auto']['five_round_success_count_range'], [0, 3])
            self.assertEqual(model['run_completeness'], 'incomplete')

    def test_two_reviewed_failures_early_stop(self):
        report = summarize(self.plan, self.records(human=True))
        self.assertEqual(report['verified_gate'], 'pass')
        for model in report['models']:
            self.assertTrue(model['should_stop'])
            self.assertEqual(model['decision_round'], 2)
            self.assertEqual(model['run_completeness'], 'early_stopped')
            self.assertEqual(model['rounds'][2]['verified_outcome'], 'not_run_after_decision')
            self.assertEqual(model['verified']['five_round_success_rate_range'], [0, .6])
            self.assertIsNone(model['verified']['five_round_success_rate'])

    def test_new_plan_requires_consecutive_failures_for_early_stop(self):
        records = self.records(rounds=3, human=True)
        for record in records.values():
            if record['round'] == 2 and record['question_id'] == 'Q1':
                record['grade']['verdict'] = 'correct'
                record.pop('human_review', None)
        report = summarize(self.plan, records)
        self.assertEqual(report['verified_gate'], 'undetermined')
        self.assertFalse(any(model['should_stop'] for model in report['models']))
        records = self.records(rounds=4, human=True)
        for record in records.values():
            if record['round'] == 2 and record['question_id'] == 'Q1':
                record['grade']['verdict'] = 'correct'
                record.pop('human_review', None)
        report = summarize(self.plan, records)
        self.assertEqual(report['verified_gate'], 'pass')
        self.assertTrue(all(model['decision_round'] == 4 for model in report['models']))

    def test_four_full_successes_fail_difficulty(self):
        report = summarize(self.plan, self.records(rounds=4, wrong=None))
        self.assertEqual(report['verified_gate'], 'fail')
        for model in report['models']:
            self.assertEqual(model['verified']['success_rounds'], 4)
            self.assertEqual(model['decision_round'], 4)
            self.assertEqual(model['verified']['five_round_success_count_range'], [4, 5])

    def test_question_total_not_acceptance_rule(self):
        # A model gets 45/50 answers correct but fails every round: round-level pass.
        report = summarize(self.plan, self.records(rounds=5, human=True))
        self.assertEqual(report['verified_gate'], 'pass')
        model = report['models'][0]
        self.assertEqual(sum(q['verified_correct'] for q in model['by_question']), 45)
        self.assertEqual(model['verified']['five_round_success_rate'], 0)
        self.assertEqual(model['run_completeness'], 'complete_5_rounds')

    def test_missing_multitime_instance_invalidates_round_despite_other_wrong(self):
        records = self.records(human=True)
        missing = next(c for c in self.plan['calls'] if c['model'] == MODELS[0] and c['round'] == 1 and c['instance_id'] == 'M1_b')
        del records[missing['call_id']]
        model = summarize(self.plan, records)['models'][0]
        self.assertEqual(model['rounds'][0]['auto_outcome'], 'incomplete')
        self.assertEqual(model['rounds'][0]['verified_outcome'], 'incomplete')
        self.assertEqual(model['verified_gate'], 'undetermined')
        unit = next(q for q in model['rounds'][0]['units'] if q['question_id'] == 'M1')
        self.assertEqual(unit['verified_outcome'], 'incomplete')

    def test_technical_failure_is_unscored(self):
        records = self.records(human=True)
        record = next(iter(records.values())); record['status'] = 'http_401'
        report = summarize(self.plan, records)
        self.assertEqual(report['models'][0]['rounds'][0]['auto_outcome'], 'incomplete')
        self.assertEqual(report['models'][0]['verified_gate'], 'undetermined')

    def test_hashes_and_wrong_round_prevent_stale_reuse(self):
        for mutation in ['answer', 'grade', 'plan', 'round']:
            records = self.records(human=True)
            record = next(iter(records.values()))
            if mutation == 'answer': record['answer_text'] += ' modified'
            elif mutation == 'grade': record['grade']['answer_sha256'] = '0' * 64; record.pop('human_review')
            elif mutation == 'plan': record['plan_id'] = '0' * 64
            else: record['round'] = 2
            report = summarize(self.plan, records)
            self.assertEqual(report['models'][0]['rounds'][0]['auto_outcome'], 'incomplete', mutation)
            self.assertEqual(report['models'][0]['verified_gate'], 'undetermined', mutation)

    def test_invalid_reference_blocks_whole_video_even_other_rounds_pass(self):
        records = self.records(rounds=3, human=True)
        target = next(r for r in records.values() if r['round'] == 3)
        target.pop('human_review', None); target['grade']['verdict'] = 'invalid_reference'
        report = summarize(self.plan, records)
        self.assertTrue(report['invalid_reference_unresolved'])
        self.assertEqual(report['auto_gate'], 'undetermined')
        self.assertEqual(report['verified_gate'], 'undetermined')

    def test_uncertain_not_a_wrong_answer(self):
        records = self.records(human=True)
        target = next(iter(records.values())); target.pop('human_review'); target['grade']['verdict'] = 'uncertain'
        self.assertEqual(summarize(self.plan, records)['models'][0]['rounds'][0]['verified_outcome'], 'incomplete')

    def test_malformed_judge_output_is_unscored(self):
        records = self.records(wrong=None)
        next(iter(records.values()))['grade'].pop('contradictions')
        self.assertEqual(summarize(self.plan, records)['models'][0]['rounds'][0]['auto_outcome'], 'incomplete')

    def test_dialogue_closure_and_candidate_history_is_isolated(self):
        call = next(c for c in self.plan['calls'] if c['model'] == MODELS[0] and c['round'] == 1 and c['question_id'] == 'D4')
        self.assertEqual(call['ancestors'], ['D1', 'D2', 'D3'])
        records = self.records(wrong=None)
        payload = solver_payload(self.plan, call, records)
        self.assertEqual([x['question_id'] for x in payload['prior_generated_turns']], ['D1', 'D2', 'D3'])
        self.assertNotIn('The complete reference', json.dumps(payload))
        previous = next(c for c in self.plan['calls'] if c['model'] == MODELS[0] and c['round'] == 1 and c['question_id'] == 'D2')
        records[previous['call_id']]['model'] = MODELS[1]
        with self.assertRaises(ValueError): solver_payload(self.plan, call, records)

    def test_judge_has_rubric_and_both_contexts_without_model_identity(self):
        call = next(c for c in self.plan['calls'] if c['model'] == MODELS[0] and c['round'] == 1 and c['question_id'] == 'D4')
        prior = solver_payload(self.plan, call, self.records(wrong=None))['prior_generated_turns']
        # Extra metadata is discarded rather than forwarded to the judge.
        prior[0]['model'] = MODELS[0]
        payload = judge_payload(self.card, self.audit, call, 'Candidate text', prior)
        self.assertEqual(len(payload['reference_prior_turns']), 3)
        self.assertEqual(len(payload['actual_prior_turns']), 3)
        self.assertEqual(payload['answer_rubric']['required_claims'], ['REFERENCE_ONLY_FACT'])
        self.assertNotIn(MODELS[0], json.dumps(payload))
        self.assertNotIn('AUTHOR_ONLY_REASONING', json.dumps(payload))

    def test_bad_prefix_and_future_dependency_rejected(self):
        self.card['questions'][4]['instances'][0]['evidence'][0]['end_sec'] = 11
        with self.assertRaises(ValueError): self.make_plan()
        self.card, self.audit = fixture(); self.card['dialogues'][0][0]['depends_on_question_ids'] = ['D4']
        with self.assertRaises(ValueError): self.make_plan()

    def test_model_identity_mismatch_blocks_formal_gate_only(self):
        self.plan = self.make_plan({'identity_status': 'mismatch', 'identity_verified': False})
        records = self.records(human=True)
        for record in records.values(): record['reported_model_version'] = 'unexpected-backend'
        report = summarize(self.plan, records)
        self.assertEqual(report['auto_gate'], 'pass')
        self.assertEqual(report['verified_gate'], 'undetermined')
        self.assertEqual(report['models'][0]['identity']['reported_model_versions'], ['unexpected-backend'])
        self.assertFalse(report['models'][0]['should_stop'])

    def test_response_identity_mismatch_overrides_frozen_identity(self):
        records = self.records(human=True)
        next(iter(records.values()))['identity_status'] = 'mismatch'
        report = summarize(self.plan, records)
        self.assertEqual(report['models'][0]['verified_gate'], 'undetermined')

    def test_default_identity_cannot_silently_claim_real_model(self):
        self.plan = self.make_plan({})
        self.assertEqual(summarize(self.plan, self.records(human=True))['verified_gate'], 'undetermined')

    def test_nonhuman_review_cannot_approve_wrong_answer(self):
        records = self.records(human=True)
        for record in records.values():
            if 'human_review' in record: record['human_review']['source'] = 'independent_agent'
        self.assertEqual(summarize(self.plan, records)['verified_gate'], 'undetermined')

    def test_full_report_mode_does_not_stop_at_two_failures(self):
        self.plan = self.make_plan({**self.cfg, 'mode': 'full_five_rounds'})
        model = summarize(self.plan, self.records(human=True))['models'][0]
        self.assertEqual(model['verified_gate'], 'pass')
        self.assertFalse(model['should_stop'])
        self.assertEqual(model['run_completeness'], 'incomplete')
        self.assertEqual(model['rounds'][2]['verified_outcome'], 'not_run')

    def test_plan_mutations_and_credential_configuration_rejected(self):
        self.plan['units'][0]['question_text'] += ' changed'
        with self.assertRaises(ValueError): summarize(self.plan, {})
        for cfg in [{'api_key': 'not-even-a-real-key'}, {'endpoint': 'https://user:pass@example.com'}, {'endpoint': 'https://example.com/?token=private'}]:
            with self.assertRaises(ValueError): self.make_plan(cfg)

    def test_no_response_is_not_zero_accuracy(self):
        report = summarize(self.plan, {})
        self.assertEqual(report['verified_gate'], 'undetermined')
        model = report['models'][0]
        self.assertEqual(model['verified']['completed_rounds'], 0)
        self.assertIsNone(model['verified']['five_round_success_rate'])
        self.assertEqual(model['verified']['five_round_success_rate_range'], [0, 1])
        self.assertTrue(all(q['verified_graded'] == 0 for q in model['by_question']))


if __name__ == '__main__': unittest.main()
