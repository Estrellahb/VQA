#!/usr/bin/env python3
"""Build an offline bilingual VideoQA editing and review page (standard library only)."""
from __future__ import annotations
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from urllib.parse import quote, urlparse

GATES = ('material','structure','problem_solving','form_semantics','correctness','temporal_necessity','language','difficulty')
VALID_STATUSES = {'pending','pass','fail','blocked','not_applicable'}


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'), parse_constant=lambda x: (_ for _ in ()).throw(ValueError(f'Nonfinite JSON constant: {x}')))


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b''):
            h.update(chunk)
    return h.hexdigest()


def rubric_digest(audit):
    """Hash only the full per-question/per-instance answer rubric projection."""
    questions = audit.get('questions', [])
    if isinstance(questions, dict):
        questions = [dict(v, question_id=k) for k,v in questions.items()]
    projection = []
    for q in questions:
        projection.append({'question_id': q.get('question_id'), 'answer_rubric': q.get('answer_rubric'),
            'instances': [{'instance_id': i.get('instance_id'), 'answer_rubric': i.get('answer_rubric')} for i in q.get('instances', [])]})
    data = json.dumps(projection, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False).encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def finite(value):
    return isinstance(value, (int,float)) and not isinstance(value,bool) and math.isfinite(value)


def validate_card(card, allow_incomplete=False):
    require(isinstance(card,dict), 'card must be an object')
    require(isinstance(card.get('video_id'),str) and card['video_id'], 'video_id required')
    duration = card.get('duration_sec')
    require(finite(duration) and duration > 0, 'duration_sec must be a positive finite number')
    questions, groups = card.get('questions'), card.get('dialogues')
    require(isinstance(questions,list) and isinstance(groups,list), 'questions and dialogues must be arrays')
    ids, counts = set(), dict(scored=0, instances=0, ordinary=0, multi_time=0, dialogue=0, groups=len(groups))
    def check(q, form):
        require(isinstance(q,dict), 'question must be an object')
        qid = q.get('question_id')
        require(isinstance(qid,str) and qid and qid not in ids, f'question ID missing or repeated: {qid}')
        ids.add(qid)
        for k in ['question_text','question_text_zh']:
            require(isinstance(q.get(k),str) and q[k].strip(), f'{qid}: {k} required')
        answers = q.get('instances') if form == 'multi_time' else [q]
        if form == 'multi_time':
            require(isinstance(answers,list) and len(answers)>=2, f'{qid}: at least two instances required')
        previous, instance_ids = -1, set()
        for answer in answers:
            end_limit = duration
            if form == 'multi_time':
                iid, t = answer.get('instance_id'), answer.get('query_time_sec')
                require(isinstance(iid,str) and iid and iid not in instance_ids, f'{qid}: duplicate/missing instance ID')
                instance_ids.add(iid)
                require(finite(t) and previous<t<=duration, f'{qid}: query times must strictly increase within duration')
                previous, end_limit = t, t
            for k in ['answer_text','answer_text_zh']:
                require(isinstance(answer.get(k),str) and answer[k].strip(), f'{qid}: {k} required')
            evidence = answer.get('evidence')
            require(isinstance(evidence,list) and evidence, f'{qid}: evidence required')
            for e in evidence:
                s,t = e.get('start_sec'), e.get('end_sec')
                require(finite(s) and finite(t) and 0<=s<=t<=end_limit, f'{qid}: invalid evidence or future leakage ({s}, {t}, cutoff {end_limit})')
        counts['scored'] += 1
        counts[form] += 1
        counts['instances'] += len(answers)
    for q in questions:
        check(q, 'multi_time' if 'instances' in q else 'ordinary')
    for group in groups:
        require(isinstance(group,list) and len(group)>=2, 'dialogue group needs at least two turns')
        earlier = set()
        for q in group:
            require('instances' not in q, 'dialogue cannot have instances')
            dependencies = q.get('depends_on_question_ids')
            require(isinstance(dependencies,list) and len(dependencies)==len(set(dependencies)) and all(d in earlier for d in dependencies), 'dialogue dependencies must refer to earlier turns in same group')
            check(q,'dialogue')
            earlier.add(q['question_id'])
    require(allow_incomplete or counts['scored']==10, f"expected 10 scored questions, got {counts['scored']}")
    return counts


def normalized_gate(value):
    if isinstance(value,str): value = {'status':value}
    if not isinstance(value,dict): return {'status':'pending','note':'未提供审核记录'}
    result = dict(value)
    if result.get('status') not in VALID_STATUSES:
        result['reported_status'] = result.get('status')
        result['status'] = 'pending'
        result['note'] = '未识别的审核状态；请查看原记录'
    return result


def build(manifest_path, output_path, allow_incomplete=False):
    manifest_path, output_path = Path(manifest_path).resolve(), Path(output_path).resolve()
    manifest = read_json(manifest_path)
    require(isinstance(manifest.get('videos'),list) and manifest['videos'], 'manifest.videos required')
    require(allow_incomplete or len(manifest['videos'])==1, 'archive requires one video; use --allow-incomplete for a diagnostic fixture')
    videos, ids = [], set()
    def local_path(value):
        require(isinstance(value,str) and value, 'local path must be nonempty')
        require(not urlparse(value).scheme, 'media and input paths must be local, not external URLs')
        return (manifest_path.parent / value).resolve()
    def media_url(path):
        return quote(os.path.relpath(path,output_path.parent).replace(os.sep,'/'), safe='/')
    for item in manifest['videos']:
        vid = item['id']
        require(isinstance(vid,str) and vid and vid not in ids, 'video IDs must be unique nonempty strings')
        ids.add(vid)
        card_path, audit_path = local_path(item['card_path']), local_path(item['audit_path'])
        card, audit = read_json(card_path), read_json(audit_path)
        require(isinstance(audit,dict), 'audit must be an object')
        require(card['video_id']==vid, f'{vid}: manifest.id must equal card.video_id')
        counts = validate_card(card,allow_incomplete)
        card_hash, audit_hash, rubric_hash = digest(card_path), digest(audit_path), rubric_digest(audit)
        gates = {key:normalized_gate(audit.get('gates',{}).get(key)) for key in GATES}
        language = audit.get('language_review', {})
        if gates['language']['status']=='pass':
            if language.get('reviewed_card_sha256')!=card_hash or language.get('reviewed_rubric_sha256')!=rubric_hash:
                gates['language'] = {'status':'pending', 'reported_status':'pass', 'note':'语言记录未绑定当前题卡及答案规范，待重新核对'}
        media = local_path(item['video_path'])
        require(allow_incomplete or media.is_file(), f'{vid}: video file does not exist: {media}')
        english_card_path = card_path.with_name('questions.json')
        poster = local_path(item['poster_path']) if item.get('poster_path') else None
        subtitles = local_path(item['subtitles_path']) if item.get('subtitles_path') else None
        test_report = local_path(item['test_report_path']) if item.get('test_report_path') else None
        require(test_report is None or test_report.is_file(), f'{vid}: test report missing')
        require(subtitles is None or subtitles.is_file(), f'{vid}: subtitles missing')
        require(poster is None or poster.is_file(), f'{vid}: poster missing')
        source = item.get('source_url','')
        require(not source or urlparse(source).scheme in ('https','http'), 'source_url must be HTTP(S)')
        videos.append(dict(id=vid,label=item.get('label',card.get('video_title',vid)),card=card,audit=audit,gates=gates,
            counts=counts,card_sha256=card_hash,audit_sha256=audit_hash,rubric_sha256=rubric_hash,
            video_sha256=digest(media) if media.is_file() else None,video_bytes=media.stat().st_size if media.is_file() else None,
            english_card_sha256=digest(english_card_path) if english_card_path.is_file() else None,
            video=media_url(media),poster=media_url(poster) if poster else '',
            test_report=media_url(test_report) if test_report else '',subtitles=media_url(subtitles) if subtitles else '',subtitles_vtt=subtitles.read_text(encoding='utf-8') if subtitles else '',source_url=source))
    navigation = manifest.get('batch_navigation', [])
    require(isinstance(navigation,list), 'batch_navigation must be an array')
    for link in navigation:
        require(isinstance(link,dict) and isinstance(link.get('label'),str) and isinstance(link.get('href'),str), 'navigation needs label and href')
        parsed = urlparse(link['href'])
        require(parsed.scheme in ('','https','http') and not (not parsed.scheme and (parsed.netloc or link['href'].startswith('/'))) and '\\' not in link['href'], 'navigation must use safe relative or HTTP(S) links')
    taxonomy = read_json(Path(__file__).with_name('question_taxonomy.json'))
    question_subcategories = sorted({sub['value'] for group in taxonomy for sub in group['subcategories']})
    payload = dict(schema_version=1,batch_navigation=navigation,diagnostic=allow_incomplete,title=manifest.get('title','视频问答 · 内容审核'),videos=videos,question_subcategories=question_subcategories)
    embedded = json.dumps(payload,ensure_ascii=False,separators=(',', ':'),allow_nan=False).replace('<','\\u003c').replace('\u2028','\\u2028').replace('\u2029','\\u2029')
    template = Path(__file__).with_name('review_template.html').read_text(encoding='utf-8')
    require(template.count('__REVIEW_DATA__')==1, 'template data placeholder must occur once')
    for marker,filename in [('__REVIEW_EDITOR_CSS__','review_editor.css'),('__REVIEW_EDITOR_JS__','review_editor.js')]:
        require(template.count(marker)==1, f'template {marker} placeholder must occur once')
        template=template.replace(marker,Path(__file__).with_name(filename).read_text(encoding='utf-8'))
    output_path.parent.mkdir(parents=True,exist_ok=True)
    output_path.write_text(template.replace('__REVIEW_DATA__',embedded),encoding='utf-8')
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('-o','--output',required=True,type=Path)
    parser.add_argument('--allow-incomplete',action='store_true',help='Diagnostic fixture only; show explicit incomplete banner')
    args = parser.parse_args()
    try:
        result = build(args.manifest,args.output,args.allow_incomplete)
    except (ValueError,OSError,KeyError,TypeError) as exc:
        parser.exit(2,f'Build refused: {exc}\n')
    print(json.dumps({'output':str(args.output.resolve()),'videos':len(result['videos']),
        'scored_questions':sum(v['counts']['scored'] for v in result['videos']),
        'instances':sum(v['counts']['instances'] for v in result['videos']), 'diagnostic':result['diagnostic']},ensure_ascii=False))

if __name__=='__main__': main()
