#!/usr/bin/env python3
"""Extract timestamped evidence from a local video for a reference-answer review."""
import argparse
from collections import deque
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import wave


TIME_BASE = re.compile(r"config in time_base:\s*(\d+)/(\d+)")
FRAME_INFO = re.compile(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\s+pts_time:\S+(?:\s+duration:\s*(\d+))?")
FRAME_SIZE = re.compile(r"\bs:(\d+)x(\d+)")
READ_IMAGE_LIMIT = 600_000


def seconds(value):
    try:
        number = Decimal(value)
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite() or number < 0:
        raise argparse.ArgumentTypeError("expected finite non-negative seconds")
    return number


def crop_box(value):
    try:
        x, y, width, height = (int(part) for part in value.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError("expected X,Y,WIDTH,HEIGHT in display pixels") from None
    if min(x, y) < 0 or min(width, height) < 1:
        raise argparse.ArgumentTypeError("crop origin must be nonnegative and size positive")
    return x, y, width, height


def executable(name, scratch):
    explicit = os.environ.get("VIDEOQA_" + name.upper())
    if explicit:
        return explicit
    platform_dir = f"{platform.system().lower()}-{platform.machine().lower()}"
    local = Path(__file__).resolve().parents[1] / "vendor" / "bin" / platform_dir / name
    if local.is_file():
        if os.access(local, os.X_OK):
            return str(local)
        # A ZIP extractor may discard executable bits on the read-only /skills mount.
        copy = scratch / name
        if shutil.disk_usage(scratch).free < local.stat().st_size:
            raise ValueError(f"Insufficient temporary space to launch packaged {name}")
        shutil.copyfile(local, copy)
        copy.chmod(0o700)
        return str(copy)
    installed = shutil.which(name)
    if installed:
        return installed
    raise ValueError(f"No runnable {name} for {platform_dir}; provide a matching bundled program "
                     f"or set VIDEOQA_{name.upper()} to a compatible installed executable.")


def check_duration(source, at, scratch):
    result = subprocess.run([executable("ffprobe", scratch), "-v", "error", "-protocol_whitelist", "file,pipe",
                             "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1",
                             str(source)], capture_output=True, text=True)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Cannot probe media duration")
    value = result.stdout.strip()
    # Some containers omit duration. In that case the actual decoded frame interval
    # below still bounds a request at the end of the stream.
    if value not in ("", "N/A") and at >= Decimal(value):
        raise ValueError(f"The requested time is outside the container duration of {value} s")


def displayed_pts(input_args, target):
    """Look for the frame whose presentation interval contains target."""
    cmd = input_args + ["-vf", "showinfo,select='eq(n,0)'", "-c:v", "mjpeg", "-f", "image2",
                        "-update", "1", "pipe:1"]
    # Only one discarded image initializes the output stream. Read the PTS log incrementally
    # and stop at the next frame, even when a VFR video holds one picture for a long time.
    clock, previous, last_duration = None, None, 0
    tail = deque(maxlen=4)
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace") as process:
        try:
            for line in process.stderr:
                tail.append(line.strip())
                base = TIME_BASE.search(line)
                if base:
                    clock = Fraction(int(base[1]), int(base[2]))
                frame = FRAME_INFO.search(line)
                if frame and clock is not None:
                    pts = int(frame[1])
                    when = pts * clock
                    if when == target:
                        return pts
                    if when > target:
                        return previous
                    previous = pts
                    last_duration = int(frame[2] or 0)
            if process.wait() != 0:
                raise ValueError("\n".join(tail))
        finally:
            if process.poll() is None:
                process.kill()
    if previous is not None:
        if target < (previous + last_duration) * clock:
            return previous
        raise ValueError("The requested time is beyond the displayed video frames")
    return None


def render_frame(input_cmd, filters, crop, dest):
    """Encode only the selected frame, retaining source resolution until size requires scaling."""
    if crop:
        x, y, width, height = crop
        filters += f",crop=w={width}:h={height}:x={x}:y={y}:exact=1"
    quality = 2
    size = None
    while True:
        view = filters if size is None else filters + f",scale={size[0]}:{size[1]}"
        cmd = input_cmd + ["-vf", view, "-fps_mode", "passthrough", "-frames:v", "1",
                           "-c:v", "mjpeg", "-q:v", str(quality), "-f", "image2", "-update", "1", "pipe:1"]
        result = subprocess.run(cmd, capture_output=True)
        log = result.stderr.decode("utf-8", errors="replace")
        if result.returncode:
            raise ValueError("\n".join(log.strip().splitlines()[-6:]) or "Failed to encode selected frame")
        match = FRAME_INFO.search(log)
        clock = TIME_BASE.search(log)
        if not match or not clock or not result.stdout:
            raise ValueError("No decoded video frame with a usable source timestamp")
        line = log[match.end():].split("\n", 1)[0]
        dimensions = FRAME_SIZE.search(line)
        if not dimensions:
            raise ValueError("FFmpeg did not report the source frame dimensions")
        source_width, source_height = map(int, dimensions.groups())
        if crop and (x + width > source_width or y + height > source_height):
            raise ValueError(f"Crop is outside the displayed {source_width}x{source_height} frame")
        view_width, view_height = size or (crop[2:] if crop else (source_width, source_height))
        image_bytes = len(result.stdout)
        if image_bytes <= READ_IMAGE_LIMIT:
            dest.write_bytes(result.stdout)
            return int(match[1]), int(clock[1]), int(clock[2]), {
                "image_bytes": image_bytes, "source_size": [source_width, source_height],
                "image_size": [view_width, view_height], "crop_xywh": crop,
            }
        if quality == 2:
            quality = 5
            continue
        ratio = min(0.85, 0.93 * math.sqrt(READ_IMAGE_LIMIT / image_bytes))
        size = (max(1, int(view_width * ratio)), max(1, int(view_height * ratio)))
        if size == (view_width, view_height):
            raise ValueError("Cannot fit this frame within the harness image limit")


def extract(args, dest, scratch):
    source = args.source.resolve(strict=True)
    if not source.is_file() or source.stat().st_size == 0:
        raise ValueError(f"Source has no media data: {source}")
    cmd = [executable("ffmpeg", scratch), "-hide_banner", "-nostdin", "-y",
           "-loglevel", "info" if args.action == "frame" else "error",
           "-protocol_whitelist", "file,pipe"]
    record = {"source": str(source), "artifact": str(args.out.resolve()), "kind": args.action}
    if args.action == "frame":
        position = ["-ss", format(args.at, "f")]
        stream = ["-copyts", "-start_at_zero", "-i", str(source), "-map", "0:V:0"]
        filters = "showinfo"
        if args.displayed:
            check_duration(source, args.at, scratch)
            position.append("-noaccurate_seek")
            chosen = displayed_pts(cmd + position + stream, Fraction(args.at))
            if chosen is None:
                # An index can land after the requested instant. Decode from the start.
                position = []
                chosen = displayed_pts(cmd + stream, Fraction(args.at))
            if chosen is None:
                raise ValueError("No video frame was displayed at the requested time")
            filters = f"select='eq(pts,{chosen})',showinfo"
        pts, numerator, denominator, image = render_frame(cmd + position + stream, filters, args.crop, dest)
        actual = Fraction(pts * numerator, denominator)
        if args.cutoff is not None and actual > args.cutoff:
            raise ValueError("The next decoded frame is after the cutoff. Choose an earlier --at.")
        if args.displayed and pts != chosen:
            raise ValueError("Decoded frame timestamp did not match the selected source frame")
        record.update(requested_sec=float(args.at), frame_sec=float(actual), frame_pts=pts,
                      time_base=f"{numerator}/{denominator}", **image,
                      selection="displayed" if args.displayed else "at_or_after")
        return record
    elif args.action == "audio":
        start, end = format(args.start, "f"), format(args.end, "f")
        max_samples = int((args.end - args.start) * 16000)
        filters = (f"atrim=start={start}:end={end},asetpts=PTS-{start}/TB,"
                   f"aresample=16000:async=1:first_pts=0,atrim=end_sample={max_samples}")
        cmd.extend(["-ss", start, "-copyts", "-start_at_zero", "-i", str(source),
                    "-af", filters, "-map", f"0:a:{args.track}",
                    "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", "-f", "wav"])
    else:
        cmd.extend(["-copyts", "-start_at_zero", "-i", str(source), "-map", f"0:s:{args.track}",
                    "-c:s", "subrip", "-f", "srt"])

    result = subprocess.run(cmd + [str(dest)], stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    if result.returncode:
        details = result.stderr.strip().splitlines()
        raise ValueError("\n".join(details[-6:]) or f"FFmpeg exited with {result.returncode}")
    if dest.stat().st_size == 0:
        raise ValueError("The selected stream or time produced no evidence")
    if args.action == "audio":
        with wave.open(str(dest), "rb") as wav:
            count = wav.getnframes()
            if not count:
                raise ValueError("No audio samples in the requested interval")
            duration = Decimal(count) / wav.getframerate()
        record.update(start_sec=float(args.start), end_sec=float(args.start + duration),
                      requested_end_sec=float(args.end), track=args.track)
    else:
        text = dest.read_text(encoding="utf-8-sig")
        blocks = re.split(r"\n\s*\n", text.strip())
        cues = []
        for block in blocks:
            lines = block.splitlines()
            if len(lines) < 3:
                raise ValueError("Incomplete SRT cue")
            timing = re.fullmatch(r"(\d+:\d\d:\d\d,\d{3}) --> (\d+):(\d\d):(\d\d),(\d{3})(?: .*)?", lines[1])
            if not timing:
                raise ValueError(f"Unexpected SRT timing: {lines[1]}")
            hours, minutes, secs, millis = map(int, timing.groups()[1:])
            end = Decimal(hours * 3600 + minutes * 60 + secs) + Decimal(millis) / 1000
            if args.cutoff is None or end <= args.cutoff:
                cues.append("\n".join([str(len(cues) + 1), *lines[1:]]))
        if not cues:
            raise ValueError("No complete subtitle cues within the requested time range")
        dest.write_text("\n\n".join(cues) + "\n", encoding="utf-8")
        record.update(cue_count=len(cues), track=args.track)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    frame = commands.add_parser("frame", help="save the first frame at or after --at as a JPEG")
    frame.add_argument("--at", required=True, type=seconds)
    frame.add_argument("--crop", type=crop_box, metavar="X,Y,WIDTH,HEIGHT",
                       help="extract a region of the selected frame before fitting the 600,000-byte read limit")
    frame.add_argument("--displayed", action="store_true",
                       help="select the frame visible at the requested instant, including between frame onsets")
    audio = commands.add_parser("audio", help="save 16 kHz mono signed 16-bit PCM as a WAV")
    audio.add_argument("--start", required=True, type=seconds)
    audio.add_argument("--end", required=True, type=seconds)
    subtitles = commands.add_parser("subtitles", help="export a text subtitle stream as UTF-8 SRT")
    for subparser in [frame, audio, subtitles]:
        subparser.add_argument("source", type=Path)
        subparser.add_argument("--out", type=Path, required=True)
        subparser.add_argument("--cutoff", type=seconds, help="latest permitted source time in seconds")
    for subparser in [audio, subtitles]:
        subparser.add_argument("--track", type=int, default=0, help="zero-based index within the stream type")
    args = parser.parse_args()
    if args.action == "audio" and (args.end - args.start) * 16000 < 1:
        parser.error("The interval must span at least one 16 kHz sample")
    if args.action != "frame" and args.track < 0:
        parser.error("--track must be non-negative")
    if args.cutoff is not None and (getattr(args, "at", 0) > args.cutoff or
                                    getattr(args, "end", 0) > args.cutoff):
        parser.error("The requested time exceeds --cutoff")
    if args.out.resolve() == args.source.resolve():
        parser.error("Choose an output file distinct from the source")
    try:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=args.out.parent, prefix=".videoqa-") as staging, \
                tempfile.TemporaryDirectory(prefix="videoqa-tools-") as scratch:
            dest = Path(staging) / "artifact"
            record = extract(args, dest, Path(scratch))
            dest.replace(args.out)
        print(json.dumps(record, ensure_ascii=False))
    except (OSError, ValueError, wave.Error) as exc:
        print(f"media: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
