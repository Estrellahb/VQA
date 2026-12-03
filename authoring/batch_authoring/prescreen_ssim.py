#!/usr/bin/env python3
"""Pre-authoring zero-token SSIM prescreening tool.

Mirrors the production `validation/run.py` automatic transport transcoding (3-stage libx264
escalation) and `transport_similarity()` (0.93 SSIM gate, with PTS-aligned prefix sampling)
before Codex authoring / Astra QC consumes any tokens.

Three-layer funnel:
  Layer 0: Fast `ffprobe` metadata & risk profiling (duration, resolution, start_time, v_start)
  Layer 1: Full-video (`full.mp4`) 3-stage libx264 simulation against route `byte_limit`
  Layer 2: Representative prefix window(s) for borderline or non-zero `v_start` videos

Supports JSONL checkpoint/resume and outputs `_prescreen_ssim_manifest.json` bucketed into:
  - `ready_for_authoring`
  - `borderline_review`
  - `rejected_ssim`
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time

# Matches argon/neon 32 MiB route: 3 * ((33554432 - 1048576) // 4) = 24,379,392 bytes (~23.25 MiB)
DEFAULT_BYTE_LIMIT = 3 * ((33554432 - 1048576) // 4)
DEFAULT_SSIM_THRESHOLD = 0.93
DEFAULT_MARGIN_THRESHOLD = 0.945
VIDEO_EXTS = {'.mp4', '.mkv', '.mov', '.webm', '.avi', '.m4v'}


def utc_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def parse_fraction(raw: str | None) -> float:
    if not raw:
        return 0.0
    if '/' in raw:
        num, den = raw.split('/', 1)
        try:
            d = float(den)
            return float(num) / d if d else 0.0
        except ValueError:
            return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def probe_video(path: Path) -> dict:
    cmd = [
        'ffprobe', '-v', 'error',
        '-show_entries',
        'format=duration,size,bit_rate,start_time:'
        'stream=codec_type,codec_name,width,height,r_frame_rate,avg_frame_rate,start_time',
        '-of', 'json', str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', check=True)
    data = json.loads(res.stdout)
    streams = data.get('streams') or []
    video = next((s for s in streams if s.get('codec_type') == 'video'), None)
    if video is None:
        raise ValueError('No video stream found')
    fmt = data.get('format') or {}
    audio = any(s.get('codec_type') == 'audio' for s in streams)
    r_fps = parse_fraction(video.get('r_frame_rate'))
    avg_fps = parse_fraction(video.get('avg_frame_rate'))
    fps = r_fps if r_fps > 0 else avg_fps
    size = int(fmt.get('size') or path.stat().st_size)
    return {
        'duration': float(fmt['duration']),
        'size': size,
        'mb': round(size / 1048576, 2),
        'bit_rate_kbps': round(float(fmt.get('bit_rate') or 0) / 1000, 1),
        'format_start': float(fmt.get('start_time') or 0.0),
        'v_start': float(video.get('start_time') or 0.0),
        'codec': video.get('codec_name') or '',
        'width': int(video['width']),
        'height': int(video['height']),
        'r_frame_rate': video.get('r_frame_rate') or '',
        'fps': round(fps, 4),
        'audio': audio,
    }


def transport_similarity(source: Path, derived: Path, seconds: float, *,
                         align_start: bool, threads: int = 2) -> float | None:
    sample = (
        'setpts=PTS-STARTPTS,fps=1/4,scale=480:270,setsar=1'
        if align_start else
        'fps=1/4,scale=480:270,setsar=1,setpts=PTS-STARTPTS'
    )
    cmd = [
        'ffmpeg', '-nostdin', '-v', 'info',
        '-threads', str(max(1, threads)),
        '-filter_complex_threads', '1',
        '-t', str(seconds), '-i', str(source),
        '-t', str(seconds), '-i', str(derived),
        '-filter_complex', f'[0:v]{sample}[a];[1:v]{sample}[b];[a][b]ssim=shortest=1',
        '-an', '-f', 'null', '-',
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace', check=True)
    match = re.search(r'\bAll:(\d+(?:\.\d+)?)', res.stderr)
    return float(match.group(1)) if match else None


def encode_transport_copy(source: Path, target: Path, *, cutoff: float | None, has_audio: bool,
                          crf: int, kbps: int, preset: str, audio_kbps: int,
                          tune: str | None, two_pass: bool, threads: int, scratch: Path) -> None:
    vf = []
    if cutoff is not None:
        vf += [f'trim=end={cutoff:.9f}', 'setpts=PTS-STARTPTS']
    vf += ["scale=w='if(gte(iw,ih),-2,720)':h='if(gte(iw,ih),720,-2)'"]
    before_input = ['-t', f'{cutoff + 5:.3f}'] if cutoff is not None else []
    filters = ['-vf', ','.join(vf)]
    if cutoff is not None and has_audio:
        filters += ['-af', f'atrim=end={cutoff:.9f},asetpts=PTS-STARTPTS']

    common_thr = ['-threads', str(max(1, threads))]
    # Use -fps_mode cfr to stay consistent with Linux ffmpeg 6.1 production
    fps_mode = ['-fps_mode', 'cfr']

    if two_pass:
        passlog = scratch / 'x264_2pass'
        tune_args = ['-tune', tune] if tune else []
        maxrate_2p = int(kbps * 1.5)
        vrate = ['-b:v', f'{kbps}k', '-maxrate', f'{maxrate_2p}k', '-bufsize', f'{kbps * 2}k']
        cmd_p1 = [
            'ffmpeg', '-y', '-nostdin', '-v', 'error', *common_thr, *before_input, '-i', str(source),
            '-map', '0:v:0', '-an', '-sn', '-dn', *fps_mode,
            '-c:v', 'libx264', '-preset', preset, *tune_args, *vrate, '-pix_fmt', 'yuv420p',
            '-vf', ','.join(vf), '-pass', '1', '-passlogfile', str(passlog), '-f', 'null', os.devnull,
        ]
        cmd_p2 = [
            'ffmpeg', '-y', '-nostdin', '-v', 'error', *common_thr, *before_input, '-i', str(source),
            '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn', *fps_mode,
            '-c:v', 'libx264', '-preset', preset, *tune_args, *vrate, '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-b:a', f'{audio_kbps}k', '-map_metadata', '-1',
            *filters, '-pass', '2', '-passlogfile', str(passlog), '-movflags', '+faststart', str(target),
        ]
        subprocess.run(cmd_p1, check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')
        subprocess.run(cmd_p2, check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')
        return

    encode = ['-preset', preset, '-crf', str(crf)]
    if tune:
        encode += ['-tune', tune]
    bitrate = ['-maxrate', f'{kbps}k', '-bufsize', f'{kbps * 2}k']
    cmd = [
        'ffmpeg', '-y', '-nostdin', '-v', 'error', *common_thr, *before_input, '-i', str(source),
        '-map', '0:v:0', '-map', '0:a:0?', '-sn', '-dn', *fps_mode,
        '-c:v', 'libx264', *encode, '-pix_fmt', 'yuv420p',
        '-c:a', 'aac', '-b:a', f'{audio_kbps}k', '-map_metadata', '-1',
        *bitrate, *filters, '-movflags', '+faststart', str(target),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True, encoding='utf-8', errors='replace')


def simulate_transport_check(source: Path, meta: dict, *, cutoff: float | None, byte_limit: int,
                             ssim_threshold: float, threads: int,
                             legacy_unaligned_prefix: bool = False) -> dict:
    """Run the exact 3-stage libx264 escalation used by validation/run.py."""
    seconds = meta['duration'] if cutoff is None else cutoff
    has_audio = meta['audio']
    base_audio = 96 if has_audio else 0
    base_kbps = int(byte_limit * 8 * 0.94 / seconds / 1000) - base_audio
    if base_kbps < 100:
        return {
            'passed': False, 'reason': 'bitrate_too_low', 'stage': -1,
            'kbps': base_kbps, 'ssim': None, 'actual_bytes': None, 'seconds': seconds,
        }

    stages = [
        # Stage 0: fast CRF 25, 96k audio, 0.94 factor
        {'stage': 0, 'preset': 'fast', 'crf': 25, 'audio_kbps': base_audio,
         'factor': 0.94, 'tune': None, 'two_pass': False},
        # Stage 1: slow CRF 22, 64k audio, 0.94 factor
        {'stage': 1, 'preset': 'slow', 'crf': 22, 'audio_kbps': (64 if has_audio else 0),
         'factor': 0.94, 'tune': None, 'two_pass': False},
        # Stage 2: 2-pass slow -tune ssim, 64k audio, 0.95 factor
        {'stage': 2, 'preset': 'slow', 'crf': 22, 'audio_kbps': (64 if has_audio else 0),
         'factor': 0.95, 'tune': 'ssim', 'two_pass': True},
    ]

    align_start = (cutoff is not None) and (not legacy_unaligned_prefix)
    history = []
    last = None
    with tempfile.TemporaryDirectory(prefix='prescreen-ssim-') as tmp:
        scratch = Path(tmp)
        target = scratch / ('full.mp4' if cutoff is None else f'prefix-{cutoff}.mp4')
        for st in stages:
            kbps = int(byte_limit * 8 * st['factor'] / seconds / 1000) - st['audio_kbps']
            if kbps < 100:
                last = {'passed': False, 'reason': 'bitrate_too_low', 'stage': st['stage'],
                        'kbps': kbps, 'ssim': None, 'actual_bytes': None, 'seconds': seconds}
                history.append(last)
                break
            target.unlink(missing_ok=True)
            encode_transport_copy(
                source, target, cutoff=cutoff, has_audio=has_audio,
                crf=st['crf'], kbps=kbps, preset=st['preset'],
                audio_kbps=(st['audio_kbps'] or 64), tune=st['tune'],
                two_pass=st['two_pass'], threads=threads, scratch=scratch,
            )
            actual_bytes = target.stat().st_size
            if actual_bytes > byte_limit:
                last = {'passed': False, 'reason': 'oversized', 'stage': st['stage'],
                        'kbps': kbps, 'ssim': None, 'actual_bytes': actual_bytes, 'seconds': seconds}
                history.append(last)
                # Mirrors validation/run.py: oversized on CPU libx264 does not escalate further
                break
            sim = transport_similarity(source, target, seconds, align_start=align_start, threads=threads)
            passed = (sim is not None) and (sim >= ssim_threshold)
            last = {
                'passed': passed,
                'reason': 'ok' if passed else ('ssim_none' if sim is None else 'ssim_below_threshold'),
                'stage': st['stage'],
                'kbps': kbps,
                'ssim': round(sim, 6) if sim is not None else None,
                'actual_bytes': actual_bytes,
                'seconds': seconds,
            }
            history.append(last)
            if passed:
                break
    return {**(last or {}), 'attempts': history}


def screen_one(item: dict, args: argparse.Namespace) -> dict:
    t0 = time.perf_counter()
    path = Path(item['path'])
    base_record = {
        'path': str(path),
        'rel': item.get('rel') or path.name,
        'source_bucket': item.get('source_bucket'),
        'checked_at': utc_now(),
    }
    if not path.is_file():
        return {**base_record, 'ssim_status': 'ERROR', 'reason': 'file_not_found',
                'elapsed_sec': round(time.perf_counter() - t0, 2)}

    try:
        st = path.stat()
        base_record['file_mtime_ns'] = st.st_mtime_ns
        meta = probe_video(path)
    except Exception as exc:
        return {**base_record, 'ssim_status': 'ERROR', 'reason': f'ffprobe_failed: {exc}',
                'elapsed_sec': round(time.perf_counter() - t0, 2)}

    dur = meta['duration']
    short_edge = min(meta['width'], meta['height'])
    fps = meta['fps']
    vstart_frames = round(meta['v_start'] * fps, 3) if fps > 0 else 0.0
    vstart_risk = vstart_frames >= 0.95
    cap_full_kbps = int(args.byte_limit * 8 * 0.94 / dur / 1000) - (96 if meta['audio'] else 0) if dur > 0 else 0

    record = {
        **base_record,
        **meta,
        'vstart_offset_frames': vstart_frames,
        'vstart_risk': vstart_risk,
        'cap_full_kbps': cap_full_kbps,
        'ssim_full': None,
        'ssim_full_stage': None,
        'ssim_prefix_min': None,
        'ssim_prefix_results': [],
        'min_ssim': None,
    }

    # Layer 0: Metadata redlines (aligned with validation/run.py)
    if not (args.min_duration - 0.01 <= dur <= args.max_duration + 0.01):
        record['ssim_status'] = 'REJECT_METADATA'
        record['reason'] = f'duration {dur:.2f}s outside [{args.min_duration}, {args.max_duration}]'
        record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
        return record
    if short_edge < args.min_short_edge:
        record['ssim_status'] = 'REJECT_METADATA'
        record['reason'] = f'short_edge {short_edge} < {args.min_short_edge}'
        record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
        return record
    if abs(meta['format_start']) > 0.01:
        record['ssim_status'] = 'REJECT_METADATA'
        record['reason'] = f"format start_time {meta['format_start']:.4f}s > 0.01s"
        record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
        return record
    if cap_full_kbps < 100:
        record['ssim_status'] = 'REJECT_BITRATE_TOO_LOW'
        record['reason'] = f'cap_full_kbps={cap_full_kbps} < 100'
        record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
        return record

    # Fast pass: already within byte_limit (no full transport transcode needed) and not forced prefix check
    if meta['size'] <= args.byte_limit and not (args.check_prefix_mode == 'always' or (args.check_prefix_mode == 'auto' and vstart_risk)):
        record['ssim_status'] = 'PASS_FAST'
        record['reason'] = 'source_within_byte_limit'
        record['min_ssim'] = 1.0
        record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
        return record

    # Layer 1: Full-video transport simulation (when source exceeds byte_limit)
    if meta['size'] > args.byte_limit:
        try:
            full_res = simulate_transport_check(
                path, meta, cutoff=None, byte_limit=args.byte_limit,
                ssim_threshold=args.ssim_threshold, threads=args.threads,
                legacy_unaligned_prefix=args.legacy_unaligned_prefix,
            )
        except Exception as exc:
            record['ssim_status'] = 'ERROR'
            record['reason'] = f'full_sim_error: {exc}'
            record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
            return record

        record['ssim_full'] = full_res.get('ssim')
        record['ssim_full_stage'] = full_res.get('stage')
        record['full_detail'] = full_res
        if not full_res.get('passed'):
            record['ssim_status'] = 'REJECT_FULL'
            record['reason'] = f"full_{full_res.get('reason')}: ssim={full_res.get('ssim')} kbps={full_res.get('kbps')}"
            record['min_ssim'] = full_res.get('ssim')
            record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
            return record
    else:
        record['ssim_full'] = 1.0
        record['ssim_full_stage'] = -1

    # Layer 2: Representative prefix window(s)
    full_val = record['ssim_full'] if record['ssim_full'] is not None else 1.0
    need_prefix = (
        args.check_prefix_mode == 'always'
        or (args.check_prefix_mode == 'auto' and (vstart_risk or full_val < args.margin_threshold))
    )

    prefix_scores = []
    if need_prefix:
        primary_cutoff = round(dur * 0.55, 1)
        cutoffs_to_run = [primary_cutoff]
        idx = 0
        while idx < len(cutoffs_to_run):
            cutoff = cutoffs_to_run[idx]
            idx += 1
            try:
                pres = simulate_transport_check(
                    path, meta, cutoff=cutoff, byte_limit=args.byte_limit,
                    ssim_threshold=args.ssim_threshold, threads=args.threads,
                    legacy_unaligned_prefix=args.legacy_unaligned_prefix,
                )
            except Exception as exc:
                record['ssim_status'] = 'ERROR'
                record['reason'] = f'prefix_{cutoff}_error: {exc}'
                record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
                return record
            record['ssim_prefix_results'].append({'cutoff_sec': cutoff, **pres})
            if pres.get('ssim') is not None:
                prefix_scores.append(pres['ssim'])
            if not pres.get('passed'):
                record['ssim_prefix_min'] = min(prefix_scores) if prefix_scores else None
                record['min_ssim'] = min([v for v in [record['ssim_full'], record['ssim_prefix_min']] if v is not None], default=None)
                record['ssim_status'] = 'REJECT_PREFIX'
                record['reason'] = f"prefix-{cutoff}_{pres.get('reason')}: ssim={pres.get('ssim')} kbps={pres.get('kbps')}"
                record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
                return record
            # Expand to 35% and 75% windows if primary window is borderline
            if idx == 1 and pres.get('ssim') is not None and pres['ssim'] < args.margin_threshold:
                for extra_frac in (0.35, 0.75):
                    extra_c = round(dur * extra_frac, 1)
                    if extra_c >= 4.0 and extra_c not in cutoffs_to_run:
                        cutoffs_to_run.append(extra_c)

    record['ssim_prefix_min'] = min(prefix_scores) if prefix_scores else None
    all_scores = [v for v in [record['ssim_full'], record['ssim_prefix_min']] if v is not None]
    min_ssim = min(all_scores) if all_scores else None
    record['min_ssim'] = round(min_ssim, 6) if min_ssim is not None else None

    if min_ssim is not None and min_ssim < args.margin_threshold:
        record['ssim_status'] = 'WARN_BORDERLINE'
        record['reason'] = f'passed_low_margin: min_ssim={min_ssim:.4f} < {args.margin_threshold}'
    else:
        record['ssim_status'] = 'PASS'
        record['reason'] = 'ok'
    record['elapsed_sec'] = round(time.perf_counter() - t0, 2)
    return record


def load_items(args: argparse.Namespace) -> list[dict]:
    items = []
    if args.manifest:
        mpath = Path(args.manifest).resolve()
        data = json.loads(mpath.read_text(encoding='utf-8'))
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict) and entry.get('path'):
                    items.append({'path': entry['path'], 'rel': entry.get('rel') or Path(entry['path']).name,
                                  'source_bucket': entry.get('source_bucket') or 'list'})
        elif isinstance(data, dict):
            for bucket in args.buckets:
                for entry in data.get(bucket, []):
                    if isinstance(entry, dict) and entry.get('path'):
                        items.append({'path': entry['path'], 'rel': entry.get('rel') or Path(entry['path']).name,
                                      'source_bucket': bucket})
        else:
            raise ValueError('Unsupported manifest JSON format')
    else:
        root = Path(args.input_dir).resolve()
        if not root.is_dir():
            raise ValueError(f'Input directory not found: {root}')
        for p in sorted(root.rglob('*')):
            if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
                items.append({'path': str(p), 'rel': p.relative_to(root).as_posix(), 'source_bucket': 'input_dir'})
    if args.limit is not None and args.limit > 0:
        items = items[:args.limit]
    return items


def cache_key_for(item: dict, signature: str) -> str:
    p = Path(item['path'])
    try:
        st = p.stat()
        return f"{item.get('rel') or p.name}|{st.st_size}|{st.st_mtime_ns}|{signature}"
    except OSError:
        return f"{item.get('rel') or p.name}|missing|{signature}"


def load_cache(cache_path: Path) -> dict[str, dict]:
    cached: dict[str, dict] = {}
    if not cache_path.is_file():
        return cached
    for line in cache_path.read_text(encoding='utf-8', errors='replace').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
            k = row.get('_cache_key')
            if k:
                cached[k] = row
        except json.JSONDecodeError:
            continue
    return cached


def build_manifest(results: list[dict], args: argparse.Namespace) -> dict:
    ready = [r for r in results if r.get('ssim_status') in ('PASS', 'PASS_FAST')]
    borderline = [r for r in results if r.get('ssim_status') == 'WARN_BORDERLINE']
    rejected = [r for r in results if r.get('ssim_status') not in ('PASS', 'PASS_FAST', 'WARN_BORDERLINE')]

    ready.sort(key=lambda r: (-(r.get('min_ssim') or 0.0), r.get('rel', '')))
    borderline.sort(key=lambda r: (-(r.get('min_ssim') or 0.0), r.get('rel', '')))
    rejected.sort(key=lambda r: (r.get('ssim_status', ''), r.get('rel', '')))

    counts: dict[str, int] = {}
    for r in results:
        st = r.get('ssim_status', 'UNKNOWN')
        counts[st] = counts.get(st, 0) + 1

    elapsed_vals = [r['elapsed_sec'] for r in results if isinstance(r.get('elapsed_sec'), (int, float))]
    return {
        'generated_at': utc_now(),
        'config': {
            'byte_limit': args.byte_limit,
            'ssim_threshold': args.ssim_threshold,
            'margin_threshold': args.margin_threshold,
            'check_prefix_mode': args.check_prefix_mode,
            'legacy_unaligned_prefix': args.legacy_unaligned_prefix,
            'min_duration': args.min_duration,
            'max_duration': args.max_duration,
            'min_short_edge': args.min_short_edge,
            'workers': args.workers,
            'threads': args.threads,
        },
        'summary': {
            'total': len(results),
            'ready_for_authoring_count': len(ready),
            'borderline_review_count': len(borderline),
            'rejected_ssim_count': len(rejected),
            'status_counts': counts,
            'avg_elapsed_sec': round(sum(elapsed_vals) / len(elapsed_vals), 2) if elapsed_vals else 0.0,
        },
        'ready_for_authoring': ready,
        'borderline_review': borderline,
        'rejected_ssim': rejected,
    }


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description='Zero-token pre-authoring SSIM prescreener aligned with validation/run.py')
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument('--input-dir', type=Path, help='Directory to scan recursively for candidate videos')
    src.add_argument('--manifest', type=Path, help='Existing _prescreen_manifest.json (reads clean_le180 + over_180)')
    p.add_argument('--buckets', nargs='+', default=['clean_le180', 'over_180'],
                   help='Buckets to read from --manifest (default: clean_le180 over_180)')
    p.add_argument('--output', type=Path, help='Output JSON path (default: <dir>/_prescreen_ssim_manifest.json)')
    p.add_argument('--cache', type=Path, help='JSONL checkpoint cache path (default: <out_dir>/_prescreen_ssim_cache.jsonl)')
    p.add_argument('--workers', type=int, default=1, help='Concurrent videos (default: 1, low CPU footprint)')
    p.add_argument('--threads', type=int, default=4, help='FFmpeg threads per worker (default: 4)')
    p.add_argument('--byte-limit', type=int, default=DEFAULT_BYTE_LIMIT,
                   help=f'Transport byte cap (default: {DEFAULT_BYTE_LIMIT} = 23.25 MiB)')
    p.add_argument('--ssim-threshold', type=float, default=DEFAULT_SSIM_THRESHOLD,
                   help='Hard SSIM pass gate (default: 0.93)')
    p.add_argument('--margin-threshold', type=float, default=DEFAULT_MARGIN_THRESHOLD,
                   help='Borderline margin threshold (default: 0.945)')
    p.add_argument('--check-prefix-mode', choices=('auto', 'always', 'never'), default='auto',
                   help='When to run Layer-2 representative prefix check (default: auto)')
    p.add_argument('--legacy-unaligned-prefix', action='store_true',
                   help='Simulate legacy pre-fix unaligned prefix SSIM (default: False, uses fixed aligned filter)')
    p.add_argument('--min-duration', type=float, default=300.0, help='Minimum duration in seconds (default: 300)')
    p.add_argument('--max-duration', type=float, default=900.0, help='Maximum duration in seconds (default: 900)')
    p.add_argument('--min-short-edge', type=int, default=720, help='Minimum short edge in pixels (default: 720)')
    p.add_argument('--limit', type=int, help='Optional limit on number of videos to screen')
    p.add_argument('--no-resume', action='store_true', help='Ignore existing JSONL cache and re-screen all')
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.workers < 1:
        raise ValueError('--workers must be >= 1')
    base_dir = Path(args.manifest).resolve().parent if args.manifest else Path(args.input_dir).resolve()
    output_path = Path(args.output).resolve() if args.output else (base_dir / '_prescreen_ssim_manifest.json')
    cache_path = Path(args.cache).resolve() if args.cache else (output_path.parent / '_prescreen_ssim_cache.jsonl')
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.parent.mkdir(parents=True, exist_ok=True)

    items = load_items(args)
    sig = (f'bl={args.byte_limit}|th={args.ssim_threshold}|mg={args.margin_threshold}|'
           f'pm={args.check_prefix_mode}|leg={int(args.legacy_unaligned_prefix)}|'
           f'dur={args.min_duration}-{args.max_duration}|se={args.min_short_edge}')
    cached = {} if args.no_resume else load_cache(cache_path)

    results: list[dict] = []
    pending: list[tuple[dict, str]] = []
    for item in items:
        key = cache_key_for(item, sig)
        if key in cached:
            results.append(cached[key])
        else:
            pending.append((item, key))

    print(f'[prescreen_ssim] total={len(items)} cached={len(results)} pending={len(pending)} '
          f'workers={args.workers} threads={args.threads}', flush=True)

    lock = threading.Lock()
    done_count = len(results)
    total = len(items)

    def run_item(pair: tuple[dict, str]) -> dict:
        item, key = pair
        res = screen_one(item, args)
        res['_cache_key'] = key
        with lock:
            with cache_path.open('a', encoding='utf-8') as fh:
                fh.write(json.dumps(res, ensure_ascii=False) + '\n')
        return res

    if pending:
        if args.workers == 1:
            for pair in pending:
                res = run_item(pair)
                results.append(res)
                done_count += 1
                print(f'  [{done_count}/{total}] {res["ssim_status"]:18s} min_ssim={res.get("min_ssim")} '
                      f'full={res.get("ssim_full")} pref={res.get("ssim_prefix_min")} '
                      f'({res.get("elapsed_sec")}s) {res.get("rel")}', flush=True)
        else:
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futs = {pool.submit(run_item, pair): pair for pair in pending}
                for fut in as_completed(futs):
                    res = fut.result()
                    results.append(res)
                    done_count += 1
                    print(f'  [{done_count}/{total}] {res["ssim_status"]:18s} min_ssim={res.get("min_ssim")} '
                          f'full={res.get("ssim_full")} pref={res.get("ssim_prefix_min")} '
                          f'({res.get("elapsed_sec")}s) {res.get("rel")}', flush=True)

    # Strip internal _cache_key before final manifest output
    clean_results = [{k: v for k, v in r.items() if k != '_cache_key'} for r in results]
    manifest = build_manifest(clean_results, args)
    tmp_out = output_path.with_suffix(output_path.suffix + '.tmp')
    tmp_out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(tmp_out, output_path)
    print(f'[prescreen_ssim] DONE -> {output_path} | summary={json.dumps(manifest["summary"], ensure_ascii=False)}', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
