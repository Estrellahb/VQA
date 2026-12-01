#!/usr/bin/env python3
"""Export the image displayed at each time-bucket midpoint in a short video window."""
import argparse
from collections import deque
from decimal import Decimal
from fractions import Fraction
import json
import math
from pathlib import Path
import subprocess
import tempfile

from media import FRAME_INFO, READ_IMAGE_LIMIT, TIME_BASE, executable, render_frame, seconds


def display_times(command, targets):
    """Map midpoints to preceding frame onsets including held frames in VFR video."""
    scan = command + ["-vf", "showinfo=checksum=0,select='eq(n,0)'", "-c:v", "mjpeg",
                      "-f", "image2", "-update", "1", "pipe:1"]
    selected = []
    previous = last_duration = clock = None
    tail = deque(maxlen=6)
    with subprocess.Popen(scan, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace") as process:
        try:
            for line in process.stderr:
                tail.append(line.strip())
                clock_info = TIME_BASE.search(line)
                if clock_info:
                    clock = Fraction(int(clock_info[1]), int(clock_info[2]))
                frame = FRAME_INFO.search(line)
                if not frame or not clock:
                    continue
                pts = int(frame[1])
                current = pts * clock
                if previous is not None and current < previous[0] * previous[1]:
                    raise ValueError("Non-monotone video presentation times in requested window")
                while len(selected) < len(targets) and targets[len(selected)] < current:
                    if previous is None:
                        return []  # Index landed late; caller retries from the start.
                    selected.append(previous)
                if len(selected) == len(targets):
                    return selected
                previous = (pts, clock)
                last_duration = int(frame[2] or 0)
                if targets[len(selected)] == current:
                    selected.append(previous)
                    if len(selected) == len(targets):
                        return selected
            if process.wait():
                raise ValueError(f"Video decode failed (FFmpeg {process.returncode}): " + "\n".join(tail))
        finally:
            if process.poll() is None:
                process.kill()
    if previous is not None:
        last_end = (previous[0] + last_duration) * previous[1]
        while len(selected) < len(targets) and targets[len(selected)] < last_end:
            selected.append(previous)
    if len(selected) != len(targets):
        raise ValueError(f"No displayed frame at {float(targets[len(selected)]):.6f} seconds")
    return selected


def export(source, start, end, step, output, times=None):
    if times:
        targets = sorted(set(times))
        if len(targets) > 20:
            raise ValueError("At most 20 time points per invocation")
        start, end, step = targets[0], targets[-1], Decimal(0)
        seek = max(Decimal(0), start - 2)
    else:
        if end <= start or step <= 0:
            raise ValueError("Require end > start and interval > 0")
        count = math.ceil((end - start) / step)
        if count > 20:
            raise ValueError("Use a shorter window (at most 20 buckets per invocation)")
        targets = [(start + i * step + min(end, start + (i + 1) * step)) / 2 for i in range(count)]
        seek = start
    source = source.resolve(strict=True)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="videoqa-tools-") as scratch, \
            tempfile.TemporaryDirectory(prefix=".window-", dir=output) as staging:
        stage = Path(staging)
        base = [executable("ffmpeg", Path(scratch)), "-hide_banner", "-nostdin", "-nostats",
                "-loglevel", "info", "-protocol_whitelist", "file,pipe"]
        stream = ["-copyts", "-start_at_zero", "-i", str(source), "-map", "0:V:0", "-an", "-sn", "-dn"]
        command = base + ["-ss", format(seek, "f"), "-noaccurate_seek"] + stream
        times = display_times(command, targets)
        if not times:
            command = base + stream
            times = display_times(command, targets)
            if not times:
                raise ValueError(f"No video frame before the requested midpoint {targets[0]}")

        unique = list(dict.fromkeys(times))
        filters = "select='" + "+".join(f"eq(pts,{pts})" for pts, _ in unique) + "',showinfo=checksum=0"
        # Keep the window small enough for the platform reader. For fine text use media.py --crop.
        fit = "scale=w='min(iw,1600)':h='min(ih,1000)':force_original_aspect_ratio=decrease"
        batch = command + ["-vf", filters + "," + fit, "-fps_mode", "passthrough",
                           "-frames:v", str(len(unique)), "-c:v", "mjpeg", "-q:v", "6",
                           "-f", "image2", str(stage / "frame-%03d.jpg")]
        result = subprocess.run(batch, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace")
        if result.returncode:
            raise ValueError(f"JPEG export failed (FFmpeg {result.returncode}): "
                             + "\n".join(result.stderr.splitlines()[-6:]))
        clock_info = TIME_BASE.search(result.stderr)
        emitted = [int(m[1]) for m in FRAME_INFO.finditer(result.stderr)]
        if (not clock_info or emitted != [pts for pts, _ in unique] or
                any(clock != Fraction(int(clock_info[1]), int(clock_info[2])) for _, clock in unique)):
            raise ValueError("Exported JPEG timestamps differ from selected source frames")

        images = {}
        for i, (pts, clock) in enumerate(unique, 1):
            path = stage / f"frame-{i:03d}.jpg"
            if path.stat().st_size > READ_IMAGE_LIMIT:
                actual, num, den, _ = render_frame(command, f"select='eq(pts,{pts})',showinfo", None, path)
                if actual != pts or Fraction(num, den) != clock:
                    raise ValueError("Resized JPEG timestamp differs from the selected source frame")
            if not 0 < path.stat().st_size <= READ_IMAGE_LIMIT:
                raise ValueError(f"JPEG missing or unreadable: {path.name}")
            images[pts, clock] = path
        frames = []
        for requested, (pts, clock) in zip(targets, times):
            path = output / images[pts, clock].name
            frames.append({"requested_sec": float(requested), "frame_sec": float(pts * clock),
                           "frame_pts": pts, "time_base": str(clock), "artifact": str(path.resolve())})
        for path in images.values():
            path.replace(output / path.name)
    return {"source": str(source), "start_sec": float(start), "end_sec": float(end),
            "interval_sec": float(step), "frames": frames}


def contact_sheet(frames, output):
    """Tile frames 2 per row with their times, as one image within the platform read limit."""
    from PIL import Image, ImageDraw, ImageFont
    tiles = []
    for frame in frames:
        with Image.open(frame["artifact"]) as image:
            tile = image.convert("RGB")
            tile.thumbnail((1024, 1024))
            tiles.append(tile)
    width = max(t.width for t in tiles)
    height = max(t.height for t in tiles)
    rows = math.ceil(len(tiles) / 2)
    sheet = Image.new("RGB", (width * min(2, len(tiles)), height * rows), "black")
    try:
        font = ImageFont.load_default(size=28)
    except TypeError:  # Pillow < 10.1
        font = ImageFont.load_default()
    draw = ImageDraw.Draw(sheet)
    for i, (tile, frame) in enumerate(zip(tiles, frames)):
        x, y = (i % 2) * width, (i // 2) * height
        sheet.paste(tile, (x, y))
        label = f"{frame['requested_sec']:.3f}s"
        box = draw.textbbox((x + 8, y + 8), label, font=font)
        draw.rectangle((box[0] - 4, box[1] - 4, box[2] + 4, box[3] + 4), fill="black")
        draw.text((x + 8, y + 8), label, fill="yellow", font=font)
    path = output / f"sheet-{frames[0]['requested_sec']:.3f}.jpg"
    for quality in (85, 75, 65, 55, 45):
        sheet.save(path, "JPEG", quality=quality)
        if path.stat().st_size <= READ_IMAGE_LIMIT:
            return str(path.resolve())
    sheet.thumbnail((sheet.width * 3 // 4, sheet.height * 3 // 4))
    sheet.save(path, "JPEG", quality=60)
    if path.stat().st_size > READ_IMAGE_LIMIT:
        raise ValueError("Contact sheet exceeds the platform image read limit")
    return str(path.resolve())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--start", type=seconds)
    parser.add_argument("--end", type=seconds)
    parser.add_argument("--interval", type=seconds, default=Decimal(1))
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--times", help="comma-separated time points from language-input sample_times")
    parser.add_argument("--sheet", action="store_true", help="also tile the frames into one 2x2 image")
    args = parser.parse_args()
    if not args.times and (args.start is None or args.end is None):
        parser.error("give --start and --end, or --times")
    try:
        times = [seconds(t) for t in args.times.split(",")] if args.times else None
        result = export(args.source, args.start, args.end, args.interval, args.out_dir, times)
        if args.sheet:
            result["sheet"] = contact_sheet(result["frames"], args.out_dir)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False))
    except (OSError, ValueError) as exc:
        parser.exit(1, f"visual_frames: {exc}\n")


if __name__ == "__main__":
    main()
