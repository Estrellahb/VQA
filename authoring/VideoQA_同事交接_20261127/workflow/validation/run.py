#!/usr/bin/env python3
"""Script-owned Gemini validation: prepare offline, run explicitly, inspect status offline."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
import html
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'api'))
sys.path.insert(0, str(ROOT/'production'/'review'))
from eval_runner_v3 import Runner, sha, save, now
from gemini import Client, load_credentials
from import_edits import english_card
import protocol_v3 as protocol


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def local(root, relative):
    path = (root/relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError('Run contains a path outside its directory')
    return path


@contextmanager
def run_lock(root):
    """A crashed lock requires operator inspection; never guess that a run can be rebilled."""
    path = Path(root)/'.validation.lock'
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError('Validation lock exists; inspect the owning process before removing a stale lock') from None
    try:
        with os.fdopen(fd, 'w') as stream:
            stream.write(json.dumps({'pid': os.getpid(), 'started_at': now()}))
        yield
    finally:
        path.unlink()


def probe(path):
    result = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
        'format=duration,start_time:stream=codec_type,width,height,start_time', '-of', 'json', str(path)],
        check=True, capture_output=True, text=True)
    data = json.loads(result.stdout)
    video = next(s for s in data['streams'] if s['codec_type'] == 'video')
    return {'duration': float(data['format']['duration']), 'width': video['width'], 'height': video['height'],
            'start': float(data['format'].get('start_time', 0)),
            'audio': any(s['codec_type'] == 'audio' for s in data['streams'])}


def derive_media(source, target, cutoff, transcode, has_audio):
    """Decode then trim BEFORE encoding: no source frame/audio after cutoff enters a prefix."""
    if cutoff is None and not transcode:
        shutil.copy2(source, target)
        return
    vf = []
    if cutoff is not None:
        vf += [f'trim=end={cutoff:.9f}', 'setpts=PTS-STARTPTS']
    if transcode:
        vf += ["scale=w='if(gte(iw,ih),-2,720)':h='if(gte(iw,ih),720,-2)'"]
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-i', str(source), '-map', '0:v:0', '-map', '0:a:0?',
               '-sn', '-dn', '-c:v', 'libx264', '-preset', 'fast', '-crf', '23' if transcode else '18',
               '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', '96k', '-map_metadata', '-1']
    if vf:
        command += ['-vf', ','.join(vf)]
    if cutoff is not None and has_audio:
        command += ['-af', f'atrim=end={cutoff:.9f},asetpts=PTS-STARTPTS']
    command += ['-movflags', '+faststart', str(target)]
    subprocess.run(command, check=True, capture_output=True, text=True)
    if cutoff is not None:
        result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
            'frame=best_effort_timestamp_time', '-of', 'csv=p=0', str(target)],
            check=True, capture_output=True, text=True)
        stamps = [float(line.split(',')[0]) for line in result.stdout.splitlines() if line.split(',')[0].strip()]
        if not stamps or min(stamps) < -1e-6 or max(stamps) >= cutoff + 1e-6:
            raise ValueError('Prefix video frame boundary could not be verified')


def prepare(args):
    root, case, review = args.run_dir.resolve(), args.case_dir.resolve(), args.review_folder.resolve()
    if root.exists():
        raise ValueError('Use a new run directory; existing runs are immutable inputs')
    if not 1 <= args.workers <= 16 or not math.isfinite(args.fps) or not 0 < args.fps <= 30:
        raise ValueError('workers must be 1–16 and fps must be in (0,30]')
    if args.max_inline_mb <= 0 or args.max_requests is not None and args.max_requests < 1:
        raise ValueError('Media and request budgets must be positive')
    zips = list(case.glob('*_VideoQA.zip'))
    if len(zips) != 1:
        raise ValueError('case must contain exactly one *_VideoQA.zip')
    card, audit = read(review/'questions.bilingual.json'), read(review/'audit.production.json')
    cfg = {'endpoint': args.base_url.rstrip('/'), 'models': list(protocol.MODELS),
           'active_models': args.models, 'mode': 'threshold_only', 'max_rounds': 5, 'round_limit': 5,
           'expected_instance_count': None, 'identity_status': 'unresolved', 'identity_verified': False,
           'solver_identity_policy': 'strict', 'judge_model': args.judge_model,
           'solver_temperature': .7, 'solver_max_output_tokens': 8192, 'workers': args.workers,
           'fps': args.fps, 'max_inline_bytes': args.max_inline_mb * 1024 * 1024,
           'retry_policy': 'one attempt; technical interruptions require explicit reconciliation',
           'run_label': 'Gemini validation'}
    if cfg['endpoint'].endswith('/v1'):
        cfg['endpoint'] = cfg['endpoint'][:-3]
    if not args.judge_model.strip() or len(set(args.models)) != len(args.models):
        raise ValueError('Judge and unique active model names are required')
    if args.identity_evidence:
        checks = read(args.identity_evidence)
        if not isinstance(checks, dict) or not set(checks) <= set(protocol.MODELS):
            raise ValueError('Identity evidence must map requested model aliases to attestations')
        for value in checks.values():
            if not isinstance(value, dict) or value.get('status') != 'verified' or value.get('verified') is not True or not str(value.get('evidence', '')).strip():
                raise ValueError('Verified identity needs explicit nonempty evidence, not only an alias')
        cfg['identity_checks'] = checks
    # Validate structure/rubric/config before copying video or creating directories.
    preliminary = protocol.build_plan(card, audit, '0'*64, sha(review/'questions.bilingual.json'), sha(review/'audit.production.json'), cfg)
    cfg['max_requests'] = args.max_requests or len(args.models) * 5 * preliminary['instances_per_round'] * 2
    with zipfile.ZipFile(zips[0]) as archive:
        if sorted(archive.namelist()) != ['questions.json', 'video.mp4'] or archive.testzip() is not None:
            raise ValueError('Submission ZIP must contain exactly video.mp4 and questions.json')
        english_bytes = archive.read('questions.json')
        if english_card(card) != json.loads(english_bytes):
            raise ValueError('Final submission ZIP does not match the reviewed bilingual card')
        root.mkdir(parents=True)
        (root/'source').mkdir(); (root/'media').mkdir()
        with archive.open('video.mp4') as incoming, (root/'source/video.mp4').open('wb') as outgoing:
            shutil.copyfileobj(incoming, outgoing)
    source = root/'source/video.mp4'
    metadata = probe(source)
    if not 300 - .01 <= metadata['duration'] <= 900 + .01 or min(metadata['width'], metadata['height']) < 720:
        raise ValueError('Original video must be 300–900 seconds and short edge at least 720')
    if abs(metadata['duration'] - card['duration_sec']) > .5 or abs(metadata['start']) > .01:
        raise ValueError('Video timeline differs from card or does not start at zero')
    shutil.copy2(review/'questions.bilingual.json', root/'source/questions.bilingual.json')
    shutil.copy2(review/'audit.production.json', root/'source/audit.production.json')
    (root/'source/questions.json').write_bytes(english_bytes)
    media = {}
    cutoffs = sorted({c['cutoff_sec'] for c in preliminary['calls'] if c['cutoff_sec'] is not None})
    for cutoff in [None, *cutoffs]:
        key = 'full' if cutoff is None else str(cutoff).removesuffix('.0')
        file = root/'media'/('full.mp4' if cutoff is None else 'prefix-'+key+'.mp4')
        derive_media(source, file, cutoff, args.transcode, metadata['audio'])
        if file.stat().st_size > cfg['max_inline_bytes']:
            raise ValueError('Media exceeds inline cap. Use a new run with --transcode or an explicit larger --max-inline-mb')
        media[key] = {'path': file.relative_to(root).as_posix(), 'sha256': sha(file),
                      'bytes': file.stat().st_size, 'boundary_verified': True}
    cfg['derived_media'] = {key: {k:v for k,v in item.items() if k != 'path'} for key,item in media.items()}
    plan = protocol.build_plan(card, audit, sha(source), sha(root/'source/questions.bilingual.json'), sha(root/'source/audit.production.json'), cfg)
    result = 'results/'+card['video_id']
    save(root/result/'plan.json', plan)
    save(root/result/'records.json', {})
    manifest = {'version': 1, 'video_id': card['video_id'], 'created_at': now(), 'plan_id': plan['plan_id'],
                'source_zip_sha256': sha(zips[0]), 'english_sha256': sha(root/'source/questions.json'),
                'result_dir': result, 'media': media, 'transcoded': args.transcode,
                'source': {'video': 'source/video.mp4', 'card_path': 'source/questions.bilingual.json',
                           'audit_path': 'source/audit.production.json', 'english': 'source/questions.json'},
                'solver_calls_at_two_rounds': len(args.models)*2*plan['instances_per_round'],
                'solver_calls_at_five_rounds': len(args.models)*5*plan['instances_per_round'],
                'request_budget_including_judge': cfg['max_requests']}
    save(root/'run.json', manifest)
    save(root/'budget.json', {'requests': 0, 'successful_responses': 0, 'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0})
    return refresh_status(root, 'prepared')


def load_run(root, check_media=True):
    """Return manifest + Runner bundle. All manifest paths are relative; inputs are frozen copies."""
    root = Path(root).resolve(); manifest = read(root/'run.json')
    paths = {key: local(root, value) for key,value in manifest['source'].items()}
    folder = local(root, manifest['result_dir']); plan = read(folder/'plan.json')
    protocol.validate_plan(plan)
    if plan['solver_prompt_sha256'] != protocol.answer_sha256(protocol.SOLVER_PROMPT) or plan['judge_prompt_sha256'] != protocol.answer_sha256(protocol.JUDGE_PROMPT):
        raise ValueError('Solver/judge prompt differs from frozen plan; use a new run')
    if plan['plan_id'] != manifest['plan_id'] or plan['video_id'] != manifest['video_id']:
        raise ValueError('Run manifest/plan mismatch')
    card, audit = read(paths['card_path']), read(paths['audit_path'])
    for key, expected in [('card_path', plan['card_sha256']), ('audit_path', plan['audit_sha256']), ('english', manifest['english_sha256'])]:
        if sha(paths[key]) != expected:
            raise ValueError('Frozen input changed: '+key)
    if english_card(card) != read(paths['english']):
        raise ValueError('Frozen English projection differs')
    media = {key: {**value, 'path': str(local(root,value['path']))} for key,value in manifest['media'].items()}
    if check_media:
        if sha(paths['video']) != plan['video_sha256']:
            raise ValueError('Frozen source video changed')
        for item in media.values():
            if sha(item['path']) != item['sha256']:
                raise ValueError('Frozen media changed')
    bundle = {'name': manifest['video_id'], 'label': card.get('video_title', manifest['video_id']),
              **paths, 'card': card, 'audit': audit, 'media': media, 'plan': plan,
              'records': read(folder/'records.json')}
    protocol.summarize(plan, bundle['records'])
    return manifest, bundle


class BudgetClient:
    """Persist a conservative cumulative count before sending, including failed attempts."""
    def __init__(self, client, root, limit):
        self.client, self.root, self.limit = client, Path(root), limit
        self.lock = threading.Lock()
        self.usage = read(self.root/'budget.json')

    def request(self, path, body):
        with self.lock:
            if self.usage['requests'] >= self.limit:
                raise RuntimeError('Call budget reached')
            self.usage['requests'] += 1
            save(self.root/'budget.json', self.usage)
        raw, headers = self.client.request(path, body)
        with self.lock:
            self.usage['successful_responses'] += 1
            use = raw.get('usageMetadata', raw.get('usage', {}))
            for target, names in {'input_tokens': ('promptTokenCount','prompt_tokens'), 'output_tokens': ('candidatesTokenCount','completion_tokens'), 'total_tokens': ('totalTokenCount','total_tokens')}.items():
                self.usage[target] += use.get(names[0], use.get(names[1], 0)) or 0
            save(self.root/'budget.json', self.usage)
        return raw, headers


class ConcurrentRunner(Runner):
    """Parallel independent instances; same-model/round dialogue ancestors finish first."""
    @staticmethod
    def spending_decided(model):
        # Valid bound human corrections take precedence for future spending. Raw
        # automatic grades and the separate identity-gated formal result remain intact.
        if model['invalid_reference_unresolved']:
            return False
        outcomes = []
        for rnd in model['rounds']:
            values = []
            for unit in rnd['units']:
                for item in unit['instances']:
                    reviewed_or_invalid = 'human_review' in item or any(issue != 'incorrect_awaiting_human_review' for issue in item['issues'])
                    values.append(item['verified_outcome'] if reviewed_or_invalid or item['verified_outcome'] in ('correct', 'incorrect') else item['auto_outcome'])
            complete = rnd['attempted'] and all(v in ('correct', 'incorrect') for v in values)
            outcomes.append('success' if complete and all(v == 'correct' for v in values) else 'failure' if complete else 'incomplete')
        return (outcomes.count('success') >= 4 or any(a == b == 'failure' for a,b in zip(outcomes,outcomes[1:]))
                or 'incomplete' not in outcomes and outcomes.count('failure') >= 2)

    def video_round(self, bundle):
        try:
            for rnd in range(1, self.config['round_limit']+1):
                for model in self.config['active_models']:
                    calls = [c for c in bundle['plan']['calls'] if c['model'] == model and c['round'] == rnd]
                    status = next(m for m in self.protocol.summarize(bundle['plan'], bundle['records'])['models'] if m['model'] == model)
                    attempted = any(c['call_id'] in bundle['records'] for c in calls)
                    if not attempted and self.spending_decided(status):
                        continue
                    pending = [c for c in calls if c['call_id'] not in bundle['records']]
                    done = {c['question_id'] for c in calls if c['call_id'] in bundle['records']}
                    running = {}
                    with ThreadPoolExecutor(max_workers=self.config['workers']) as pool:
                        while pending or running:
                            if self.stop_event.is_set():
                                for future in running: future.cancel()
                                return
                            ready = [c for c in pending if set(c['ancestors']) <= done]
                            for call in ready[:max(0, self.config['workers']-len(running))]:
                                pending.remove(call)
                                running[pool.submit(self.solve, bundle, call)] = call
                            if not running:
                                raise ValueError('Unresolved dialogue dependencies')
                            completed, _ = wait(running, return_when=FIRST_COMPLETED)
                            for future in completed:
                                call = running.pop(future); future.result(); done.add(call['question_id'])
        except Exception as error:
            self.stop_event.set()
            self.emit('Validation paused: '+type(error).__name__, 'error')


def refresh_status(root, state=None):
    root = Path(root).resolve()
    manifest, bundle = load_run(root, check_media=False)
    result = protocol.summarize(bundle['plan'], bundle['records'])
    result.update(video_id=manifest['video_id'], state=state or 'snapshot', usage=read(root/'budget.json'))
    save(local(root, manifest['result_dir'])/'summary.json', result)
    rows = []
    for model in result['models']:
        stats = model['auto']
        rows.append('<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in
            [model['model'], stats['completed_rounds'], stats['success_rounds'], stats['failure_rounds'],
             model['auto_gate'], model['verified_gate'], model['human_review_pending'], model['identity']['status']])+'</tr>')
    issues = []
    for model in result['models']:
        for rnd in model['rounds']:
            for unit in rnd['units']:
                for item in unit['instances']:
                    if item['call_id'] in bundle['records'] and (item['human_review_required'] or item['issues']):
                        issues.append('<li><code>'+html.escape(item['call_id'])+'</code> '+html.escape(', '.join(item['issues']))+'</li>')
    document = '''<!doctype html><html lang="zh"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Gemini validation</title><style>body{background:#f3f6fb;color:#152536;font:15px system-ui;margin:0;padding:40px}main{max-width:1150px;margin:auto}h1{font-size:30px}.card{background:white;border-radius:16px;padding:24px;margin:20px 0;box-shadow:0 8px 30px #1231}table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:12px;border-bottom:1px solid #e6ebf2}th{color:#597087}code{font-size:12px}li{margin:10px 0;overflow-wrap:anywhere}.muted{color:#5c7185}</style><main><h1>Gemini 验证 · '''+html.escape(manifest['video_id'])+'''</h1><p class="muted">脚本生成的当前快照。自动阈值与正式复核状态分别记录；未知身份、技术错误和待复核不能用于正式通过。</p><div class="card"><b>已发送请求（含 judge）：'''+str(result['usage']['requests'])+'''</b><p>'''+html.escape(str(result['state']))+''' · 刷新页面可查看脚本保存后的最新状态</p><table><tr><th>模型</th><th>已完成轮</th><th>全对轮</th><th>未全对轮</th><th>自动阈值</th><th>正式状态</th><th>待复核</th><th>身份</th></tr>'''+''.join(rows)+'''</table></div><div class="card"><h2>需要处理的项</h2><ul>'''+(''.join(issues) or '<li>当前没有已执行项异常。</li>')+'''</ul></div></main></html>'''
    target = root/'status.html'; temp = root/'status.html.tmp'; temp.write_text(document, encoding='utf-8'); temp.replace(target)
    compact = compact_status(root, manifest, result)
    save(root/'summary.json', compact)
    return compact


def compact_status(root, manifest, result):
    models = []
    exception_ids = []
    for model in result['models']:
        stats = model['auto']
        models.append({'model': model['model'],
            **{key: stats[key] for key in ('completed_rounds','success_rounds','failure_rounds')},
            'auto_gate': model['auto_gate'], 'verified_gate': model['verified_gate'],
            'human_review_pending': model['human_review_pending'], 'identity_status': model['identity']['status']})
        for rnd in model['rounds']:
            for unit in rnd['units']:
                for item in unit['instances']:
                    if item['verified_outcome'] == 'incomplete' and item['issues'] != ['not_run'] and (item['issues'] or item['human_review_required']):
                        exception_ids.append(item['call_id'])
    return {'video_id': manifest['video_id'], 'state': result['state'], 'auto_gate': result['auto_gate'],
            'verified_gate': result['verified_gate'], 'requests': result['usage']['requests'],
            'solver_calls_at_two_rounds': manifest['solver_calls_at_two_rounds'],
            'request_budget_including_judge': manifest['request_budget_including_judge'],
            'models': models, 'exception_count': len(exception_ids), 'exception_call_ids': exception_ids[:5],
            'exceptions_truncated': len(exception_ids) > 5,
            'panel': str(root/'status.html'), 'result_dir': str(local(root, manifest['result_dir']))}



def execute(root, env_file=None, client=None):
    root = Path(root).resolve()
    with run_lock(root):
        manifest, bundle = load_run(root)
        config = bundle['plan']['config']
        report = protocol.summarize(bundle['plan'], bundle['records'])
        for model in report['models']:
            if model['invalid_reference_unresolved']:
                raise ValueError('Reference requires reconciliation before further requests')
            for rnd in model['rounds']:
                for unit in rnd['units']:
                    for item in unit['instances']:
                        if bundle['records'].get(item['call_id'], {}).get('human_review') and item['verified_outcome'] == 'incomplete':
                            raise ValueError('Unresolved human review requires reconciliation before further requests')
        if client is None:
            key, _ = load_credentials(env_file, config['endpoint'])
            if not key:
                raise ValueError('Set GEMINI_API_KEY in the environment or an authorized private env file')
            client = Client(key, config['endpoint'])
        bounded = BudgetClient(client, root, config['max_requests'])
        def update(runner):
            refresh_status(root, runner.state)
        runner = ConcurrentRunner(bounded, config, [bundle], root/'results', update)
        runner.calls = bounded.usage['requests']
        runner.run()
        return refresh_status(root, runner.state)


def status(root):
    root = Path(root).resolve()
    if (root/'.validation.lock').exists():
        result = read(root/'summary.json')
        result['requests'] = read(root/'budget.json')['requests']
        return result
    with run_lock(root):
        return refresh_status(root)


def parser():
    p = argparse.ArgumentParser(description=__doc__); sub = p.add_subparsers(dest='command', required=True)
    prep = sub.add_parser('prepare', help='Offline freeze, prefix preparation, and request-count plan')
    for flag in ['case-dir','review-folder','run-dir']:
        prep.add_argument('--'+flag, required=True, type=Path)
    prep.add_argument('--base-url', required=True); prep.add_argument('--judge-model', required=True)
    prep.add_argument('--models', nargs='+', choices=protocol.MODELS, default=list(protocol.MODELS))
    prep.add_argument('--workers', type=int, default=4); prep.add_argument('--fps', type=float, default=4)
    prep.add_argument('--max-inline-mb', type=int, default=64); prep.add_argument('--max-requests', type=int)
    prep.add_argument('--transcode', action='store_true', help='Re-encode video at 720 short edge, CRF 23; explicit input change')
    prep.add_argument('--identity-evidence', type=Path, help='Optional JSON attestations, one per independently verified alias')
    for name in ['run','status']:
        command = sub.add_parser(name); command.add_argument('--run-dir', required=True, type=Path)
        if name == 'run': command.add_argument('--env-file', type=Path)
    return p


def main():
    p = parser(); args = p.parse_args()
    try:
        result = prepare(args) if args.command == 'prepare' else execute(args.run_dir, args.env_file) if args.command == 'run' else status(args.run_dir)
        print(json.dumps(result, ensure_ascii=False))
        return 2 if result.get('state') == 'blocked' else 0
    except (ValueError, KeyError, OSError, TypeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        # Never print raw HTTP bodies/headers or private environment file contents.
        p.exit(2, f'{type(error).__name__}: {error if isinstance(error, ValueError) else "check local inputs, media tools, and run state"}\n')


if __name__ == '__main__':
    sys.exit(main())
