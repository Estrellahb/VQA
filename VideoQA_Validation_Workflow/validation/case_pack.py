#!/usr/bin/env python3
"""Inspect and assemble final three-part VideoQA cases without inventing QC or Gemini data."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
from io import BytesIO
import json
from pathlib import Path
import posixpath
import re
from urllib.parse import quote
from xml.etree import ElementTree as ET
import zipfile

from score_workbook import EVIDENCE, JUDGEMENTS, MODELS, REQUIRED_MODELS, is_valid_model_id

NS = {'m': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main',
      'r': 'http://schemas.openxmlformats.org/officeDocument/2006/relationships',
      'p': 'http://schemas.openxmlformats.org/package/2006/relationships'}


def answer_item_ids(card):
    pairs = [(q['question_id'], i['instance_id']) if i else (q['question_id'], 'single')
             for q in card['questions'] for i in q.get('instances', [None])]
    pairs.extend((q['question_id'], 'single') for group in card['dialogues'] for q in group)
    labels = [q if i == 'single' else i for q, i in pairs]
    counts = Counter(labels)
    mapped = {pair: (f'{pair[0]}__{label}' if counts[label] > 1 else label)
              for pair, label in zip(pairs, labels)}
    if len(mapped) != len(pairs) or len(set(mapped.values())) != len(pairs):
        raise ValueError('duplicate answer item ID after namespacing')
    return mapped


def answer_items(card):
    return list(answer_item_ids(card).values())


def score_rows(content: bytes) -> list[dict]:
    with zipfile.ZipFile(BytesIO(content)) as archive:
        if archive.testzip() is not None:
            raise ValueError('scores.xlsx CRC failed')
        shared = []
        if 'xl/sharedStrings.xml' in archive.namelist():
            root = ET.fromstring(archive.read('xl/sharedStrings.xml'))
            shared = [''.join(t.text or '' for t in si.findall('.//m:t', NS)) for si in root.findall('m:si', NS)]
        workbook = ET.fromstring(archive.read('xl/workbook.xml'))
        rels = ET.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        targets = {r.get('Id'): r.get('Target') for r in rels}
        sheets = {s.get('name'): targets[s.get('{'+NS['r']+'}id')] for s in workbook.findall('.//m:sheet', NS)}
        if '逐题结果' not in sheets or '汇总' not in sheets:
            raise ValueError('scores.xlsx needs 逐题结果 and 汇总 sheets')
        target = sheets['逐题结果']
        path = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/'+target)
        root = ET.fromstring(archive.read(path))
        rows = []
        for row in root.findall('.//m:sheetData/m:row', NS):
            cells = {}
            for c in row.findall('m:c', NS):
                col = re.match(r'[A-Z]+', c.get('r', '')).group(0)
                v = c.find('m:v', NS)
                inline = c.find('m:is', NS)
                value = v.text if v is not None and v.text is not None else ''
                if c.get('t') == 's' and value:
                    value = shared[int(value)]
                elif inline is not None:
                    value = ''.join(t.text or '' for t in inline.findall('.//m:t', NS))
                cells[col] = value
            if cells.get('A') == '模型' and cells.get('C') == '题号':
                continue
            if is_valid_model_id(cells.get('A', '')) and re.fullmatch(r'round-0[1-5]', cells.get('B', '')):
                rows.append({'model': cells.get('A', ''), 'round': cells.get('B', ''), 'item_id': cells.get('C', ''),
                             'judgement': cells.get('D', ''), 'score': cells.get('E', ''),
                             'evidence': cells.get('F', ''), 'reason': cells.get('G', '')})
        return rows


def _extract_response_answer(res: dict) -> str:
    if isinstance(res.get('choices'), list) and res['choices']:
        raw_answer = str(res['choices'][0].get('message', {}).get('content', ''))
    elif isinstance(res.get('content'), list) and res['content']:
        raw_answer = ''.join(str(part.get('text', '')) for part in res['content'] if isinstance(part, dict) and part.get('type') == 'text')
    else:
        parts = res.get('candidates', [{}])[0].get('content', {}).get('parts', [])
        non_thought = [str(part.get('text', '')) for part in parts if isinstance(part, dict) and not part.get('thought')]
        raw_answer = ''.join(non_thought) if non_thought else ' '.join(
            str(part.get('text', '')) for part in parts if isinstance(part, dict))
    candidate = raw_answer.strip()
    if candidate.startswith('```') and candidate.endswith('```'):
        lines = candidate.splitlines()
        if len(lines) >= 2 and lines[0].strip().lower() in ('```', '```json') and lines[-1].strip() == '```':
            candidate = '\n'.join(lines[1:-1]).strip()
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed.get('answer_text') or parsed.get('answer') or raw_answer
    except (ValueError, TypeError):
        pass
    return raw_answer


def _request_text_blobs(req: dict) -> list[str]:
    blobs = []
    contents = req.get('contents')
    if isinstance(contents, list):
        for content in contents:
            if isinstance(content, dict) and isinstance(content.get('parts'), list):
                for part in content['parts']:
                    if isinstance(part, dict) and isinstance(part.get('text'), str):
                        blobs.append(part['text'])
    messages = req.get('messages')
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get('content')
            if isinstance(content, str):
                blobs.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and isinstance(part.get('text'), str):
                        blobs.append(part['text'])
    return blobs


def _request_contains_prior_answer(req: dict, req_text: str, dependency: str, prior_answer: str) -> bool:
    if not prior_answer:
        return False
    if prior_answer in req_text:
        return True
    for blob in _request_text_blobs(req):
        if prior_answer in blob:
            return True
        marker = 'INPUT DATA:\n'
        if marker in blob:
            try:
                payload = json.loads(blob.split(marker, 1)[1])
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get('prior_generated_turns'), list):
                for turn in payload['prior_generated_turns']:
                    if isinstance(turn, dict) and turn.get('question_id') == dependency and turn.get('answer_text') == prior_answer:
                        return True
    return False


def inspect_case(path: Path, *, manual_report_binding: bool = False) -> dict:
    issues, warnings = [], []
    with zipfile.ZipFile(path) as outer:
        if outer.testzip() is not None:
            raise ValueError('outer ZIP CRC failed')
        names = outer.namelist()
        inner_names = [n for n in names if '/' not in n and n.endswith('.zip')]
        if len(inner_names) != 1 or 'qc-report.md' not in names:
            raise ValueError('outer case needs exactly one two-file submission ZIP and qc-report.md at root')
        extras = [n for n in names if not (n in (*inner_names, 'qc-report.md') or n.startswith('rollout/'))]
        if extras:
            issues.append('unexpected outer ZIP files: '+', '.join(extras[:5]))
        with zipfile.ZipFile(BytesIO(outer.read(inner_names[0]))) as inner:
            if set(inner.namelist()) != {'video.mp4', 'questions.json'} or inner.testzip() is not None:
                raise ValueError('inner submission ZIP must contain exactly video.mp4 and questions.json')
            card_bytes = inner.read('questions.json')
            card = json.loads(card_bytes)
        video_id = card['video_id']
        base = f'rollout/{video_id}/'
        if base+'questions.json' not in names or outer.read(base+'questions.json') != card_bytes:
            issues.append('rollout/questions.json is not byte-identical to the tool ZIP')
        workbook = base+'scores.xlsx'
        if workbook not in names:
            raise ValueError('scores.xlsx missing from video rollout directory')
        report = outer.read('qc-report.md').decode('utf-8')
        card_hash = hashlib.sha256(card_bytes).hexdigest()
        report_bound = card_hash in report
        if not report_bound:
            warnings.append('qc-report.md does not contain the current questions.json SHA-256; manual version binding required')
        if '既有 AI 复核记录整理' in report or '用于展示交付格式' in report:
            issues.append('qc-report.md states that it is a format demonstration, not an original platform report')
        expected = answer_items(card)
        item_ids = answer_item_ids(card)
        instance_cutoffs = {item_ids[q['question_id'], instance['instance_id']]: instance['query_time_sec'] for q in card['questions']
                            for instance in q.get('instances', [])}
        dialogue_dependencies = {q['question_id']: q.get('depends_on_question_ids', []) for group in card['dialogues'] for q in group}
        if len(expected) != len(set(expected)):
            issues.append('duplicate answer item ID in card')
        rows = score_rows(outer.read(workbook))
        groups = defaultdict(dict)
        for row in rows:
            key = (row['model'], row['round'])
            if row['item_id'] in groups[key]:
                issues.append(f'duplicate score row: {key}/{row["item_id"]}')
            groups[key][row['item_id']] = row
            if row['item_id'] not in expected:
                issues.append(f'unknown scored item: {row["item_id"]}')
            if row['judgement'] not in JUDGEMENTS or row['evidence'] not in EVIDENCE:
                issues.append(f'invalid score/evidence label: {key}/{row["item_id"]}')
            if row['judgement'] in ('正确', '部分正确', '错误', '未作答'):
                if row['score'] != ('1' if row['judgement'] == '正确' else '0') or not row['reason']:
                    issues.append(f'invalid graded row: {key}/{row["item_id"]}')
            elif row['score']:
                issues.append(f'pending/incomplete row has score: {key}/{row["item_id"]}')
        simulated = 0
        request_records, response_answers = {}, {}
        model_round_summary = {}
        for (model, round_name), indexed in sorted(groups.items()):
            if not is_valid_model_id(model) or not re.fullmatch(r'round-0[1-5]', round_name):
                issues.append(f'invalid model or round: {model}/{round_name}')
            if set(indexed) != set(expected):
                issues.append(f'{model}/{round_name}: score rows do not cover all {len(expected)} answer items')
            scored = correct = 0
            for item, row in indexed.items():
                folder = base+model+'/'+round_name+'/'+quote(item, safe='._-')
                req_name, res_name = folder+'.request.json', folder+'.response.json'
                req_exists, res_exists = req_name in names, res_name in names
                if req_exists != res_exists:
                    issues.append(f'missing request/response mate: {model}/{round_name}/{item}')
                if row['score'] in ('0', '1'):
                    scored += 1;correct += row['score'] == '1'
                    if not req_exists or not res_exists:
                        issues.append(f'scored item lacks paired call: {model}/{round_name}/{item}')
                if req_exists and res_exists:
                    req, res = json.loads(outer.read(req_name)), json.loads(outer.read(res_name))
                    req_text = json.dumps(req, ensure_ascii=False)
                    request_records[(model, round_name, item)] = (req, req_text)
                    if req.get('model') != model:
                        issues.append(f'request model mismatch: {model}/{round_name}/{item}')
                    if not ((isinstance(req.get('contents'), list) and isinstance(req.get('generationConfig'), dict)) or (isinstance(req.get('messages'),list) and req.get('model')==model)):
                        issues.append(f'actual request body is incomplete: {model}/{round_name}/{item}')
                    if any(token in req_text for token in ('reference_answer', 'answer_rubric', 'question_text_zh')):
                        issues.append(f'answer/reference leaked into solver request: {model}/{round_name}/{item}')
                    if item in instance_cutoffs and 'endOffset' not in req_text and 'cutoff_sec' not in req_text:
                        warnings.append(f'{model}/{round_name}/{item}: prefix cutoff is not visible in the redacted request')
                    # Model attribution follows requested model; returned modelVersion must match requested model.
                    returned_mv = res.get('model') if (isinstance(res.get('choices'), list) or isinstance(res.get('content'), list)) else res.get('modelVersion')
                    if not (isinstance(returned_mv, str) and (
                        returned_mv == model or re.fullmatch(re.escape(model) + r'-\d{4}-\d{2}-\d{2}', returned_mv) is not None
                    )):
                        issues.append(f'response modelVersion mismatch ({returned_mv!r} != {model!r}): {model}/{round_name}/{item}')
                    if str(res.get('responseId', res.get('id',''))).startswith('SIMULATED-'):
                        simulated += 1
                    response_answers[(model, round_name, item)] = _extract_response_answer(res)
            model_round_summary.setdefault(model, []).append({'round': round_name, 'scored': scored,
                'correct': correct, 'expected': len(expected), 'all_correct': scored == len(expected) and correct == len(expected)})
        for (model, round_name, item), (req, request_text) in request_records.items():
            for dependency in dialogue_dependencies.get(item, []):
                prior_answer = response_answers.get((model, round_name, dependency))
                if not _request_contains_prior_answer(req, request_text, dependency, prior_answer):
                    issues.append(f'actual prior answer missing from dialogue request: {model}/{round_name}/{item} depends on {dependency}')
        if simulated:
            issues.append(f'{simulated} response IDs are marked SIMULATED; sample is not genuine Gemini evidence')
        non_legacy_models = any(m not in MODELS for m in model_round_summary)
        checked_models = sorted(model_round_summary) if non_legacy_models else list(dict.fromkeys([*REQUIRED_MODELS, *sorted(model_round_summary)]))
        for model in checked_models:
            rounds = model_round_summary.get(model, [])
            if not rounds:
                issues.append(f'{model}: no scored rounds')
                continue
            completed = [r for r in rounds if r['scored'] == len(expected)]
            if len(completed) != len(rounds):
                issues.append(f'{model}: incomplete or unreviewed round cannot count toward difficulty')
            consecutive_failures = any(not a['all_correct'] and not b['all_correct'] and int(b['round'][-2:]) == int(a['round'][-2:])+1
                                       for a, b in zip(completed, completed[1:]))
            five_complete = len(completed) == 5 and sum(r['all_correct'] for r in completed) <= 3
            if not (consecutive_failures or five_complete):
                issues.append(f'{model}: insufficient complete rounds to establish ≤3/5')
        expected_pairs = {base+model+'/'+round_name+'/'+quote(item, safe='._-')+suffix
                          for (model, round_name), indexed in groups.items() for item in indexed
                          for suffix in ('.request.json','.response.json')}
        extra_pairs = [n for n in names if n.startswith(base) and n.endswith(('.request.json','.response.json')) and n not in expected_pairs]
        if extra_pairs:
            issues.append('request/response files without matching score rows: '+', '.join(extra_pairs[:3]))
    return {'video_id': video_id, 'card_sha256': card_hash, 'question_count': len(card['questions'])+sum(map(len,card['dialogues'])),
            'answer_items_per_round': len(expected), 'score_rows': len(rows), 'report_hash_bound': report_bound,
            'model_rounds': model_round_summary, 'issues': sorted(set(issues)), 'warnings': warnings,
            'formal_ready': not issues and (report_bound or manual_report_binding),
            'report_binding_method': 'hash_in_report' if report_bound else 'manual_confirmation' if manual_report_binding else 'unverified'}


def pack(args) -> dict:
    if not args.platform_report_confirmed:
        raise ValueError('confirm that qc-report.md is the original platform report for the final tool ZIP')
    if args.output.exists():
        raise ValueError('case output already exists; use a new version path')
    with zipfile.ZipFile(args.tool_zip) as inner:
        if set(inner.namelist()) != {'video.mp4', 'questions.json'} or inner.testzip() is not None:
            raise ValueError('not an intact two-file submission ZIP')
        card = json.loads(inner.read('questions.json'))
    base = args.rollout/card['video_id']
    required = (base/'questions.json', base/'scores.xlsx')
    if not all(p.is_file() for p in required):
        raise ValueError('rollout video directory lacks questions.json or scores.xlsx')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.output, 'w', allowZip64=True) as outer:
        outer.write(args.tool_zip, args.tool_zip.name, compress_type=zipfile.ZIP_STORED)
        outer.write(args.qc_report, 'qc-report.md', compress_type=zipfile.ZIP_DEFLATED)
        for file in sorted(base.rglob('*')):
            if file.is_file() and (file.name in ('questions.json','scores.xlsx') or file.name.endswith(('.request.json','.response.json'))):
                outer.write(file, 'rollout/'+str(file.relative_to(args.rollout)), compress_type=zipfile.ZIP_DEFLATED)
    result = inspect_case(args.output, manual_report_binding=args.platform_report_confirmed)
    if not result['formal_ready']:
        args.output.unlink()
        raise ValueError('case rejected: '+'; '.join(result['issues'] or result['warnings']))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    inspect = sub.add_parser('inspect');inspect.add_argument('case', type=Path)
    package = sub.add_parser('pack')
    for name in ('tool-zip', 'qc-report', 'rollout', 'output'):
        package.add_argument('--'+name, required=True, type=Path)
    package.add_argument('--platform-report-confirmed', action='store_true')
    finalize = sub.add_parser('finalize', help='Pack an aligned case directory without repeating its paths')
    finalize.add_argument('--case-dir', required=True, type=Path)
    finalize.add_argument('--output', required=True, type=Path)
    finalize.add_argument('--platform-report-confirmed', action='store_true')
    args = parser.parse_args()
    try:
        if args.command == 'finalize':
            inner = list(args.case_dir.glob('*_VideoQA.zip'))
            if len(inner) != 1:
                raise ValueError('case directory needs exactly one *_VideoQA.zip')
            args.tool_zip, args.qc_report, args.rollout = inner[0], args.case_dir/'qc-report.md', args.case_dir/'rollout'
        result = inspect_case(args.case) if args.command == 'inspect' else pack(args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, KeyError, OSError, TypeError, zipfile.BadZipFile, ET.ParseError) as error:
        parser.exit(2, f'{type(error).__name__}: {error}\n')


if __name__ == '__main__':
    main()
