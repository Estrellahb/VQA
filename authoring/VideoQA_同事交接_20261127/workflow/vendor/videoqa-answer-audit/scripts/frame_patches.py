#!/usr/bin/env python3
"""Measure grayscale patches in native display frames relative to a confirmed cut."""
import argparse
from decimal import Decimal, InvalidOperation
from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess
import tempfile

from media import TIME_BASE, executable, seconds


NATIVE_FRAME = re.compile(r"\bn:\s*(\d+)\s+pts:\s*(-?\d+).*?\bs:(\d+)x(\d+)")
PATCH = re.compile(r"\bpts:\s*(-?\d+).*?\bplane_checksum:\[([0-9A-Fa-f]+)\]\s+mean:\[(\d+)\]")


def point(spec):
    try:
        name, coords = spec.split("=")
        x, y = map(Decimal, coords.split(","))
        if not name or not all(v.is_finite() and 0 <= v <= 100 for v in (x, y)):
            raise ValueError
    except (ValueError, InvalidOperation):
        raise argparse.ArgumentTypeError("Expected NAME=X,Y in percent, e.g. A=53,3") from None
    return name, x, y


def measure(args, scratch):
    src = str(args.source.resolve(strict=True))
    offsets = sorted(set(int(s) for s in args.frames.split(",")))
    if not offsets or offsets[0] < 0 or args.shot_pts < 0:
        raise ValueError("Offsets and shot PTS must be nonnegative")
    if not 1 <= args.size <= 255 or args.size % 2 != 1:
        raise ValueError("Choose an odd patch width from 1 to 255")
    if len({p[0] for p in args.point}) != len(args.point):
        raise ValueError("Use a distinct label for each point")
    probe = subprocess.run([
        executable("ffprobe", scratch), "-v", "error", "-protocol_whitelist", "file,pipe",
        "-select_streams", "V:0", "-show_entries", "stream=time_base", "-of", "json", src,
    ], capture_output=True, check=True)
    base = Fraction(json.loads(probe.stdout)["streams"][0]["time_base"])
    begin = args.shot_pts * base
    if args.cutoff is not None and begin > args.cutoff:
        raise ValueError("The edit is past the viewing cutoff")

    source_frames = f"gte(pts,{args.shot_pts})"
    limit_filter = ""
    if args.cutoff is not None:
        last_tick = Fraction(args.cutoff) // base
        source_frames += f"*lte(pts,{last_tick})"
        # Use a presentation-time limit. An input -to can discard packets
        # needed to reconstruct the last permitted B-frames.
        limit_filter = f"trim=end_pts={last_tick + 1},"
    wanted = "+".join(f"eq(n,{n})" for n in offsets)
    half = args.size // 2
    area = args.size ** 2
    rows = {}
    ffmpeg = executable("ffmpeg", scratch)
    for name, x, y in args.point:
        left = f"floor((iw-1)*{x:f}/100+0.5)-{half}"
        top = f"floor((ih-1)*{y:f}/100+0.5)-{half}"
        filters = (f"{limit_filter}select='{source_frames}',showinfo@native=checksum=0,select='{wanted}',"
                   f"scale=out_range=full,format=gray,crop={args.size}:{args.size}:'{left}':'{top}':exact=1,"
                   "showinfo@patch")
        cmd = [
            ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info", "-protocol_whitelist", "file,pipe",
            "-ss", f"{max(0, float(begin)-1):.9f}", "-noaccurate_seek", "-copyts", "-start_at_zero",
            "-i", src, "-map", "0:V:0", "-an", "-sn", "-dn", "-vf", filters, "-fps_mode", "passthrough",
            "-frames:v", str(len(offsets)), "-c:v", "mjpeg", "-f", "image2", "-update", "1", "pipe:1",
        ]
        result = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                encoding="utf-8", errors="replace")
        if result.returncode:
            raise ValueError("FFmpeg could not measure the source: " + " ".join(result.stderr.splitlines()[-5:]))
        native, patches, clocks = {}, [], set()
        for line in result.stderr.splitlines():
            if "showinfo@native" in line or "showinfo@patch" in line:
                clock = TIME_BASE.search(line)
                if clock:
                    clocks.add(Fraction(int(clock[1]), int(clock[2])))
                if "showinfo@native" in line:
                    m = NATIVE_FRAME.search(line)
                    if m:
                        idx, pts, width, height = map(int, m.groups())
                        native[idx] = (pts, width, height)
                else:
                    m = PATCH.search(line)
                    if m:
                        patches.append((int(m[1]), int(m[2], 16) & 65535, int(m[3])))
        if clocks != {base}:
            raise ValueError("Source, decoded frame and patch clocks do not match")
        if len(patches) != len(offsets) or not native or native[0][0] != args.shot_pts:
            raise ValueError("The cut PTS or requested frames are unavailable in the permitted interval")
        for n, (pts, remainder, rounded_mean) in zip(offsets, patches):
            if n not in native or native[n][0] != pts:
                raise ValueError("Requested offset and measured PTS disagree")
            _, width, height = native[n]
            px = int((width - 1) * x / 100 + Decimal("0.5"))
            py = int((height - 1) * y / 100 + Decimal("0.5"))
            if min(px, py, width - 1 - px, height - 1 - py) < half:
                raise ValueError(f"{name}: the centered patch extends outside the native frame")
            # In gray8, showinfo's zero-initialized Adler-32 low half gives the
            # byte sum modulo 65521. The rounded mean resolves the wrap for area < 65521.
            total = remainder + round((area * rounded_mean - remainder) / 65521) * 65521
            if not 0 <= total <= 255 * area or abs(total / area - rounded_mean) > 0.501:
                raise ValueError("Patch checksum and mean disagree")
            row = rows.setdefault(n, {"offset_frame": n, "pts": pts, "sec": float(pts * base), "points": {}})
            row["points"][name] = {"center_xy": [px, py], "sum": total, "mean": round(total / area, 4)}
    return {"source": src, "shot_pts": args.shot_pts, "time_base": str(base), "patch_size": args.size,
            "grayscale": "FFmpeg full-range gray8 before JPEG encoding", "frames": list(rows.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--shot-pts", type=int, required=True)
    parser.add_argument("--frames", required=True, help="Comma-separated display-frame offsets from the cut (0-based)")
    parser.add_argument("--point", type=point, action="append", required=True, help="Repeat NAME=X,Y (percent)")
    parser.add_argument("--size", type=int, default=9)
    parser.add_argument("--cutoff", type=seconds)
    args = parser.parse_args()
    try:
        with tempfile.TemporaryDirectory(prefix="frame-patches-") as tmp:
            print(json.dumps(measure(args, Path(tmp)), ensure_ascii=False))
    except (OSError, ValueError, subprocess.SubprocessError, KeyError, IndexError) as exc:
        parser.exit(1, f"frame_patches: {exc}\n")


if __name__ == "__main__":
    main()
