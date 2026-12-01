#!/usr/bin/env python3
"""Portable VideoQA job setup, structural validation, packaging, and QC preparation."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT/'review'))
from review.build_review import build, validate_card, digest, rubric_digest
from review.import_edits import english_card


GATES = ('material', 'structure', 'problem_solving', 'form_semantics', 'correctness', 'temporal_necessity', 'language', 'difficulty')
CHECKS = {'task', 'temporal', 'visual', 'unique', 'form'}
PATTERNS = {'rule_application', 'occlusion_tracking', 'spatial_reconstruction', 'controlled_counterfactual',
            'mechanism_reconciliation', 'narrative_inference', 'narrative_structure', 'symbolic_inference',
            'group_relations', 'dyadic_influence', 'social_inference', 'taught_rule_application', 'lower_level', 'other'}


def unit_ids(q):
    return [q['question_id']+'/'+i['instance_id'] for i in q['instances']] if 'instances' in q else [q['question_id']]


def check_rubric(record, label):
    rubric = record.get('answer_rubric')
    if not isinstance(rubric, dict):
        raise ValueError(f'{label}: answer_rubric is required')
    for field in ('required_claims', 'acceptable_variants', 'key_contradictions', 'rejected_alternatives'):
        value = rubric.get(field, [])
        if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
            raise ValueError(f'{label}: {field} must be a list of nonempty claims')
        if field == 'required_claims' and not value:
            raise ValueError(f'{label}: necessary answer facts are missing')


def check_compact(q, record, level):
    check = record.get('quality_check', {})
    if check.get('pattern') not in PATTERNS:
        raise ValueError(f"{q['question_id']}: choose a quality_check.pattern")
    covered = check.get('covered_ids', [])
    if not isinstance(covered, list) or sorted(covered) != sorted(unit_ids(q)):
        raise ValueError(f"{q['question_id']}: quality_check must cover every answer instance")
    passed = check.get('passed', [])
    if not isinstance(passed, list) or not all(isinstance(x, str) for x in passed) or not CHECKS.issubset(set(passed)):
        raise ValueError(f"{q['question_id']}: content checks remain incomplete")
    if not isinstance(check.get('basis'), str) or not check['basis'].strip():
        raise ValueError(f"{q['question_id']}: one evidence relation is required")
    issues = check.get('issues', [])
    if not isinstance(issues, list) or any(not isinstance(x, dict) or x.get('code') != 'L3_FALLBACK' or not x.get('detail') for x in issues):
        raise ValueError(f"{q['question_id']}: resolve content issues before build")
    if level == 'L3' and ('l3' not in passed or issues):
        raise ValueError(f"{q['question_id']}: L3 fit has not passed")
    if level != 'L3' and ('l3' in passed or not issues):
        raise ValueError(f"{q['question_id']}: document L3_FALLBACK reason")


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def write(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)+'\n', encoding='utf-8')


def media_info(video: Path) -> dict:
    if not video.is_file():
        raise ValueError(f'video missing: {video}')
    if not shutil.which('ffprobe'):
        raise ValueError('ffprobe is required; install FFmpeg and retry')
    command = ['ffprobe', '-v', 'error', '-show_entries', 'format=duration:stream=codec_type,width,height', '-of', 'json', str(video)]
    result = subprocess.run(command, capture_output=True, text=True, check=False)
    if result.returncode:
        raise ValueError('ffprobe failed: '+result.stderr.strip()[:300])
    data = json.loads(result.stdout)
    streams = [s for s in data.get('streams', []) if s.get('codec_type') == 'video']
    if not streams:
        raise ValueError('no video stream')
    stream = streams[0]
    duration = float(data.get('format', {}).get('duration', 0))
    width, height = int(stream.get('width', 0)), int(stream.get('height', 0))
    if not 300 <= duration <= 900:
        raise ValueError(f'video duration {duration:.3f}s is outside 300–900s')
    if min(width, height) < 720:
        raise ValueError(f'video short side {min(width, height)}px is below 720px')
    return {'duration_sec': duration, 'width': width, 'height': height, 'bytes': video.stat().st_size}


def no_cjk(value, label):
    if isinstance(value, str) and re.search(r'[\u3400-\u9fff\uf900-\ufaff]', value):
        raise ValueError(f'{label} contains Chinese characters in an English-only field')


def check_job(job: Path) -> dict:
    video, card_path, audit_path = (job/name for name in ('video.mp4', 'questions.bilingual.json', 'audit.production.json'))
    info, card, audit = media_info(video), read(card_path), read(audit_path)
    counts = validate_card(card)
    if not re.fullmatch(r'[A-Za-z0-9_.-]+', card['video_id']):
        raise ValueError('video_id must be safe as a case folder and file name')
    if not all(counts[form] > 0 for form in ('ordinary', 'multi_time', 'dialogue')):
        raise ValueError('all three question forms must be represented by real scored questions')
    taxonomy = read(ROOT/'review'/'question_taxonomy.json')
    subcategory_levels = {sub['value']: group['value'] for group in taxonomy for sub in group['subcategories']}
    allowed_subcategories = set(subcategory_levels)
    if abs(float(card['duration_sec'])-info['duration_sec']) > 1:
        raise ValueError('card duration differs from media by more than one second')
    if card.get('video_file') != 'video.mp4':
        raise ValueError('card.video_file must be video.mp4')
    for key in ('video_title', 'video_category', 'video_subcategory'):
        if not isinstance(card.get(key), str) or not card[key].strip():
            raise ValueError(f'card.{key} is required')
    english = english_card(card)
    existing_english = job/'questions.json'
    if existing_english.is_file() and read(existing_english) != english:
        raise ValueError('questions.json differs from the reviewed bilingual card; update the English card before packaging')
    def scan(obj, path='card'):
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in ('video_title', 'question_text', 'answer_text', 'evidence_text'):
                    no_cjk(value, f'{path}.{key}')
                scan(value, f'{path}.{key}')
        elif isinstance(obj, list):
            for index, value in enumerate(obj):
                scan(value, f'{path}[{index}]')
    scan(english)
    rows = card['questions']+[q for group in card['dialogues'] for q in group]
    for q in rows:
        if q.get('question_subcategory') not in allowed_subcategories:
            raise ValueError(f"{q.get('question_id', 'unknown')}: question subcategory is not in the supplier taxonomy")
    rubric_rows = audit.get('questions')
    if audit.get('video_id') != card['video_id'] or not isinstance(rubric_rows, list):
        raise ValueError('audit.video_id or audit.questions does not match the card')
    rubrics = {q.get('question_id'): q for q in rubric_rows if isinstance(q, dict)}
    if len(rubrics) != len(rows) or set(rubrics) != {q['question_id'] for q in rows}:
        raise ValueError('audit must include one answer rubric record per scored question')
    metadata_path = job/'job.json' if (job/'job.json').is_file() else job/'review_manifest.json'
    metadata = read(metadata_path) if metadata_path.is_file() else {}
    admission = metadata.get('admission')
    if admission:
        if (admission.get('video_sha256') != digest(video) or admission.get('category') != card['video_category']
                or admission.get('subcategory') != card['video_subcategory']):
            raise ValueError('video or classification changed since source admission; reassess sourcing before build')
    for q in rows:
        record = rubrics[q['question_id']]
        if metadata.get('quality_contract') == 'compact-v1':
            check_compact(q, record, subcategory_levels[q['question_subcategory']])
        elif metadata.get('l3_contract') == 'v1':
            alignment = record.get('l3_alignment')
            level = subcategory_levels[q['question_subcategory']]
            if not isinstance(alignment, dict) or alignment.get('level') != level or alignment.get('subcategory') != q['question_subcategory']:
                raise ValueError(f"{q['question_id']}: l3_alignment level/subcategory must match the official taxonomy")
            for field in ('reasoning_operation', 'lower_level_shortcut', 'ambiguity_check'):
                if not isinstance(alignment.get(field), str) or not alignment[field].strip():
                    raise ValueError(f"{q['question_id']}: l3_alignment.{field} is required")
            if (not isinstance(alignment.get('decisive_evidence'), list) or not alignment['decisive_evidence']
                    or not all(isinstance(item, str) and item.strip() for item in alignment['decisive_evidence'])):
                raise ValueError(f"{q['question_id']}: l3_alignment.decisive_evidence is required")
            if alignment.get('verdict') != 'pass':
                raise ValueError(f"{q['question_id']}: L3 alignment review must pass before build")
            if level != 'L3' and not str(alignment.get('exception_reason', '')).strip():
                raise ValueError(f"{q['question_id']}: explain why an L1/L2 fallback is necessary")
        if 'instances' in q:
            items = record.get('instances', [])
            if not isinstance(items, list) or not all(isinstance(x, dict) for x in items):
                raise ValueError(f"{q['question_id']}: instance rubric records must be a list")
            instance_records = {x.get('instance_id'): x for x in items}
            if len(instance_records) != len(items) or set(instance_records) != {i['instance_id'] for i in q['instances']}:
                raise ValueError(f"{q['question_id']}: instance rubrics must match the card exactly")
            for instance in q['instances']:
                check_rubric(instance_records[instance['instance_id']], q['question_id']+'/'+instance['instance_id'])
        else:
            check_rubric(record, q['question_id'])
    return {'video_id': card['video_id'], 'counts': counts, 'media': info, 'english_card': english}


def init_job(args):
    video, job = args.video.expanduser().resolve(), args.out.expanduser().resolve()
    info = media_info(video)
    from sourcing.catalog import validate_receipt
    receipt = validate_receipt(args.admission.expanduser().resolve(), video, args.category, args.subcategory)
    if args.source_url and args.source_url != receipt['source_url']:
        raise ValueError('source URL differs from admitted candidate; use the receipt URL')
    if job.exists():
        raise ValueError(f'job path already exists: {job}')
    if video.suffix.lower() != '.mp4':
        raise ValueError('source must be an MP4')
    for label, value in [('title', args.title), ('category', args.category), ('subcategory', args.subcategory)]:
        if not value.strip():
            raise ValueError(f'{label} is required')
        no_cjk(value, label)
    job.mkdir(parents=True)
    shutil.copy2(video, job/'video.mp4')
    identifier = re.sub(r'[^A-Za-z0-9_-]+', '_', job.name).strip('_') or 'videoqa'
    card = {'video_id': identifier, 'video_title': args.title, 'video_file': 'video.mp4',
            'duration_sec': info['duration_sec'], 'video_category': args.category,
            'video_subcategory': args.subcategory, 'questions': [], 'dialogues': []}
    write(job/'questions.bilingual.json', card)
    write(job/'audit.production.json', {'video_id': identifier, 'reviewer_type': 'pending',
        'gates': {name: {'status': 'pending', 'note': '尚未审核'} for name in GATES}, 'questions': []})
    admission = {key: receipt[key] for key in ('candidate_id', 'video_sha256', 'category', 'subcategory')}
    write(job/'job.json', {'source_url': receipt['source_url'], 'source_video': str(video),
                          'media_probe': info, 'status': 'draft', 'quality_contract': 'compact-v1', 'admission': admission,
                          'source_targets': receipt.get('admitted_targets', [])})
    print(json.dumps({'job': str(job), 'video_id': identifier, 'media': info}, ensure_ascii=False))


def build_job(args):
    job, output = args.job.expanduser().resolve(), args.output.expanduser().resolve()
    result = check_job(job)
    if output.exists():
        raise ValueError(f'output already exists: {output}; use a new version directory')
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='videoqa-build-', dir=output.parent) as temp:
        stage = Path(temp)/'result'
        stage.mkdir()
        for name in ('video.mp4', 'questions.bilingual.json', 'audit.production.json'):
            shutil.copy2(job/name, stage/name)
        write(stage/'questions.json', result['english_card'])
        metadata = read(job/'job.json') if (job/'job.json').is_file() else {}
        if not metadata and (job/'review_manifest.json').is_file():
            metadata = read(job/'review_manifest.json')
            previous = metadata.get('videos', [])
            metadata['source_url'] = previous[0].get('source_url', '') if previous else ''
        write(stage/'review_manifest.json', {'l3_contract': metadata.get('l3_contract'),
            'quality_contract': metadata.get('quality_contract'), 'admission': metadata.get('admission'), 'videos': [{'id': result['video_id'],
            'card_path': 'questions.bilingual.json', 'audit_path': 'audit.production.json',
            'video_path': 'video.mp4', 'source_url': metadata.get('source_url', '')}]})
        build(stage/'review_manifest.json', stage/'review.html')
        case = stage/'case'
        case.mkdir()
        inner_zip = case/(result['video_id']+'_VideoQA.zip')
        rollout_video = case/'rollout'/result['video_id']
        rollout_video.mkdir(parents=True)
        shutil.copy2(stage/'questions.json', rollout_video/'questions.json')
        with zipfile.ZipFile(inner_zip, 'w', allowZip64=True) as archive:
            archive.write(stage/'video.mp4', 'video.mp4', compress_type=zipfile.ZIP_STORED)
            archive.write(stage/'questions.json', 'questions.json', compress_type=zipfile.ZIP_DEFLATED)
        with zipfile.ZipFile(stage/'reviewer.zip', 'w', allowZip64=True) as archive:
            for name in ('video.mp4', 'questions.json', 'questions.bilingual.json', 'audit.production.json', 'review_manifest.json', 'review.html'):
                archive.write(stage/name, 'review/'+name, compress_type=zipfile.ZIP_STORED if name.endswith('.mp4') else zipfile.ZIP_DEFLATED)
        for path in (inner_zip, stage/'reviewer.zip'):
            with zipfile.ZipFile(path) as archive:
                if archive.testzip() is not None:
                    raise ValueError(f'{path.name} failed ZIP integrity check')
        stage.rename(output)
    print(json.dumps({'output': str(output), 'question_count': result['counts']['scored'],
                      'case_directory': str(output/'case'), 'inner_zip': str(output/'case'/(result['video_id']+'_VideoQA.zip')),
                      'reviewer_zip': str(output/'reviewer.zip'),
                      'quality_status': 'structural_checks_only; platform and Gemini gates remain pending'}, ensure_ascii=False))


def qc_prepare(args):
    script = ROOT/'vendor'/'videoqa-answer-audit'/'scripts'/'tapflow.py'
    if not script.is_file():
        raise ValueError('bundled official QC skill is missing')
    output = args.out.expanduser().resolve()
    if output.exists():
        raise ValueError('QC output already exists; use a new run directory')
    output.mkdir(parents=True)
    result = subprocess.run([sys.executable, str(script), 'prepare', str(args.zip.expanduser().resolve()),
                             '--work', str(output/'work'), '--reports', str(output/'reports')],
                            capture_output=True, text=True, check=False)
    (output/'stdout.json').write_text(result.stdout, encoding='utf-8')
    (output/'stderr.txt').write_text(result.stderr, encoding='utf-8')
    if result.returncode:
        raise ValueError(f'official prepare failed; see {output}/stderr.txt')
    print(result.stdout.strip())


def stamp_language(args):
    job = args.job.expanduser().resolve()
    card, audit = read(job/'questions.bilingual.json'), read(job/'audit.production.json')
    lang = audit.get('language_review', {})
    expected = [u for q in card['questions']+[q for group in card['dialogues'] for q in group] for u in unit_ids(q)]
    if (lang.get('verdict') != 'pass' or lang.get('all_en_zh_checked') is not True or lang.get('unresolved_issues')
            or sorted(lang.get('covered_ids', [])) != sorted(expected) or not lang.get('editor') or not lang.get('semantic_reviewer')):
        raise ValueError('complete the actual language/semantic review before binding its hashes')
    lang['reviewed_card_sha256'] = digest(job/'questions.bilingual.json')
    lang['reviewed_rubric_sha256'] = rubric_digest(audit)
    audit.setdefault('gates', {})['language'] = {'status': 'pass', 'note': 'See current language_review'}
    write(job/'audit.production.json', audit)
    print(json.dumps({'language_binding': 'updated', 'covered_units': len(expected)}))


def prepare_audit(args):
    """Create mechanical IDs/coverage fields; content and approvals remain empty."""
    job = args.job.expanduser().resolve()
    card = read(job/'questions.bilingual.json')
    validate_card(card)
    output = args.output.expanduser().resolve() if args.output else job/'audit.production.json'
    if output.exists():
        old = read(output)
        expected_init = {'video_id', 'reviewer_type', 'gates', 'questions'}
        if (set(old) - expected_init or old.get('questions') != [] or old.get('reviewer_type') != 'pending'
                or any(v.get('status') != 'pending' for v in old.get('gates', {}).values())):
            raise ValueError('audit already has work; preserve it or choose a new --output')
    records, covered = [], []
    for q in card['questions']+[q for group in card['dialogues'] for q in group]:
        ids = unit_ids(q); covered.extend(ids)
        row = {'question_id': q['question_id'], 'quality_check': {
            'pattern': 'other', 'covered_ids': ids, 'passed': [], 'issues': [], 'basis': ''}}
        if 'instances' in q:
            row['instances'] = [{'instance_id': i['instance_id'], 'answer_rubric': {'required_claims': []}} for i in q['instances']]
        else:
            row['answer_rubric'] = {'required_claims': []}
        records.append(row)
    audit = {'video_id': card['video_id'], 'reviewer_type': 'pending', 'questions': records,
             'language_review': {'covered_ids': covered, 'editor': '', 'semantic_reviewer': '',
                'all_en_zh_checked': False, 'verdict': 'pending', 'unresolved_issues': []}}
    write(output, audit)
    print(json.dumps({'audit': str(output), 'questions': len(records), 'answer_items': len(covered),
                      'status': 'unreviewed_skeleton'}, ensure_ascii=False))


def doctor():
    report = {'python': sys.version.split()[0], 'python_supported': sys.version_info >= (3, 10), 'ffprobe': shutil.which('ffprobe'),
              'ffmpeg': shutil.which('ffmpeg'), 'pi': shutil.which('pi'),
              'skill_bundled': (ROOT/'skill'/'video-qa-hard-temporal'/'SKILL.md').is_file(),
              'official_qc_bundled': (ROOT/'vendor'/'videoqa-answer-audit'/'SKILL.md').is_file(),
              'api_key_configured': bool(os.getenv('GEMINI_API_KEY') or os.getenv('GOOGLE_API_KEY'))}
    print(json.dumps(report, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('doctor')
    init = sub.add_parser('init')
    for flag in ('video', 'out'):
        init.add_argument('--'+flag, required=True, type=Path)
    for flag in ('title', 'category', 'subcategory'):
        init.add_argument('--'+flag, required=True)
    init.add_argument('--source-url', default='')
    init.add_argument('--admission', required=True, type=Path, help='Sourcing reservation receipt for this video')
    check = sub.add_parser('check'); check.add_argument('--job', required=True, type=Path)
    stamp = sub.add_parser('stamp-language'); stamp.add_argument('--job', required=True, type=Path)
    prepare = sub.add_parser('prepare-audit'); prepare.add_argument('--job', required=True, type=Path); prepare.add_argument('--output', type=Path)
    build = sub.add_parser('build'); build.add_argument('--job', required=True, type=Path); build.add_argument('--output', required=True, type=Path)
    qc = sub.add_parser('qc-prepare'); qc.add_argument('--zip', required=True, type=Path); qc.add_argument('--out', required=True, type=Path)
    args = parser.parse_args()
    try:
        if args.command == 'doctor': doctor()
        elif args.command == 'init': init_job(args)
        elif args.command == 'check':
            result = check_job(args.job.expanduser().resolve()); result.pop('english_card'); print(json.dumps(result, ensure_ascii=False))
        elif args.command == 'build': build_job(args)
        elif args.command == 'stamp-language': stamp_language(args)
        elif args.command == 'prepare-audit': prepare_audit(args)
        elif args.command == 'qc-prepare': qc_prepare(args)
    except (ValueError, KeyError, OSError, TypeError, json.JSONDecodeError) as error:
        parser.exit(2, f'{type(error).__name__}: {error}\n')


if __name__ == '__main__':
    main()
