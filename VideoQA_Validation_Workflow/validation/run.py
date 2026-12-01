#!/usr/bin/env python3
"""Script-owned Gemini validation: prepare offline, run explicitly, inspect status offline."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from contextlib import contextmanager
from functools import lru_cache
import html
import json
import math
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'api'))
sys.path.insert(0, str(ROOT/'production'/'review'))
from eval_runner_v3 import Runner, sha, save, now, replace_snapshot, safe_error, DeferredCall
from gemini import Client, load_credentials
from routes import FailoverClient, RoutedClient, resolve_judge_credentials, validate_routes
from import_edits import english_card
import protocol_v3 as protocol
import revision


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


VIDEO_ACCEL_MODES = ('auto', 'nvenc', 'cpu')


def ffmpeg_thread_args():
    raw = os.environ.get('VQA_FFMPEG_THREADS', '').strip()
    if not raw:
        return []
    try:
        n = int(raw)
    except ValueError:
        return []
    return ['-threads', str(n)] if n >= 1 else []


def resolve_video_accel(requested=None, configured='auto'):
    mode = requested if requested is not None else os.environ.get('VIDEOQA_VIDEO_ACCEL', configured)
    if mode not in VIDEO_ACCEL_MODES:
        raise ValueError('Video acceleration must be auto, nvenc, or cpu')
    return mode


@lru_cache(maxsize=1)
def nvenc_available():
    """Check both the FFmpeg build and the installed driver without writing media."""
    try:
        encoders = subprocess.run(['ffmpeg', '-hide_banner', '-encoders'], check=True,
                                  capture_output=True, text=True, timeout=10)
        if not re.search(r'^\s*V\S*\s+h264_nvenc\s', encoders.stdout, re.MULTILINE):
            return False
        subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-v', 'error', '-f', 'lavfi',
                        '-i', 'color=size=256x144:rate=1', '-frames:v', '1', '-c:v', 'h264_nvenc',
                        '-f', 'null', '-'], check=True, capture_output=True, timeout=15)
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def derive_media(source, target, cutoff, transcode, has_audio, crf=None, video_max_kbps=None,
                 *, video_accel=None, source_metadata=None, x264_preset='fast', audio_kbps=96,
                 x264_tune=None, two_pass=False):
    """Decode then trim BEFORE encoding: no source frame/audio after cutoff enters a prefix."""
    mode = resolve_video_accel(video_accel)
    if cutoff is None and not transcode:
        shutil.copy2(source, target)
        return 'copy'
    encoder = 'libx264'
    if mode != 'cpu':
        metadata = source_metadata if source_metadata is not None else probe(source)
        if metadata['width'] >= 256 and metadata['height'] >= 144 and nvenc_available():
            encoder = 'h264_nvenc'
        elif mode == 'nvenc':
            raise ValueError(f'{target.name}: NVENC 不可用或视频尺寸低于 256×144')

    quality = crf if crf is not None else (23 if transcode else 18)
    vf = []
    if cutoff is not None:
        vf += [f'trim=end={cutoff:.9f}', 'setpts=PTS-STARTPTS']
    else:
        vf += ['setpts=PTS-STARTPTS']
    if transcode:
        vf += ["scale=w='if(gte(iw,ih),-2,720)':h='if(gte(iw,ih),720,-2)'"]
    before_input = ['-t', f'{cutoff + 5:.3f}'] if cutoff is not None else []
    filters = []
    if vf:
        filters += ['-vf', ','.join(vf)]
    if cutoff is not None and has_audio:
        filters += ['-af', f'atrim=end={cutoff:.9f},asetpts=PTS-STARTPTS']
    bitrate = [] if video_max_kbps is None else [
        '-maxrate', f'{video_max_kbps}k', '-bufsize', f'{video_max_kbps * 2}k']

    with tempfile.TemporaryDirectory(prefix='.video-', dir=target.parent) as scratch:
        staged = Path(scratch)/target.name
        while True:
            hardware = encoder == 'h264_nvenc'
            targs = ffmpeg_thread_args()
            # Keep frames in system memory for the existing trim and scale filters.
            decode = ['-hwaccel', 'cuda'] if hardware else []
            if not hardware and two_pass and video_max_kbps:
                passlog = Path(scratch)/'x264_2pass'
                tune_args = ['-tune', x264_tune] if x264_tune else []
                vf_only = ['-vf', ','.join(vf)] if vf else []
                maxrate_2p = int(video_max_kbps * 1.5)
                vrate = ['-b:v', f'{video_max_kbps}k', '-maxrate', f'{maxrate_2p}k', '-bufsize', f'{video_max_kbps * 2}k']
                cmd_p1 = ['ffmpeg', '-nostdin', '-v', 'error', *targs, *before_input, '-i', str(source),
                          '-map', '0:v:0', '-an', '-sn', '-dn', '-c:v', 'libx264', *targs, '-preset', x264_preset, *tune_args,
                          *vrate, '-pix_fmt', 'yuv420p', *vf_only, '-pass', '1', '-passlogfile', str(passlog),
                          '-f', 'null', os.devnull]
                cmd_p2 = ['ffmpeg', '-nostdin', '-v', 'error', *targs, *before_input, '-i', str(source),
                          '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn', '-c:v', 'libx264', *targs, '-preset', x264_preset, *tune_args,
                          *vrate, '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', f'{audio_kbps}k', '-map_metadata', '-1',
                          *filters, '-pass', '2', '-passlogfile', str(passlog), '-movflags', '+faststart', str(staged)]
                subprocess.run(cmd_p1, check=True, capture_output=True, text=True)
                subprocess.run(cmd_p2, check=True, capture_output=True, text=True)
                break
            encode = ['-preset', x264_preset, '-crf', str(quality)]
            if not hardware and x264_tune:
                encode += ['-tune', x264_tune]
            if hardware:
                encode = ['-preset', 'p4', '-tune', 'hq', '-rc', 'vbr', '-cq',
                          str(min(51, quality + 1)), '-b:v', '0']
                if bitrate:
                    encode += ['-spatial-aq', '1']
            command = ['ffmpeg', '-nostdin', '-v', 'error', *targs, *decode, *before_input, '-i', str(source),
                       '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn', '-c:v', encoder, *targs, *encode,
                       '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-b:a', f'{audio_kbps}k', '-map_metadata', '-1',
                       *bitrate, *filters, '-movflags', '+faststart', str(staged)]
            try:
                subprocess.run(command, check=True, capture_output=True, text=True)
                break
            except subprocess.CalledProcessError as error:
                if not hardware:
                    raise
                if mode != 'auto':
                    raise ValueError(f'{target.name}: NVENC 转码失败：{(error.stderr or "").strip()}') from error
                print(f'{target.name} NVENC 转码失败，改用 libx264。', flush=True)
                staged.unlink(missing_ok=True)
                encoder = 'libx264'

        if cutoff is not None:
            result = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                'frame=best_effort_timestamp_time', '-of', 'csv=p=0', str(staged)],
                check=True, capture_output=True, text=True)
            stamps = [float(line.split(',')[0]) for line in result.stdout.splitlines() if line.split(',')[0].strip()]
            if not stamps or min(stamps) < -1e-6 or max(stamps) >= cutoff + 1e-6:
                raise ValueError('Prefix video frame boundary could not be verified')
        staged.replace(target)
    return encoder


REQUEST_OVERHEAD = 1024 * 1024


def uses_inline_video(cfg):
    active = set(cfg.get('active_models') or cfg.get('models') or protocol.MODELS)
    routes = cfg.get('model_routes', {})
    return any(routes.get(model, {}).get('video_mode') != 'image_frames' for model in active)


def media_byte_limit(cfg):
    ceilings = [cfg['max_inline_bytes']]
    active = set(cfg.get('active_models') or cfg.get('models') or protocol.MODELS)
    for model, route in cfg.get('model_routes', {}).items():
        if model in active and route.get('video_mode') != 'image_frames':
            ceilings.append(3 * ((route['max_request_bytes'] - REQUEST_OVERHEAD) // 4))
    return min(ceilings)


def transport_similarity(source, derived, seconds, *, video_accel=None):
    sample = 'setpts=PTS-STARTPTS,fps=1/4,scale=480:270,setsar=1'
    hardware = resolve_video_accel(video_accel) != 'cpu' and nvenc_available()
    targs = ffmpeg_thread_args()
    for decode in ([['-hwaccel', 'cuda'], []] if hardware else [[]]):
        command = ['ffmpeg', '-nostdin', '-v', 'info', '-filter_complex_threads', '1',
                   *targs, *decode, '-t', str(seconds), '-i', str(source), *targs, *decode, '-t', str(seconds), '-i', str(derived),
                   '-filter_complex', f'[0:v]{sample}[a];[1:v]{sample}[b];[a][b]ssim=shortest=1',
                   '-an', '-f', 'null', '-']
        try:
            result = subprocess.run(command, capture_output=True, check=True, encoding='utf-8', errors='replace')
        except subprocess.CalledProcessError:
            if not decode:
                raise
            continue
        match = re.search(r'\bAll:(\d+(?:\.\d+)?)', result.stderr)
        if match:
            return float(match.group(1))
    return None


def prepare_transport(source, target, cutoff, metadata, byte_limit, *, video_accel=None):
    mode = resolve_video_accel(video_accel)
    seconds = metadata['duration'] if cutoff is None else cutoff
    audio_kbps = 96 if metadata['audio'] else 0
    kbps = int(byte_limit * 8 * .94 / seconds / 1000) - audio_kbps
    if kbps < 100:
        raise ValueError('Request limit leaves too little bitrate for automatic transport; inspect media manually')
    print(f'{target.name} 预计超限，开始本地转码，视频码率上限 {kbps} kbps。', flush=True)
    hq_stage = 0
    current_crf = 25
    current_preset = 'fast'
    current_audio_kbps = audio_kbps
    current_kbps = kbps
    current_tune = None
    current_two_pass = False
    with tempfile.TemporaryDirectory(prefix='.transport-', dir=target.parent) as scratch:
        temporary = Path(scratch)/target.name
        while True:
            extra = {}
            if hq_stage >= 1:
                extra = {'x264_preset': current_preset, 'audio_kbps': current_audio_kbps or 64}
            if hq_stage >= 2:
                extra.update({'x264_tune': current_tune, 'two_pass': current_two_pass})
            encoder = derive_media(source, temporary, cutoff, True, metadata['audio'], current_crf, current_kbps,
                                   video_accel=mode, source_metadata=metadata, **extra)
            actual_size = temporary.stat().st_size
            similarity = None
            if actual_size > byte_limit:
                failure = (f'自动传输副本为 {actual_size/1048576:.2f} MiB，'
                           f'超过视频体积上限 {byte_limit/1048576:.2f} MiB')
            else:
                derived = probe(temporary)
                if (min(derived['width'], derived['height']) < 720
                        or abs(derived['duration'] - seconds) > .5 or abs(derived['start']) > .01
                        or derived['audio'] != metadata['audio']):
                    raise ValueError(f'{target.name} 自动传输副本未通过分辨率、时间轴或音轨检查，需人工检查')
                similarity = transport_similarity(source, temporary, seconds,
                                                  video_accel=mode if encoder == 'h264_nvenc' else 'cpu')
                if similarity is not None and similarity >= .93:
                    break
                failure = ('自动传输副本画质抽样无结果' if similarity is None else
                           f'自动传输副本画质抽样 SSIM {similarity:.4f} 低于 0.93')
            if mode == 'auto' and encoder == 'h264_nvenc':
                print(f'{target.name} NVENC {failure}，改用 libx264 复检。', flush=True)
                temporary.unlink(missing_ok=True)
                mode = 'cpu'
                continue
            if (encoder == 'libx264' and actual_size <= byte_limit
                    and similarity is not None and similarity < .93 and hq_stage == 0):
                hq_stage = 1
                mode = 'cpu'
                current_preset = 'slow'
                current_crf = 22
                current_audio_kbps = 64 if metadata['audio'] else 0
                current_kbps = int(byte_limit * 8 * .94 / seconds / 1000) - current_audio_kbps
                print(f'{target.name} libx264 {failure}，改用高质量档位'
                      f'（preset={current_preset}, crf={current_crf}, audio={current_audio_kbps}k, '
                      f'maxrate={current_kbps}k）复检。', flush=True)
                temporary.unlink(missing_ok=True)
                continue
            if (encoder == 'libx264' and actual_size <= byte_limit
                    and similarity is not None and similarity < .93 and hq_stage == 1):
                hq_stage = 2
                mode = 'cpu'
                current_preset = 'slow'
                current_tune = 'ssim'
                current_two_pass = True
                current_audio_kbps = 64 if metadata['audio'] else 0
                current_kbps = int(byte_limit * 8 * .95 / seconds / 1000) - current_audio_kbps
                print(f'{target.name} libx264 1-pass {failure}，改用 2-pass + -tune ssim 档位'
                      f'（preset={current_preset}, audio={current_audio_kbps}k, '
                      f'target={current_kbps}k）复检。', flush=True)
                temporary.unlink(missing_ok=True)
                continue
            raise ValueError(f'{target.name} {failure}，需人工检查')
        temporary.replace(target)
    print(f'{target.name} 已通过传输预检：{target.stat().st_size/1048576:.2f} MiB，抽样 SSIM {similarity:.4f}。', flush=True)
    return {'mode':'automatic_size_cap', 'max_video_kbps':current_kbps, 'sample_ssim':similarity,
            'duration_sec':derived['duration'], 'byte_limit':byte_limit, 'encoder':encoder}


def prepare(args):
    settings = ROOT/'config/settings.json'
    video_accel = resolve_video_accel(getattr(args, 'video_accel', None),
                                      read(settings).get('video_accel', 'auto') if settings.is_file() else 'auto')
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
    origin = revision.bind(review)
    binding_override = None
    if (case/'revision-receipt.json').exists():
        from build_review import rubric_digest
        language = audit.get('language_review', {})
        expected = {'reviewed_card_sha256': sha(review/'questions.bilingual.json'),
                    'reviewed_rubric_sha256': rubric_digest(audit)}
        missing = [field for field in expected if not language.get(field)]
        mismatched = [field for field, value in expected.items() if language.get(field) and language[field] != value]
        if mismatched or (missing and not getattr(args,'accept_missing_review_binding',False)):
            raise ValueError('Reviewed card/rubric binding is stale: reconcile audit and language review for saved edits before validation')
        if missing:
            binding_override = {'type':'operator_accepted_missing_annotation','missing_fields':missing,
                                'basis':'Operator explicitly requested using the original saved card and rubric',
                                'recorded_at':now()}
            print('按操作员指示使用原题卡和评分规则。缺少审核标注已记录。', flush=True)
    plan_models = list(getattr(args, 'plan_models', None) or protocol.MODELS)
    cfg = {'endpoint': args.base_url.rstrip('/'), 'models': plan_models,
           'active_models': list(args.models), 'mode': 'threshold_only', 'max_rounds': 5, 'round_limit': 5,
           'expected_instance_count': None, 'identity_status': 'unresolved', 'identity_verified': False,
           'solver_identity_policy': getattr(args, 'solver_identity_policy', 'requested'), 'judge_model': args.judge_model,
           'solver_temperature': .7,
           'solver_max_output_tokens': 24576 if getattr(args, 'solver_max_output_tokens', None) is None else int(args.solver_max_output_tokens),
           'workers': args.workers,
           'fps': args.fps, 'max_inline_bytes': args.max_inline_mb * 1024 * 1024,
           'retry_policy': 'one attempt; technical interruptions require explicit reconciliation',
           'run_label': 'Gemini validation', 'default_use_proxy':not getattr(args,'direct_default',False)}
    if binding_override:
        cfg['review_binding_override'] = binding_override
    if getattr(args, 'routes', None):
        validated_routes = validate_routes(read(args.routes))
        cfg['model_routes'] = {m: r for m, r in validated_routes.items() if m in plan_models}
    if cfg['endpoint'].endswith('/v1'):
        cfg['endpoint'] = cfg['endpoint'][:-3]
    if not args.judge_model.strip() or len(set(args.models)) != len(args.models):
        raise ValueError('Judge and unique active model names are required')
    if cfg['solver_max_output_tokens'] <= 0:
        raise ValueError('solver_max_output_tokens must be a positive integer')
    if args.identity_evidence:
        checks = read(args.identity_evidence)
        if not isinstance(checks, dict) or not all(protocol.is_valid_model_id(k) for k in checks):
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
    video_max_kbps = getattr(args, 'video_max_kbps', None)
    if video_max_kbps is not None and (not args.transcode or video_max_kbps <= 0):
        raise ValueError('A positive video bitrate cap requires --transcode')
    start_tolerance = .05 if args.transcode and getattr(args, 'normalize_small_start', False) else .01
    if abs(metadata['duration'] - card['duration_sec']) > .5 or abs(metadata['start']) > start_tolerance:
        raise ValueError(f"Video timeline mismatch: card={card['duration_sec']}s, media={metadata['duration']}s, start={metadata['start']}s")
    shutil.copy2(review/'questions.bilingual.json', root/'source/questions.bilingual.json')
    shutil.copy2(review/'audit.production.json', root/'source/audit.production.json')
    (root/'source/questions.json').write_bytes(english_bytes)
    media = {}
    cutoffs = sorted({c['cutoff_sec'] for c in preliminary['calls'] if c['cutoff_sec'] is not None})
    auto_transport = getattr(args, 'auto_transport', False)
    inline_video = uses_inline_video(cfg)
    byte_limit = media_byte_limit(cfg)
    for cutoff in [None, *cutoffs]:
        key = 'full' if cutoff is None else str(cutoff).removesuffix('.0')
        file = root/'media'/('full.mp4' if cutoff is None else 'prefix-'+key+'.mp4')
        transport = None
        if inline_video and auto_transport and not args.transcode and cutoff is None and source.stat().st_size > byte_limit:
            transport = prepare_transport(source, file, cutoff, metadata, byte_limit, video_accel=video_accel)
            encoder = transport['encoder']
        else:
            encoder = derive_media(source, file, cutoff, args.transcode, metadata['audio'],
                                   getattr(args, 'crf', 23) if args.transcode else None, video_max_kbps,
                                   video_accel=video_accel, source_metadata=metadata)
            if inline_video and auto_transport and file.stat().st_size > byte_limit:
                transport = prepare_transport(source, file, cutoff, metadata, byte_limit, video_accel=video_accel)
                encoder = transport['encoder']
        if cutoff is None and abs(metadata['start']) > .01:
            derived = probe(file)
            if abs(derived['start']) > .01 or abs(derived['duration'] - card['duration_sec']) > .5:
                raise ValueError('Normalized transport timeline did not match the saved card')
        if inline_video and file.stat().st_size > cfg['max_inline_bytes']:
            raise ValueError('Media exceeds inline cap. Use a new run with --transcode or an explicit larger --max-inline-mb')
        if inline_video and file.stat().st_size > byte_limit:
            predicted = 4*((file.stat().st_size+2)//3)+REQUEST_OVERHEAD
            raise ValueError(f'{file.name}: estimated request {predicted/1048576:.2f} MiB exceeds the route cap before any paid calls')
        media[key] = {'path': file.relative_to(root).as_posix(), 'sha256': sha(file),
                      'bytes': file.stat().st_size, 'boundary_verified': True, 'encoder': encoder}
        if transport:
            media[key]['transport'] = transport
    cfg['derived_media'] = {key: {k:v for k,v in item.items() if k not in ('path', 'encoder', 'transport')}
                            for key,item in media.items()}
    for key, item in media.items():
        if 'transport' in item:
            cfg['derived_media'][key]['transport'] = {k:v for k,v in item['transport'].items() if k != 'encoder'}
    plan = protocol.build_plan(card, audit, sha(source), sha(root/'source/questions.bilingual.json'), sha(root/'source/audit.production.json'), cfg)
    result = 'results/'+card['video_id']
    save(root/result/'plan.json', plan)
    save(root/result/'records.json', {})
    manifest = {'version': 1, 'video_id': card['video_id'], 'created_at': now(), 'plan_id': plan['plan_id'],
                'source_zip_sha256': sha(zips[0]), 'english_sha256': sha(root/'source/questions.json'),
                'result_dir': result, 'media': media, 'transcoded': args.transcode or any('transport' in item for item in media.values()), 'video_max_kbps': video_max_kbps, 'transcode_crf': getattr(args, 'crf', 23) if args.transcode else None,
                'source': {'video': 'source/video.mp4', 'card_path': 'source/questions.bilingual.json',
                           'audit_path': 'source/audit.production.json', 'english': 'source/questions.json'},
                'solver_calls_at_two_rounds': len(args.models)*2*plan['instances_per_round'],
                'solver_calls_at_five_rounds': len(args.models)*5*plan['instances_per_round'],
                'request_budget_including_judge': cfg['max_requests'], 'video_accel': video_accel}
    manifest['reviewed_origin'] = origin
    if binding_override:
        manifest['review_binding_override'] = binding_override
    revision.verify(manifest)
    save(root/'run.json', manifest)
    save(root/'budget.json', {'requests': 0, 'successful_responses': 0, 'input_tokens': 0, 'output_tokens': 0, 'total_tokens': 0})
    return refresh_status(root, 'prepared')


def load_run(root, check_media=True):
    """Return manifest + Runner bundle. All manifest paths are relative; inputs are frozen copies."""
    root = Path(root).resolve(); manifest = read(root/'run.json')
    revision.verify(manifest)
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

    def active_base_url(self, model):
        if hasattr(self.client, 'active_base_url'):
            return self.client.active_base_url(model)
        return getattr(self.client, 'base', None)

    def has_unused_backup(self, model):
        if hasattr(self.client, 'has_unused_backup'):
            return bool(self.client.has_unused_backup(model))
        return bool(getattr(self.client, 'has_unused_backup', False))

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
            inp = use.get('promptTokenCount', use.get('prompt_tokens', use.get('input_tokens', 0))) or 0
            outp = use.get('candidatesTokenCount', use.get('completion_tokens', use.get('output_tokens', 0))) or 0
            tot = use.get('totalTokenCount', use.get('total_tokens', inp + outp)) or 0
            self.usage['input_tokens'] += inp
            self.usage['output_tokens'] += outp
            self.usage['total_tokens'] += tot
            save(self.root/'budget.json', self.usage)
        return raw, headers


def is_payload_too_large(record):
    return (record.get('solver_transport_error', {}).get('http_status') == 413
            or record.get('error') == 'Gemini HTTP 413')


def effective_workers(configured):
    base = max(1, int(configured))
    raw = os.environ.get('VQA_WORKERS_CAP', '').strip()
    if not raw:
        return base
    try:
        cap = int(raw)
    except ValueError:
        return base
    return max(1, min(base, cap)) if cap >= 1 else base


class ConcurrentRunner(Runner):
    """Parallel independent instances; same-model/round dialogue ancestors finish first."""
    isolate_resume_errors = True
    def __init__(self, *args, stop_file=None, judge_fallback_model=None, round_ceiling=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.stop_file = Path(stop_file) if stop_file else None
        self.deferred_endpoints = set()
        self.judge_fallback_model = judge_fallback_model
        self.round_ceiling = round_ceiling

    def judge_options(self):
        primary = self.config['judge_model']
        options = [(primary, tokens) for tokens in (2048, 4096, 8192)]
        if self.judge_fallback_model and self.judge_fallback_model != primary:
            options.append((self.judge_fallback_model, 8192))
        return options

    def operator_stop_requested(self):
        return self.stop_file is not None and self.stop_file.exists()

    def request(self, path, body, kind):
        model = body.get('model') or path.rsplit('/', 1)[-1].split(':', 1)[0]
        endpoint = (kind, model)
        with self.lock:
            if self.operator_stop_requested():
                raise DeferredCall('Operator stopped before sending')
            if endpoint in self.deferred_endpoints:
                raise DeferredCall('Endpoint deferred for this pass')
        try:
            return super().request(path, body, kind)
        except Exception as error:
            status, saturated = self.service_error(error)
            if status in (401, 403, 404, 429, 503) or (kind == 'solver' and status == 413) or saturated:
                with self.lock:
                    first = endpoint not in self.deferred_endpoints
                    self.deferred_endpoints.add(endpoint)
                if first:
                    self.emit(f'警告：{kind} {endpoint[1]} 返回 HTTP {status}，本次暂缓该服务，其余题继续。', 'warning')
            raise

    @staticmethod
    def service_error(error):
        details = getattr(error, 'transport_details', {})
        status = details.get('http_status')
        label = safe_error(error)
        if status is None and label.startswith('Gemini HTTP '):
            status = int(label.removeprefix('Gemini HTTP ').split()[0])
        return status, 'upstream_rate_limit' in details.get('error_body', '')

    @staticmethod
    def round_outcomes(model):
        """Use valid human corrections first and treat technical gaps as incomplete."""
        outcomes = {}
        for rnd in model['rounds']:
            values = []
            for unit in rnd['units']:
                for item in unit['instances']:
                    reviewed_or_invalid = 'human_review' in item or any(issue != 'incorrect_awaiting_human_review' for issue in item['issues'])
                    values.append(item['verified_outcome'] if reviewed_or_invalid or item['verified_outcome'] in ('correct', 'incorrect') else item['auto_outcome'])
            complete = rnd['attempted'] and bool(values) and all(v in ('correct', 'incorrect') for v in values)
            outcomes[rnd['round']] = ('success' if all(v == 'correct' for v in values) else 'failure') if complete else 'incomplete'
        return outcomes

    @classmethod
    def spending_decided(cls, model, start=1, before=None):
        if model['invalid_reference_unresolved']:
            return False
        outcomes = [value for rnd, value in cls.round_outcomes(model).items()
                    if rnd >= start and (before is None or rnd < before)]
        return outcomes.count('failure') >= 2 or outcomes.count('success') >= 4

    def recover_grade(self, bundle, call, record, prior_turns):
        # Persist consumption before sending the one authorized judge request.
        record['recovery_attempt'] = {**record.pop('recovery_authorized'), 'started_at': now()}
        self.persist(bundle)
        try:
            self.grade(bundle, call, record, prior_turns)
        except Exception as error:
            record['judge_error'] = safe_error(error)
            record['recovery_attempt']['failed_at'] = now()
            if hasattr(error, 'transport_details'):
                record['judge_transport_error'] = error.transport_details
            self.persist(bundle)
            raise

    def can_skip_call_error(self, error):
        status, _ = self.service_error(error)
        label = safe_error(error)
        return (status is not None or isinstance(error, (ConnectionError, json.JSONDecodeError, DeferredCall))
                or label in ('Network timeout', 'Gemini transport failure')
                or label.startswith(('Invalid response:', 'Generation missing or incomplete', 'Incomplete chat response'))
                ) and label != 'Invalid response: reference requires review'

    def video_round(self, bundle):
        blocks = self.resume_blocks.get(bundle['name'], {})
        incomplete = bool(blocks)
        for reason in blocks.values():
            self.emit(f'保留待核对调用，其余可运行题目继续：{reason}', 'error')
        records = bundle['records']
        oversized_models = {row.get('model') for row in records.values() if is_payload_too_large(row)}
        start = self.config.get('start_round', 1)
        end = min(self.config['round_limit'], self.round_ceiling or self.config['round_limit'])
        held_models = set()
        try:
            for rnd in range(start, end + 1):
                for model in self.execution_models:
                    if self.stop_event.is_set() or self.operator_stop_requested():
                        return
                    if model in held_models:
                        continue
                    if ('solver', model) in self.deferred_endpoints:
                        incomplete = True
                        continue
                    calls = [c for c in bundle['plan']['calls'] if c['model'] == model and c['round'] == rnd]
                    status = next(m for m in self.protocol.summarize(bundle['plan'], records)['models'] if m['model'] == model)
                    earlier = self.round_outcomes(status)
                    missing = next((n for n in range(start, rnd) if earlier.get(n) == 'incomplete'), None)
                    if missing is not None:
                        incomplete = True
                        held_models.add(model)
                        self.emit(f'{model} 第 {missing} 轮有待补项，续跑优先补齐，暂不开始第 {rnd} 轮。', 'warning')
                        continue
                    if self.spending_decided(status, start=start, before=rnd):
                        held_models.add(model)
                        continue
                    for call in calls:
                        if self.operator_stop_requested():
                            return
                        prior = records.get(call['call_id'], {})
                        if prior.get('recovery_authorized', {}).get('action') != 'retry_missing_judge_once':
                            continue
                        if ('judge', self.config['judge_model']) in self.deferred_endpoints:
                            incomplete = True
                            break
                        payload = self.protocol.solver_payload(bundle['plan'], call, records)
                        try:
                            self.recover_grade(bundle, call, prior, payload['prior_generated_turns'])
                        except Exception as error:
                            if not self.can_skip_call_error(error):
                                raise
                            incomplete = True
                            if not isinstance(error, DeferredCall):
                                self.emit(f"{call['call_id']} 补判分跳过：{safe_error(error)}", 'warning')
                    if model in oversized_models:
                        incomplete = True
                        continue
                    pending = [c for c in calls if c['call_id'] not in records]
                    done = {c['question_id'] for c in calls if self.has_answer(records.get(c['call_id'], {}))}
                    running = {}
                    eff_workers = effective_workers(self.config['workers'])
                    with ThreadPoolExecutor(max_workers=eff_workers) as pool:
                        while pending or running:
                            if self.stop_event.is_set() or self.operator_stop_requested():
                                for future in running:
                                    future.cancel()
                                return
                            if ('solver', model) in self.deferred_endpoints and pending:
                                incomplete = True
                                pending.clear()
                            if not pending and not running:
                                break
                            ready = [c for c in pending if set(c['ancestors']) <= done]
                            for call in ready[:max(0, eff_workers-len(running))]:
                                pending.remove(call)
                                running[pool.submit(self.solve, bundle, call)] = call
                            if not running:
                                incomplete = True
                                self.emit(f'{model} R{rnd:02d} 暂留 {len(pending)} 条缺少上文的作答。', 'error')
                                break
                            completed, _ = wait(running, timeout=.25, return_when=FIRST_COMPLETED)
                            for future in completed:
                                call = running.pop(future)
                                try:
                                    future.result()
                                except Exception as error:
                                    if not self.can_skip_call_error(error):
                                        raise
                                    incomplete = True
                                if self.has_answer(records.get(call['call_id'], {})):
                                    done.add(call['question_id'])
        except Exception as error:
            self.stop_event.set()
            self.emit('Validation paused: '+safe_error(error), 'error')
        finally:
            if incomplete:
                self.has_gaps = True

    @staticmethod
    def has_answer(record):
        return record.get('status') == 'ok' and bool(record.get('answer_text'))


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
    target = root/'status.html'; temp = root/'status.html.tmp'; temp.write_text(document, encoding='utf-8'); replace_snapshot(temp, target)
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



def execute(root, env_file=None, client=None, execution_models=None, retry_failures=False, stop_file=None, judge_fallback_model=None, round_ceiling=None):
    root = Path(root).resolve()
    with run_lock(root):
        manifest, bundle = load_run(root)
        config = bundle['plan']['config']
        active = config['active_models'] if execution_models is None else execution_models
        report = protocol.summarize(bundle['plan'], bundle['records'])
        for model in report['models']:
            if execution_models is not None and model['model'] not in execution_models:
                continue
            if model['invalid_reference_unresolved']:
                raise ValueError('Reference requires reconciliation before further requests')
            for rnd in model['rounds']:
                for unit in rnd['units']:
                    for item in unit['instances']:
                        if bundle['records'].get(item['call_id'], {}).get('human_review') and item['verified_outcome'] == 'incomplete':
                            raise ValueError('Unresolved human review requires reconciliation before further requests')
        if client is None:
            endpoint, judge_key, judge_backup = resolve_judge_credentials(config['endpoint'], env_file)
            key = judge_key or load_credentials(env_file, endpoint)[0]
            if not key:
                raise ValueError('Set JUDGE_API_KEY (or GEMINI_API_KEY) in the environment or an authorized private env file')
            use_proxy = manifest.get('default_use_proxy',config.get('default_use_proxy',True))
            client = Client(key, endpoint, allow_http=endpoint.startswith('http://'), use_proxy=use_proxy)
            if judge_backup:
                b_ep, b_key = judge_backup
                backup_client = Client(b_key, b_ep, allow_http=b_ep.startswith('http://'), use_proxy=use_proxy)
                client = FailoverClient('JUDGE', client, backup_client)
        if config.get('model_routes'):
            active_set = set(active or config.get('active_models') or config.get('models') or protocol.MODELS)
            active_routes = {m: r for m, r in config['model_routes'].items() if m in active_set}
            if active_routes:
                client = RoutedClient(client, active_routes, env_file)
        extra=sum(a['extra_requests'] for a in manifest.get('budget_amendments',[]))
        bounded = BudgetClient(client, root, config['max_requests']+extra)
        if retry_failures and not (stop_file and Path(stop_file).exists()) and bounded.usage['requests'] < bounded.limit:
            from reconcile_solver import prepare_manual_retry
            counts = prepare_manual_retry(root, manifest, bundle, active, round_ceiling=round_ceiling)
            if any(counts.values()):
                print(f"本次继续评估：重试失败作答 {counts['solver']} 条，补判分 {counts['judge']} 条。", flush=True)
        def update(runner):
            refresh_status(root, runner.state)
        runner = ConcurrentRunner(bounded, config, [bundle], root/'results', update, execution_models=execution_models, stop_file=stop_file,
                                  judge_fallback_model=judge_fallback_model, round_ceiling=round_ceiling)
        runner.calls = bounded.usage['requests']
        runner.request_limit=bounded.limit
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
    prep.add_argument('--routes', type=Path, help='Per-model endpoint/protocol/key environment names; no secrets')
    prep.add_argument('--base-url', required=True); prep.add_argument('--judge-model', required=True)
    prep.add_argument('--models', nargs='+', default=list(protocol.MODELS))
    prep.add_argument('--plan-models', nargs='+', help='Subset of models frozen into plan')
    prep.add_argument('--solver-identity-policy', choices=('strict', 'requested', 'report_only'), default='requested')
    prep.add_argument('--solver-max-output-tokens', type=int, default=24576)
    prep.add_argument('--workers', type=int, default=4); prep.add_argument('--fps', type=float, default=0.25)
    prep.add_argument('--max-inline-mb', type=int, default=64); prep.add_argument('--max-requests', type=int)
    prep.add_argument('--direct-default', action='store_true', help='Direct connection for default endpoint and judge, bypass environment proxy')
    prep.add_argument('--crf', type=int, choices=range(0,52), default=23, help='Explicit transcode quality, frozen with derived media')
    prep.add_argument('--normalize-small-start', action='store_true', help='With transcode, allow a container start offset up to 50 ms and verify the zero-based transport output')
    prep.add_argument('--accept-missing-review-binding', action='store_true',
                      help='Use saved card/rubric when their annotations are missing; record operator override')
    prep.add_argument('--auto-transport', action='store_true', help='Preflight media size and transcode only oversized transport files')
    prep.add_argument('--video-max-kbps', type=int, help='Optional bitrate cap for derived transport files')
    prep.add_argument('--transcode', action='store_true', help='Re-encode video at 720 short edge, CRF 23; explicit input change')
    prep.add_argument('--video-accel', choices=VIDEO_ACCEL_MODES, help='FFmpeg acceleration for newly prepared media')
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
