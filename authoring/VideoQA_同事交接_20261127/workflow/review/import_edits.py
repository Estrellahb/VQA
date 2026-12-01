#!/usr/bin/env python3
"""Import an offline reviewer draft without changing a frozen production archive."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from build_review import validate_card


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


def read(path: Path):
    return json.loads(path.read_text(encoding='utf-8'), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))


def active_card(card: dict, dispositions: dict) -> dict:
    result = json.loads(json.dumps(card, ensure_ascii=False, allow_nan=False))
    result['questions'] = [q for i, q in enumerate(result['questions']) if dispositions.get(f'q:{i}', {}).get('status') != 'discarded']
    result['dialogues'] = [kept for g, group in enumerate(result['dialogues'])
                           if (kept := [q for t, q in enumerate(group) if dispositions.get(f'd:{g}:{t}', {}).get('status') != 'discarded'])]
    return result


def evidence_only(items: list) -> list:
    return [{k: e[k] for k in ('start_sec', 'end_sec', 'evidence_text') if k in e} for e in items]


def english_card(card: dict) -> dict:
    def question(q: dict) -> dict:
        keys = ('question_id', 'question_subcategory', 'question_text')
        result = {k: q[k] for k in keys if k in q}
        if 'instances' in q:
            result['instances'] = [{**{k: instance[k] for k in ('instance_id', 'query_time_sec', 'answer_text') if k in instance},
                                    'evidence': evidence_only(instance['evidence'])} for instance in q['instances']]
        else:
            result['answer_text'] = q['answer_text']
            result['evidence'] = evidence_only(q['evidence'])
        if 'depends_on_question_ids' in q:
            result['depends_on_question_ids'] = q['depends_on_question_ids']
        return result
    top = ('video_id', 'video_title', 'video_file', 'duration_sec', 'video_category', 'video_subcategory')
    return {**{k: card[k] for k in top if k in card},
            'questions': [question(q) for q in card['questions']],
            'dialogues': [[question(q) for q in group] for group in card['dialogues']]}


def run(bundle_path: Path, source: Path, output: Path) -> dict:
    if output.exists() and any(output.iterdir()):
        raise ValueError(f'output must be a new or empty directory: {output}')
    bundle, original = read(bundle_path), read(source / 'questions.bilingual.json')
    if bundle.get('kind') != 'videoqa_reviewer_draft' or bundle.get('schema_version') != 1:
        raise ValueError('not a supported reviewer draft')
    matches = [item for item in bundle.get('videos', []) if item.get('video_id') == original['video_id']]
    if len(matches) != 1:
        raise ValueError('bundle must contain exactly one matching video')
    item = matches[0]
    if item.get('source_card_sha256') != sha256(source / 'questions.bilingual.json'):
        raise ValueError('source bilingual card hash mismatch')
    if item.get('source_audit_sha256') != sha256(source / 'audit.production.json'):
        raise ValueError('source audit hash mismatch')
    if item.get('source_video_sha256') != sha256(source / 'video.mp4'):
        raise ValueError('source video hash mismatch')
    draft, dispositions = item.get('draft_card'), item.get('dispositions', {})
    if not isinstance(draft, dict) or draft.get('video_id') != original['video_id'] or not isinstance(dispositions, dict):
        raise ValueError('invalid draft card or dispositions')
    active = active_card(draft, dispositions)
    if active != item.get('active_card'):
        raise ValueError('active_card does not match draft_card and dispositions')
    issues = []
    try:
        counts = validate_card(active)
    except (ValueError, KeyError, TypeError) as exc:
        counts = None
        issues.append(str(exc))
    changed = []
    original_rows = [*original['questions'], *(q for group in original['dialogues'] for q in group)]
    draft_rows = [*draft['questions'], *(q for group in draft['dialogues'] for q in group)]
    for before, after in zip(original_rows, draft_rows):
        if before != after:
            changed.append({'source_question_id': before.get('question_id'), 'draft_question_id': after.get('question_id')})
    if len(original_rows) != len(draft_rows):
        issues.append('question slot layout changed; check dialogue grouping')
    report = {'kind': 'reviewer_draft_import', 'video_id': original['video_id'],
              'source_card_sha256': item['source_card_sha256'], 'source_video_sha256': item['source_video_sha256'],
              'changed_questions': changed, 'dispositions': dispositions, 'discarded': item.get('discarded', []),
              'reviewer_validation_issues': item.get('validation_issues', []), 'import_validation_issues': issues,
              'counts': counts, 'ready_for_reaudit': not issues,
              'formal_acceptance': 'not_run', 'old_qc_results_inherited': False}
    output.mkdir(parents=True, exist_ok=True)
    (output / 'questions.bilingual.draft.json').write_text(json.dumps(active, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (output / 'reviewer_edits.json').write_text(json.dumps(item, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if not issues:
        (output / 'questions.english.draft.json').write_text(json.dumps(english_card(active), ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (output / 'import_report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('bundle', type=Path, help='Exported videoqa-review-edits.json')
    parser.add_argument('--source', type=Path, required=True, help='Exact frozen video version directory')
    parser.add_argument('--output', type=Path, required=True, help='New draft output directory')
    args = parser.parse_args()
    try:
        report = run(args.bundle.resolve(), args.source.resolve(), args.output.resolve())
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(2, f'Import refused: {exc}\n')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
