#!/usr/bin/env python3
"""Export genuine frozen Gemini run records into the requested per-item handoff layout."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote
import zipfile

from score_workbook import EVIDENCE, FIELDS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/'api'))
import protocol_v3 as protocol


def sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024*1024), b''):
            h.update(chunk)
    return h.hexdigest()


def items(card: dict) -> list[str]:
    result = []
    for question in card['questions']:
        result.extend(i['instance_id'] for i in question['instances']) if 'instances' in question else result.append(question['question_id'])
    for group in card['dialogues']:
        result.extend(q['question_id'] for q in group)
    if len(result) != len(set(result)):
        raise ValueError('duplicate answer item ID')
    return result


def score_row(record: dict | None, outcome: dict | None) -> dict:
    """Project validated outcomes without asking a model to transcribe scores.

    Automatic correct answers may count under protocol v3. A zero requires a
    hash-bound human review; raw model suggestions remain separate. Semantic
    agreement is not proof that visual evidence was evaluated.
    """
    suggestion = (record or {}).get('grade')
    if not isinstance(suggestion, dict):
        suggestion = {}
    row = {'judgement': '未完成', 'score': '', 'evidence': '待评价', 'reason': '',
           'suggested_verdict': suggestion.get('verdict', ''),
           'suggested_reason': suggestion.get('reason', '')}
    if not record or record.get('status') != 'ok':
        return row
    outcome = outcome or {}
    verdict = outcome.get('verified_outcome')
    if verdict in ('correct', 'incorrect'):
        # summarize() only exposes a review here after validating its source,
        # reviewer, plan/call IDs and answer hash.
        review = outcome.get('human_review')
        grade = review or outcome.get('grade', {})
        row.update(judgement='正确' if verdict == 'correct' else '错误',
                   score='1' if verdict == 'correct' else '0', reason=grade['reason'])
        if review and review.get('evidence') in EVIDENCE:
            row['evidence'] = review['evidence']
    elif record.get('judge_error'):
        row['reason'] = '自动判分调用未完成；不能记为错误。'
    else:
        row['judgement'] = '待复核' if 'grade' in record or 'human_review' in record else '待评分'
    return row


def run(args) -> dict:
    destination = args.output.expanduser().resolve()
    with zipfile.ZipFile(args.tool_zip) as archive:
        if set(archive.namelist()) != {'video.mp4', 'questions.json'} or archive.testzip() is not None:
            raise ValueError('input must be an intact two-file submission ZIP')
        tool_card_bytes = archive.read('questions.json')
        tool_card = json.loads(tool_card_bytes)
        video_hash = hashlib.sha256(archive.read('video.mp4')).hexdigest()
    from sys import path as sys_path
    sys_path.insert(0, str(Path(__file__).resolve().parents[1]/'production'/'review'))
    from import_edits import english_card
    bilingual = json.loads(args.bilingual_card.read_text(encoding='utf-8'))
    if english_card(bilingual) != tool_card:
        raise ValueError('reviewed bilingual card does not match the final English submission ZIP')
    plan = json.loads((args.run_dir/'plan.json').read_text(encoding='utf-8'))
    records = json.loads((args.run_dir/'records.json').read_text(encoding='utf-8'))
    if sha(args.bilingual_card) != plan['card_sha256'] or sha(args.audit) != plan['audit_sha256'] or video_hash != plan['video_sha256']:
        raise ValueError('Gemini run is bound to a different card, audit or video version')
    summary = protocol.summarize(plan, records)
    outcomes = {item['call_id']: item for model in summary['models']
                for rnd in model['rounds'] for unit in rnd['units'] for item in unit['instances']}
    expected = items(tool_card)
    by_round = {}
    for call_id, record in records.items():
        issues = outcomes[call_id]['issues']
        if any(issue in issues for issue in ('response_provenance_mismatch', 'answer_hash_mismatch', 'empty_or_malformed_answer')):
            raise ValueError(f'{call_id}: invalid frozen response: '+', '.join(issues))
        key = (record.get('model'), record.get('round'))
        if key[0] not in ('gemini-4-argon','gemini-4-carbon','gemini-4-neon') or not isinstance(key[1], int) or not 1 <= key[1] <= 5:
            raise ValueError('run record has invalid model or round')
        item = record['instance_id'] if record.get('instance_id') not in (None, 'single') else record['question_id']
        if item not in expected:
            raise ValueError(f'run record has unknown answer item: {item}')
        group = by_round.setdefault(key, {})
        if item in group:
            raise ValueError(f'duplicate successful record for {key}/{item}')
        group[item] = record
        if record.get('status') == 'ok':
            request, response = record.get('solver_request'), record.get('solver_raw')
            if not isinstance(request, dict) or not isinstance(response, dict):
                raise ValueError(f'{key}/{item}: original request/response missing; cannot reconstruct or invent them')
            if request.get('model') != key[0]:
                raise ValueError(f'{key}/{item}: archived request model differs')
            if re.search(r'sk-[A-Za-z0-9_-]{16,}', json.dumps(request, ensure_ascii=False)):
                raise ValueError('credential-like text in archived request')
    # Validate all records before touching an existing case skeleton.
    if destination.exists() and not destination.is_dir():
        raise ValueError('rollout destination is not a directory')
    destination.mkdir(parents=True, exist_ok=True)
    video_dir = destination/tool_card['video_id']
    if video_dir.exists():
        if not video_dir.is_dir() or any(p.name != 'questions.json' for p in video_dir.iterdir()):
            raise ValueError('rollout video folder already contains records; use a new version directory')
        existing = video_dir/'questions.json'
        if existing.is_file() and existing.read_bytes() != tool_card_bytes:
            raise ValueError('case skeleton questions.json differs from the final inner ZIP')
    else:
        video_dir.mkdir()
    (video_dir/'questions.json').write_bytes(tool_card_bytes)
    score_rows = []
    for (model, round_number), group in sorted(by_round.items()):
        folder = video_dir/model/f'round-{round_number:02d}'
        folder.mkdir(parents=True)
        for item in expected:
            record = group.get(item)
            score_rows.append({'model': model, 'round': f'round-{round_number:02d}', 'item_id': item,
                               **score_row(record, outcomes.get(record['call_id']) if record else None)})
            if not record or record.get('status') != 'ok':
                continue
            request, response = record.get('solver_request'), record.get('solver_raw')
            filename = quote(item, safe='._-')
            (folder/(filename+'.request.json')).write_text(json.dumps(request, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
            (folder/(filename+'.response.json')).write_text(json.dumps(response, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    fields = [*FIELDS, 'suggested_verdict', 'suggested_reason']
    with (video_dir/'scores_input.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=fields)
        writer.writeheader();writer.writerows(score_rows)
    return {'video_id': tool_card['video_id'], 'answer_items_per_round': len(expected),
            'model_rounds': len(by_round), 'score_rows': len(score_rows),
            'scored_rows': sum(row['score'] in ('0', '1') for row in score_rows),
            'review_pending': sum(row['judgement'] == '待复核' for row in score_rows),
            'auto_gate': summary['auto_gate'], 'verified_gate': summary['verified_gate'], 'output': str(video_dir)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case-dir', type=Path, help='Infer inner ZIP and rollout destination from an aligned case directory')
    parser.add_argument('--review-folder', type=Path, help='Infer bilingual card and audit from the reviewer-saved folder')
    parser.add_argument('--tool-zip', type=Path)
    parser.add_argument('--bilingual-card', type=Path)
    parser.add_argument('--audit', type=Path)
    parser.add_argument('--run-dir', required=True, type=Path)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    if args.case_dir:
        candidates = list(args.case_dir.glob('*_VideoQA.zip'))
        if len(candidates) != 1:
            parser.error('--case-dir must contain exactly one *_VideoQA.zip')
        args.tool_zip = args.tool_zip or candidates[0]
        args.output = args.output or args.case_dir/'rollout'
    if args.review_folder:
        args.bilingual_card = args.bilingual_card or args.review_folder/'questions.bilingual.json'
        args.audit = args.audit or args.review_folder/'audit.production.json'
    if not all((args.tool_zip, args.bilingual_card, args.audit, args.output)):
        parser.error('provide --case-dir and --review-folder, or all explicit paths')
    try: print(json.dumps(run(args), ensure_ascii=False))
    except (ValueError, KeyError, OSError, TypeError, zipfile.BadZipFile) as error:
        parser.exit(2, f'{type(error).__name__}: {error}\n')


if __name__ == '__main__':
    main()
