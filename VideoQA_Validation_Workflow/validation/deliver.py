#!/usr/bin/env python3
"""Offline handoffs: review exceptions, export scores, and finalize a frozen run.

No model calls. Humans enter decisions; Python binds IDs, copies genuine records,
calculates scores, creates the workbook and validates the final case.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import shutil
import sys
import tempfile
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'api'))
import protocol_v3 as protocol
from eval_runner_v3 import save, sha
import export_rollout
import score_workbook
import case_pack

REVIEW_FIELDS = ('plan_id', 'call_id', 'answer_sha256', 'model', 'round', 'item_id',
                 'question', 'reference_answer', 'candidate_answer', 'suggested_verdict',
                 'suggested_reason', 'verdict', 'evidence', 'reason')


import revision

def context(run_dir):
    run_dir = Path(run_dir).resolve()
    manifest_path=run_dir/'run.json'
    if manifest_path.is_file():revision.verify(json.loads(manifest_path.read_text()))
    plans = list((run_dir/'results').glob('*/plan.json'))
    if len(plans) != 1:
        raise ValueError('expected one frozen video run under results/')
    folder = plans[0].parent
    plan = json.loads(plans[0].read_text())
    protocol.validate_plan(plan)
    paths = {key: run_dir/'source'/name for key, name in (
        ('video', 'video.mp4'), ('card', 'questions.bilingual.json'), ('audit', 'audit.production.json'))}
    for key, field in (('video', 'video_sha256'), ('card', 'card_sha256'), ('audit', 'audit_sha256')):
        if sha(paths[key]) != plan[field]:
            raise ValueError('frozen source changed: '+key)
    card, audit = [json.loads(paths[key].read_text()) for key in ('card', 'audit')]
    if protocol.digest(card) != plan['card_content_sha256'] or protocol.digest(audit) != plan['audit_content_sha256']:
        raise ValueError('frozen content differs from plan')
    records = json.loads((folder/'records.json').read_text()) if (folder/'records.json').exists() else {}
    report = protocol.summarize(plan, records)
    instances = {i['call_id']: i for m in report['models'] for r in m['rounds']
                 for q in r['units'] for i in q['instances']}
    return SimpleNamespace(root=run_dir, folder=folder, plan=plan, records=records,
                           report=report, instances=instances, paths=paths, card=card, audit=audit)


def review_export(ctx, output, all_answers=False):
    if output.exists():
        raise ValueError('review CSV exists; use a new output path')
    questions = {q['question_id']: q for q in protocol._questions(ctx.card)}
    rows = []
    for call in ctx.plan['calls']:
        record = ctx.records.get(call['call_id'])
        item = ctx.instances[call['call_id']]
        if not record or record.get('status') != 'ok' or not (all_answers or item['human_review_required']):
            continue
        question = questions[call['question_id']]
        answer = next((i for i in question.get('instances', []) if i['instance_id'] == call['instance_id']), question)
        grade = item.get('grade', {})
        rows.append(dict(plan_id=ctx.plan['plan_id'], call_id=call['call_id'],
            answer_sha256=record['answer_sha256'], model=call['model'], round=call['round'],
            item_id=call['question_id'] if call['instance_id'] == 'single' else call['instance_id'],
            question=call['question_text'], reference_answer=answer['answer_text'],
            candidate_answer=record['answer_text'], suggested_verdict=grade.get('verdict', ''),
            suggested_reason=grade.get('reason', ''), verdict='', evidence='', reason=''))
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('w', newline='', encoding='utf-8-sig') as handle:
        writer = csv.DictWriter(handle, REVIEW_FIELDS)
        writer.writeheader(); writer.writerows(rows)
    return {'review_rows': len(rows), 'output': str(output)}


def review_import(ctx, csv_path, reviewer):
    if not reviewer.strip():
        raise ValueError('actual reviewer name is required')
    with csv_path.open(newline='', encoding='utf-8-sig') as handle:
        rows = list(csv.DictReader(handle))
    updates, seen = [], set()
    calls = {call['call_id']: call for call in ctx.plan['calls']}
    questions = {q['question_id']: q for q in protocol._questions(ctx.card)}
    for row in rows:
        verdict = (row.get('verdict') or '').strip()
        if not verdict:
            continue
        cid = row.get('call_id')
        if cid in seen or cid not in ctx.records:
            raise ValueError('duplicate or unknown review call')
        seen.add(cid)
        record = ctx.records[cid]
        if record.get('status') != 'ok' or row.get('plan_id') != ctx.plan['plan_id'] or row.get('answer_sha256') != record.get('answer_sha256'):
            raise ValueError('stale review or technically incomplete answer')
        call = calls[cid]
        question = questions[call['question_id']]
        answer = next((i for i in question.get('instances', []) if i['instance_id'] == call['instance_id']), question)
        displayed = dict(candidate_answer=record['answer_text'], question=call['question_text'],
                         reference_answer=answer['answer_text'], model=call['model'], round=str(call['round']),
                         item_id=call['question_id'] if call['instance_id'] == 'single' else call['instance_id'])
        if any(row.get(key) != value for key, value in displayed.items()):
            raise ValueError('review displayed question/answer/identity changed; export the current review CSV again')
        reason = (row.get('reason') or '').strip()
        evidence = (row.get('evidence') or '').strip() or '待评价'
        if verdict not in protocol.VERDICTS or not reason or evidence not in score_workbook.EVIDENCE:
            raise ValueError('review needs a valid verdict, short reason and evidence label')
        review = dict(plan_id=ctx.plan['plan_id'], call_id=cid,
                      answer_sha256=record['answer_sha256'], source='human', reviewer=reviewer.strip(),
                      verdict=verdict, reason=reason, evidence=evidence)
        if protocol._grade_issue(ctx.plan, call, record, review, human=True):
            raise ValueError('invalid human review binding')
        updates.append((record, review))
    # Validate every row before changing anything. Original machine grades survive.
    for record, review in updates:
        if record.get('human_review') != review:
            if record.get('human_review'):
                record.setdefault('human_review_history', []).append(record['human_review'])
            record['human_review'] = review
    if updates:
        save(ctx.folder/'records.json', ctx.records)
        save(ctx.folder/'summary.json', protocol.summarize(ctx.plan, ctx.records))
    return {'applied_rows': len(updates), 'reviewer': reviewer.strip()}


def inner_zip(case_dir):
    paths = list(case_dir.glob('*_VideoQA.zip'))
    if len(paths) != 1:
        raise ValueError('case needs exactly one *_VideoQA.zip')
    return paths[0]


def export_case(ctx, case_dir, output):
    if output.exists():
        raise ValueError('export destination exists; use a new snapshot directory')
    tool_zip = inner_zip(case_dir)
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='videoqa-export-', dir=output.parent) as temp:
        staged = Path(temp)/'case'; staged.mkdir()
        result = export_rollout.run(SimpleNamespace(tool_zip=tool_zip,
            bilingual_card=ctx.paths['card'], audit=ctx.paths['audit'], run_dir=ctx.folder, output=staged/'rollout'))
        video_dir = staged/'rollout'/ctx.plan['video_id']
        score_workbook.build_scores(video_dir/'scores_input.csv', video_dir/'scores.xlsx', ctx.plan['instances_per_round'])
        shutil.copy2(tool_zip, staged/tool_zip.name)
        if (case_dir/'qc-report.md').is_file():
            shutil.copy2(case_dir/'qc-report.md', staged/'qc-report.md')
        staged.rename(output)
    return {'output': str(output), 'score_rows': result['score_rows'],
            'auto_gate': ctx.report['auto_gate'], 'verified_gate': ctx.report['verified_gate']}


def two_round_outcome(ctx, target_rounds=None, expected_models=None):
    expected = tuple(expected_models) if expected_models else tuple(
        ctx.plan.get('config', {}).get('active_models') or ctx.plan.get('models') or protocol.MODELS
    )
    n_rounds = int(target_rounds) if target_rounds else 2
    if n_rounds < 1:
        n_rounds = 1
    round_nums = tuple(range(1, n_rounds + 1))
    models = {}
    for model in ctx.report['models']:
        if model['model'] not in expected:
            continue
        rounds = {row['round']: row['auto_outcome'] for row in model['rounds']}
        models[model['model']] = [rounds.get(n, 'not_run') for n in round_nums]
    complete = set(models) == set(expected) and all(
        outcome in ('success', 'failure') for pair in models.values() for outcome in pair)
    target_fail = ['failure'] * n_rounds
    passing = [model for model, pair in models.items() if pair == target_fail]
    return {'rule': 'two_rounds_any_model', 'target_rounds': n_rounds,
            'status': ('pass' if passing else 'fail') if complete else 'pending',
            'passing_models': passing, 'automatic_round_outcomes': models, 'video_id': ctx.plan['video_id'],
            'plan_id': ctx.plan['plan_id'], 'scope': 'internal automatic evaluation'}


def archive_result(ctx, snapshot, output_dir, job_id, *, target_rounds=None, expected_models=None, skipped_models=None):
    """Package current evaluation records without claiming external QC approval."""
    import zipfile
    outcome = two_round_outcome(ctx, target_rounds=target_rounds, expected_models=expected_models)
    if expected_models is not None:
        outcome['invoked_models'] = list(expected_models)
    if skipped_models is not None:
        outcome['skipped_models'] = list(skipped_models)
    if outcome['status'] == 'pending':
        raise ValueError('All active models must complete their first two rounds')
    output_dir.mkdir(parents=True, exist_ok=True)
    identity = protocol.digest({'outcome':outcome, 'records':ctx.records,
                                'budget':json.loads((ctx.root/'budget.json').read_text(encoding='utf-8'))})[:12]
    output = output_dir/f"{ctx.plan['video_id']}_{job_id}_{identity}_results.zip"
    if output.is_file():
        with zipfile.ZipFile(output) as archive:
            if archive.testzip() is None and json.loads(archive.read('evaluation.json')) == outcome:
                return output, outcome
        raise ValueError('Existing evaluation archive failed verification')
    members = {'records/plan.json':ctx.folder/'plan.json', 'records/records.json':ctx.folder/'records.json',
               'records/run.json':ctx.root/'run.json', 'records/budget.json':ctx.root/'budget.json',
               'source/questions.bilingual.json':ctx.paths['card'], 'source/audit.production.json':ctx.paths['audit'],
               'decisions.csv':snapshot/'decisions.csv'}
    for folder in (snapshot/'case'/'rollout', ctx.root/'failed_attempts', ctx.root/'operator_stop'):
        for path in folder.rglob('*'):
            if path.is_file():
                members[f'{folder.name}/{path.relative_to(folder).as_posix()}'] = path
    report = snapshot/'case'/'qc-report.md'
    if report.is_file():
        members['qc-report.md'] = report
    # Preserve prior version audit logs for this same video. Media is represented by hashes in each plan.
    for version in ctx.root.parent.glob('run*'):
        if version == ctx.root or not (version/'run.json').is_file():
            continue
        prior = json.loads((version/'run.json').read_text(encoding='utf-8'))
        if prior.get('video_id') != ctx.plan['video_id']:
            continue
        folder = version/prior['result_dir']
        for path in (version/'run.json', version/'budget.json', folder/'plan.json', folder/'records.json'):
            if path.is_file():
                members[f'history/{version.name}/{path.name}'] = path
        for audit_dir in ('failed_attempts', 'operator_stop'):
            for path in (version/audit_dir).rglob('*.json'):
                members[f'history/{version.name}/{audit_dir}/{path.relative_to(version/audit_dir).as_posix()}'] = path
    with tempfile.TemporaryDirectory(prefix='result-stage-', dir=output_dir) as stage:
        pending = Path(stage)/output.name
        with zipfile.ZipFile(pending,'w',zipfile.ZIP_DEFLATED) as archive:
            archive.writestr('evaluation.json',json.dumps(outcome,ensure_ascii=False,indent=2))
            archive.writestr('records/summary.json',json.dumps(ctx.report,ensure_ascii=False,indent=2))
            for name,path in members.items():
                archive.write(path,name)
        with zipfile.ZipFile(pending) as archive:
            if archive.testzip() is not None:
                raise ValueError('Evaluation archive failed CRC verification')
        pending.replace(output)
    return output, outcome


def finalize(ctx, case_dir, output, confirmed):
    if ctx.report['verified_gate'] != 'pass':
        raise ValueError('verified gate is not pass; resolve missing models, identity or review first')
    # Reproduce current scores from frozen records and compare, rather than trusting
    # edited CSV/workbook values or a stale export after a review correction.
    with tempfile.TemporaryDirectory(prefix='videoqa-final-check-') as temp:
        exported = export_rollout.run(SimpleNamespace(tool_zip=inner_zip(case_dir),
            bilingual_card=ctx.paths['card'], audit=ctx.paths['audit'], run_dir=ctx.folder, output=Path(temp)))
        expected = score_workbook.read_csv(Path(exported['output'])/'scores_input.csv')
        reference_dir = Path(exported['output'])
        actual_dir = case_dir/'rollout'/ctx.plan['video_id']
        for source in reference_dir.rglob('*'):
            if source.is_file() and source.name.endswith(('.request.json', '.response.json')):
                actual_file = actual_dir/source.relative_to(reference_dir)
                if not actual_file.is_file() or source.read_bytes() != actual_file.read_bytes():
                    raise ValueError('exported request/response differs from frozen run; export a fresh snapshot')
    folder = case_dir/'rollout'/ctx.plan['video_id']
    actual = case_pack.score_rows((folder/'scores.xlsx').read_bytes())
    if actual != expected:
        raise ValueError('scores.xlsx differs from verified run records; export a fresh snapshot')
    return case_pack.pack(SimpleNamespace(tool_zip=inner_zip(case_dir), qc_report=case_dir/'qc-report.md',
        rollout=case_dir/'rollout', output=output, platform_report_confirmed=confirmed))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    for name in ('review-export', 'review-import', 'export', 'finalize'):
        sub = commands.add_parser(name)
        sub.add_argument('--run-dir', required=True, type=Path)
        if name == 'review-import':
            sub.add_argument('--csv', required=True, type=Path)
            sub.add_argument('--reviewer', required=True)
        else:
            sub.add_argument('--output', required=True, type=Path)
        if name == 'review-export':
            sub.add_argument('--all-answers', action='store_true')
        if name in ('export', 'finalize'):
            sub.add_argument('--case-dir', required=True, type=Path)
        if name == 'finalize':
            sub.add_argument('--platform-report-confirmed', action='store_true')
    args = parser.parse_args()
    try:
        from run import run_lock
        with run_lock(args.run_dir):
            ctx = context(args.run_dir)
            if args.command == 'review-export':
                result = review_export(ctx, args.output, args.all_answers)
            elif args.command == 'review-import':
                result = review_import(ctx, args.csv, args.reviewer)
                from run import refresh_status
                refresh_status(args.run_dir)
            elif args.command == 'export':
                result = export_case(ctx, args.case_dir, args.output)
            else:
                result = finalize(ctx, args.case_dir, args.output, args.platform_report_confirmed)
        print(json.dumps(result, ensure_ascii=False))
    except (ValueError, OSError, KeyError, TypeError) as error:
        parser.exit(2, f'{type(error).__name__}: {error}\n')


if __name__ == '__main__':
    main()
