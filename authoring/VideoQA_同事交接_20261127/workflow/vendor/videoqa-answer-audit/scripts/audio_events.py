#!/usr/bin/env python3
"""Locate non-speech sound events in an audio window as a text timeline (and optionally a loudness plot).

The platform model cannot listen to audio. This tool turns loudness over time into data it can read:
when sounds start and stop, how long they last, and the gaps between repeats. It does not identify what
a sound is; combine it with frames (media.py frame), subtitles and speech.py transcripts for that.
"""
import argparse
import array
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import wave

from media import executable, seconds

RATE = 16000


def loudness(source, start, end, track, step):
    with tempfile.TemporaryDirectory(prefix="videoqa-tools-") as scratch:
        cmd = [executable("ffmpeg", Path(scratch)), "-hide_banner", "-nostdin", "-v", "error",
               "-protocol_whitelist", "file,pipe", "-ss", format(start, "f"), "-t", format(end - start, "f"),
               "-i", str(source), "-map", f"0:a:{track}", "-vn", "-ac", "1", "-ar", str(RATE),
               "-c:a", "pcm_s16le", "-f", "wav", str(Path(scratch) / "window.wav")]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if result.returncode:
            raise ValueError(f"Audio decode failed (FFmpeg {result.returncode}): {result.stderr.decode(errors='replace')[-600:]}")
        with wave.open(str(Path(scratch) / "window.wav"), "rb") as audio:
            frames = audio.readframes(audio.getnframes())
    samples = array.array("h")
    samples.frombytes(frames[: len(frames) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    hop = max(1, int(RATE * step))
    levels = []
    for i in range(0, len(samples), hop):
        chunk = samples[i:i + hop]
        rms = math.sqrt(sum(v * v for v in chunk) / len(chunk)) if chunk else 0
        levels.append(20 * math.log10(rms / 32768) if rms > 0 else -96.0)
    return levels


def events(levels, start, step, margin, min_gap):
    if not levels:
        return -96.0, -96.0, []
    ordered = sorted(levels)
    floor = ordered[len(ordered) // 5]
    threshold = max(floor + margin, -60.0)
    found, current = [], None
    for i, level in enumerate(levels):
        t = start + i * step
        if level >= threshold:
            if current and t - current["end"] <= min_gap:
                current["end"], current["peak_db"] = t + step, max(current["peak_db"], level)
            else:
                current = {"start": t, "end": t + step, "peak_db": level}
                found.append(current)
    for event in found:
        event.update(start_sec=round(event.pop("start"), 3), end_sec=round(event.pop("end"), 3), peak_db=round(event["peak_db"], 1))
        event["duration_sec"] = round(event["end_sec"] - event["start_sec"], 3)
    gaps = [round(b["start_sec"] - a["end_sec"], 3) for a, b in zip(found, found[1:])]
    for event, gap in zip(found[1:], gaps):
        event["gap_before_sec"] = gap
    return round(floor, 1), round(threshold, 1), found


def plot(levels, start, step, threshold, path):
    from PIL import Image, ImageDraw
    width, height, top = 1600, 360, 20
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    span = len(levels) * step
    y = lambda db: top + (height - 2 * top) * (1 - (max(db, -70) + 70) / 70)
    x = lambda t: int((t - start) / span * (width - 1)) if span else 0
    for second in range(math.ceil(start), math.floor(start + span) + 1):
        draw.line((x(second), top, x(second), height - top), fill=(230, 230, 230))
        if second % 5 == 0:
            draw.text((x(second) + 2, height - top + 2), f"{second}s", fill="black")
    draw.line((0, y(threshold), width, y(threshold)), fill=(220, 0, 0))
    draw.line([(x(start + i * step), y(level)) for i, level in enumerate(levels)], fill=(0, 70, 200), width=2)
    image.save(path, "PNG", optimize=True)
    return str(Path(path).resolve())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--start", type=seconds, required=True)
    parser.add_argument("--end", type=seconds, required=True)
    parser.add_argument("--cutoff", type=seconds, help="latest permitted source time (query_time_sec)")
    parser.add_argument("--track", type=int, default=0)
    parser.add_argument("--step", type=float, default=0.05, help="analysis hop in seconds")
    parser.add_argument("--margin-db", type=float, default=12.0, help="event threshold above the noise floor")
    parser.add_argument("--min-gap", type=float, default=0.15, help="merge events separated by less than this")
    parser.add_argument("--plot", type=Path, help="also write a loudness plot (PNG, < 600 KB)")
    args = parser.parse_args()
    end = min(args.end, args.cutoff) if args.cutoff is not None else args.end
    try:
        if end <= args.start or end - args.start > 120:
            raise ValueError("Require 0 < end - start <= 120 seconds (after cutoff)")
        levels = loudness(args.source.resolve(strict=True), args.start, end, args.track, args.step)
        floor, threshold, found = events(levels, float(args.start), args.step, args.margin_db, args.min_gap)
        result = {"source": str(args.source), "start_sec": float(args.start), "end_sec": float(end), "track": args.track,
                  "noise_floor_db": floor, "threshold_db": threshold, "events": found,
                  "note": "响度事件只说明何时有声音、持续多久、间隔多少；声音是什么须结合画面、字幕和 speech.py 转写判断。"}
        if args.plot:
            result["plot"] = plot(levels, float(args.start), args.step, threshold, args.plot)
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"audio_events: {exc}\n")


if __name__ == "__main__":
    main()
