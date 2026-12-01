#!/usr/bin/env python3
"""Locate candidate picture cuts and measure native display frames on the source timeline."""
import argparse
from bisect import bisect_left, bisect_right
from collections import deque
from fractions import Fraction
import json
from math import ceil
from pathlib import Path
import re
import subprocess
import tempfile

from media import executable, seconds


TIME_BASE = re.compile(r"config in time_base:\s*(\d+/\d+)")
FRAME = re.compile(r"\bn:\s*\d+\s+pts:\s*(-?\d+)\b.*?\bduration:\s*(\d+)")


def scan(source, start, end, threshold, scratch):
    # Keep native timing through downscaling. Only the small preview drives scene
    # similarity. The final select emits one disposable JPEG, even on a static shot.
    cmd = [executable("ffmpeg", scratch), "-hide_banner", "-nostdin", "-nostats",
           "-loglevel", "info", "-xerror", "-protocol_whitelist", "file,pipe",
           "-copyts", "-start_at_zero", "-ss", format(start, "f")]
    source_base = None
    window = f"select='gte(t,{start:f})',"
    if end is not None:
        probe = subprocess.run([executable("ffprobe", scratch), "-v", "error",
                                "-protocol_whitelist", "file,pipe", "-select_streams", "V:0",
                                "-show_entries", "stream=time_base", "-of", "csv=p=0", str(source)],
                               capture_output=True, text=True)
        if probe.returncode or not probe.stdout.strip():
            raise ValueError("Cannot read the source picture time base: " + probe.stderr.strip())
        source_base = Fraction(probe.stdout.strip())
        # Cutting demuxed packets can discard permitted B-frames. Stop on the
        # first excluded presentation tick, before resizing or comparing pictures.
        first_tick = ceil(Fraction(start) / source_base)
        stop_tick = ceil(Fraction(end) / source_base)
        window = f"trim=start_pts={first_tick}:end_pts={stop_tick},"
    filters = (window + "scale=320:-2,showinfo@frames=checksum=0,"
               f"select='eq(n,0)+gt(scene,{threshold})',showinfo@cuts=checksum=0,"
               "select='eq(n,0)'")
    cmd += ["-i", str(source), "-map", "0:V:0", "-an", "-sn", "-dn", "-vf", filters,
            "-fps_mode", "passthrough", "-c:v", "mjpeg", "-f", "image2", "-update", "1", "pipe:1"]
    pts, candidates, base, last_duration = [], [], None, 0
    scan_left = Fraction(start)
    scan_right = Fraction(end) if end is not None else None
    tail = deque(maxlen=8)
    with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          encoding="utf-8", errors="replace") as proc:
        try:
            for line in proc.stderr:
                tail.append(line.strip())
                if "[showinfo@" not in line:
                    continue
                native = "[showinfo@frames " in line
                clock = TIME_BASE.search(line)
                if clock and native:
                    value = Fraction(clock[1])
                    if source_base is not None and value != source_base:
                        raise ValueError("Decoded picture time base differs from the source time base.")
                    if base is not None and base != value:
                        raise ValueError("Picture time base changed within the scan; inspect smaller ranges.")
                    base = value
                    continue
                frame = FRAME.search(line)
                if not frame:
                    continue
                stamp = int(frame[1])
                if base is None:
                    raise ValueError("Missing source picture time base.")
                t = stamp * base
                if t < scan_left or (scan_right is not None and t >= scan_right):
                    continue
                if native:
                    if pts and stamp <= pts[-1]:
                        raise ValueError("Picture PTS are not strictly increasing in this range.")
                    pts.append(stamp)
                    last_duration = int(frame[2])
                elif "[showinfo@cuts " in line:
                    candidates.append(stamp)
            if proc.wait():
                raise ValueError("Picture scan failed: " + " ".join(tail))
        finally:
            if proc.poll() is None:
                proc.kill()
    if not pts or not base:
        raise ValueError("No timed picture frames in this range.")
    # eq(n,0) initializes the output; the first frame after a seek is not itself cut evidence.
    return pts, base, [p for p in candidates if p != pts[0]], last_duration


def sec(t):
    return round(float(t), 9)


def compare_onset(bounds, expected, tolerance, cut_tolerance, rows, base, scan_left, scan_right):
    lo, hi = map(Fraction, bounds)
    if lo < scan_left or scan_right is None or hi >= scan_right:
        raise ValueError("The observed onset interval is outside the scanned frames; widen the range.")
    after, before = map(Fraction, expected)
    tolerance, cut_tolerance = Fraction(tolerance), Fraction(cut_tolerance)
    candidates = []
    for shot in rows:
        left = None if shot["in_pts"] is None else shot["in_pts"] * base
        right = None if shot["out_pts"] is None else shot["out_pts"] * base
        after_shot = right is not None and (lo >= right if cut_tolerance == 0 else lo - cut_tolerance > right)
        if (left is not None and hi + cut_tolerance < left) or after_shot:
            continue
        row = {"shot_id": shot["id"], "after_in_sec": None if left is None else [sec(lo-left), sec(hi-left)],
               "before_out_sec": None if right is None else [sec(right-hi), sec(right-lo)]}
        if left is not None and right is not None:
            # Both reference offsets describe one physical onset, so intersect the
            # two allowable onset intervals before comparing them to the evidence.
            allowed_lo = max(left + after - tolerance, right - before - tolerance)
            allowed_hi = min(left + after + tolerance, right - before + tolerance)
            compatible_lo, compatible_hi = max(lo, allowed_lo), min(hi, allowed_hi)
            row["joint_possible_onset_sec"] = ([sec(compatible_lo), sec(compatible_hi)]
                                                if compatible_lo <= compatible_hi else None)
            if compatible_lo > compatible_hi:
                outcome = "contradicted"
            elif allowed_lo <= lo and hi <= allowed_hi:
                outcome = "consistent"
            else:
                outcome = "uncertain"
        else:
            outcome = "uncertain_partial_shot"
        candidates.append(row)
    if not candidates:
        raise ValueError("No displayed shot covers the observed onset interval.")
    if len(candidates) != 1:
        outcome = "uncertain_cut_assignment"
    return {"observed_onset_sec": [sec(lo), sec(hi)], "reference_after_in_sec": sec(after),
            "reference_before_out_sec": sec(before), "offset_tolerance_sec": sec(tolerance),
            "cut_tolerance_sec": sec(cut_tolerance), "comparison": outcome, "candidates": candidates}


def analyze(args, pts, base, cuts, last_duration):
    lookup = {p: i for i, p in enumerate(pts)}
    if any(p not in lookup for p in cuts) or cuts != sorted(set(cuts)):
        raise ValueError("Cut PTS must be distinct, increasing, and present in the scanned frames.")
    bounds = [0, *(lookup[p] for p in cuts if p != pts[0]), len(pts)]
    first_is_start = args.start == 0 or pts[0] in cuts
    # Without an explicit end, the decoder ran to EOF, so the final frame's
    # native display duration supplies the exclusive boundary of the picture track.
    eof = pts[-1] + last_duration if args.end is None and last_duration > 0 else None
    scan_end = None if last_duration == 0 else (pts[-1] + last_duration) * base
    if args.end is not None:
        upper = Fraction(args.end)
        scan_end = min(scan_end, upper) if scan_end is not None else upper

    def frame_info(i):
        end = pts[i+1] if i+1 < len(pts) else pts[-1] + last_duration
        upper = end * base
        if scan_end is not None:
            upper = min(upper, scan_end)
        view_at = sec((pts[i]*base + upper)/2)
        if args.end is not None:
            view_at = min(view_at, float(args.end))
        return {"pts": pts[i], "sec": sec(pts[i]*base),
                "view_at_sec": view_at}

    rows = []
    for idx, (a, b) in enumerate(zip(bounds, bounds[1:])):
        left = pts[a] if a or first_is_start else None
        right = pts[b] if b < len(pts) else eof
        row = {"id": idx, "in_pts": left, "out_pts": right,
               "in_sec": None if left is None else sec(left*base),
               "out_sec": None if right is None else sec(right*base),
               "first_scanned": frame_info(a), "last_scanned": frame_info(b-1)}
        if left is not None and right is not None:
            center = (left + right) * Fraction(1, 2)
            at = bisect_left(pts, center, lo=a, hi=b)
            row.update(duration_sec=sec((right-left)*base), frame_count=b-a,
                       middle_frame_half_up=frame_info(a+(b-a)//2),
                       midpoint_sec=sec(center*base),
                       first_frame_at_or_after_midpoint=frame_info(at) if at < b else None)
        rows.append(row)

    def neighbors(shot):
        return [i if 0 <= i < len(rows) else None for i in (shot-1,shot,shot+1)]

    queries = []
    cut_times = [pts[i]*base for i in bounds[1:-1]]
    for query in args.at:
        t = Fraction(query)
        if t < pts[0]*base or (scan_end is not None and t >= scan_end) or (scan_end is None and t > pts[-1]*base):
            raise ValueError(f"No scanned displayed frame at {query} s; widen the scan.")
        shot = bisect_right(cut_times, t)
        left, right = rows[shot]["in_pts"], rows[shot]["out_pts"]
        alternatives = []
        for idx in (shot-1, shot):
            if args.cut_tolerance > 0 and 0 <= idx < len(cut_times) and abs(t-cut_times[idx]) <= Fraction(args.cut_tolerance):
                other = idx if shot == idx+1 else idx+1
                alternatives.append({"cut_sec": sec(cut_times[idx]), "alternative_neighbor_ids": neighbors(other)})
        queries.append({"at_sec": sec(t), "neighbor_ids": neighbors(shot),
                        "since_in_sec": None if left is None else sec(t-left*base),
                        "until_out_sec": None if right is None else sec(right*base-t),
                        "near_cut": alternatives})
    comparison = None
    if args.onset_bounds is not None:
        comparison = compare_onset(args.onset_bounds, args.expected_offsets, args.offset_tolerance,
                                   args.cut_tolerance, rows, base, pts[0]*base, scan_end)
    if queries or comparison:
        relevant = set()
        if comparison:
            for candidate in comparison["candidates"]:
                relevant.update(neighbors(candidate["shot_id"]))
        for q in queries:
            relevant.update(q["neighbor_ids"])
            for alt in q["near_cut"]:
                relevant.update(alt["alternative_neighbor_ids"])
        rows = [r for r in rows if r["id"] in relevant]
    return {"source": str(args.source), "time_base": str(base), "cut_basis":
            "reviewer_supplied_pts" if args.confirmed_pts is not None else "scene_candidates_need_visual_confirmation",
            "threshold": args.threshold, "shots": rows, "queries": queries, "onset_comparison": comparison}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--start", type=seconds, default=seconds("0"))
    parser.add_argument("--end", type=seconds, help="exclusive input scan boundary, in seconds")
    parser.add_argument("--cutoff", type=seconds, help="exclusive viewing deadline; caps the scan and evidence requests")
    parser.add_argument("--threshold", type=float, default=0.18, help="FFmpeg scene similarity change threshold (0..1)")
    parser.add_argument("--at", default="", help="comma-separated event/onset times in container-relative seconds")
    parser.add_argument("--cut-tolerance", type=seconds, default=seconds("0"),
                        help="report adjacent assignments for events this close to a cut")
    parser.add_argument("--confirmed-pts", help="replace cut candidates with all visually confirmed incoming PTS in the range (comma-separated)")
    parser.add_argument("--onset-bounds", help="independently observed earliest,latest possible word onset in absolute seconds")
    parser.add_argument("--expected-offsets", help="reference seconds since the incoming cut,until the outgoing cut (same onset)")
    parser.add_argument("--offset-tolerance", type=seconds, help="inclusive error allowed on each reference offset (seconds)")
    args = parser.parse_args()
    try:
        comparison_options = (args.onset_bounds, args.expected_offsets, args.offset_tolerance)
        if any(v is not None for v in comparison_options):
            if any(v is None for v in comparison_options) or args.confirmed_pts is None:
                raise ValueError("Use --onset-bounds, --expected-offsets, --offset-tolerance and --confirmed-pts together.")
            args.onset_bounds = [seconds(v.strip()) for v in args.onset_bounds.split(",")]
            args.expected_offsets = [seconds(v.strip()) for v in args.expected_offsets.split(",")]
            if len(args.onset_bounds) != 2 or len(args.expected_offsets) != 2 or args.onset_bounds[0] > args.onset_bounds[1]:
                raise ValueError("Expected onset bounds earliest,latest and two reference offsets after-in,before-out.")
        args.at = [seconds(v.strip()) for v in args.at.split(",") if v.strip()]
        if args.cutoff is not None:
            if args.end is not None and args.end > args.cutoff:
                raise ValueError("--end exceeds the viewing --cutoff.")
            if args.end is None:
                args.end = args.cutoff
            if (args.start >= args.cutoff or any(t >= args.cutoff for t in args.at)
                    or (args.onset_bounds is not None and args.onset_bounds[1] >= args.cutoff)):
                raise ValueError("The start, event or observed onset must precede the exclusive viewing --cutoff.")
        if not 0 <= args.threshold <= 1 or (args.end is not None and args.end <= args.start):
            raise ValueError("Check threshold and requested scan range.")
        args.source = args.source.resolve(strict=True)
        with tempfile.TemporaryDirectory(prefix="videoqa-edits-") as tmp:
            pts, base, cuts, last_duration = scan(args.source, args.start, args.end, args.threshold, Path(tmp))
        if args.confirmed_pts is not None:
            cuts = [int(p.strip()) for p in args.confirmed_pts.split(",") if p.strip()]
        print(json.dumps(analyze(args, pts, base, cuts, last_duration), ensure_ascii=False, separators=(",", ":")))
    except (OSError, ValueError, argparse.ArgumentTypeError) as exc:
        parser.exit(1, f"edit_timeline: {exc}\n")


if __name__ == "__main__":
    main()
