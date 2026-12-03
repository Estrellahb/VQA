#!/usr/bin/env python3
"""
Plan C+ VideoQA Candidate Pre-filter (Zero third-party Python dependencies).

Checks:
1. Technical hard gates via ffprobe: duration (300-900s), short side >= 720px,
   codec (H.264 preferred), audio & embedded/sidecar English subtitles.
2. Title & subtitle text redline scan: violence/blood, sexual/explicit comedy,
   low-visual-density formats (podcast/slideshow/lyrics), and high WPM (>180).
3. Optional lightweight visual dynamics check via ffmpeg (--visual-check):
   long static freeze ratio (freezedetect) and rapid montage cut rate.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v"}

TITLE_LOW_VISUAL_BLACKLIST = [
    "podcast", "full speech", "audiobook", "lyric video", "lyrics only",
    "audio only", "slideshow", "powerpoint", "top 10 countdown",
    "q&a session", "interview sitting", "highlights montage",
]

VIOLENCE_REDLINE_TERMS = [
    "gore", "bloody", "brutal knockout", "ko compilation", "massacre",
    "beheading", "execution", "jumpscare", "cry of fear", "call of duty zombies",
    "mortal kombat", "outlast", "resident evil", "fatal crash", "headshot montage",
]

SEXUAL_REDLINE_TERMS = [
    "18+", "nsfw", "hentai", "erotic", "porn", "blowjob", "handjob",
    "genital", "penis", "vagina", "dildo", "orgasm", "uncensored roast",
    "dirty jokes", "masturbat",
]

SUBTITLE_VIOLENCE_TERMS = [
    "blood everywhere", "bleeding out", "splatter", "decapitat", "slit throat",
    "shot him dead", "corpse", "mutilat",
]


def find_bin(name: str, env_var: str) -> str | None:
    override = os.environ.get(env_var)
    if override and os.path.exists(override):
        return override
    return shutil.which(name)


def run_ffprobe(ffprobe: str, video_path: Path) -> dict[str, Any]:
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(video_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def find_sidecar_subtitle(video_path: Path) -> Path | None:
    stem = video_path.stem
    parent = video_path.parent
    candidates = [
        parent / f"{stem}.en.vtt",
        parent / f"{stem}.en.srt",
        parent / f"{stem}.vtt",
        parent / f"{stem}.srt",
    ]
    for c in candidates:
        if c.is_file():
            return c
    for ext in (".vtt", ".srt"):
        for p in parent.glob(f"{stem}*{ext}"):
            return p
    return None


def clean_subtitle_text(raw: str) -> str:
    lines = []
    for line in raw.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.upper().startswith(("WEBVTT", "KIND:", "LANGUAGE:", "NOTE")):
            continue
        if re.match(r"^\d+$", s):
            continue
        if "-->" in s:
            continue
        s = re.sub(r"<[^>]+>", " ", s)
        s = re.sub(r"\{[^}]+\}", " ", s)
        lines.append(s)
    return " ".join(lines)


def scan_text(text: str, terms: list[str]) -> list[str]:
    low = text.lower()
    hits = []
    for t in terms:
        if t in low:
            hits.append(t)
    return hits


def run_visual_check(ffmpeg: str, video_path: Path, duration: float) -> dict[str, Any]:
    # Lightweight check on downscaled 2fps stream: freeze ratio + scene cut frequency
    res: dict[str, Any] = {"freeze_ratio": None, "scene_cuts_per_sec": None}
    # 1. Freeze detection (static > 8s segments)
    cmd_freeze = [
        ffmpeg, "-hide_banner", "-nostats", "-i", str(video_path),
        "-vf", "fps=2,scale=320:-2,freezedetect=n=-35dB:d=8",
        "-an", "-f", "null", "-",
    ]
    p1 = subprocess.run(cmd_freeze, capture_output=True, text=True, check=False)
    freeze_durs = [float(m) for m in re.findall(r"freeze_duration:\s*([0-9.]+)", p1.stderr)]
    if duration > 0:
        res["freeze_ratio"] = round(min(1.0, sum(freeze_durs) / duration), 3)
        res["freeze_segments"] = len(freeze_durs)

    # 2. Scene cut rate (sample first 180s or full if shorter)
    sample_sec = min(180.0, duration) if duration > 0 else 180.0
    cmd_scene = [
        ffmpeg, "-hide_banner", "-nostats", "-t", f"{sample_sec:.1f}",
        "-i", str(video_path),
        "-vf", "fps=2,scale=320:-2,select='gt(scene,0.35)',showinfo",
        "-an", "-f", "null", "-",
    ]
    p2 = subprocess.run(cmd_scene, capture_output=True, text=True, check=False)
    cuts = len(re.findall(r"pts_time:", p2.stderr))
    if sample_sec > 0:
        res["scene_cuts_per_sec"] = round(cuts / sample_sec, 3)
    return res


def analyze_video(
    video_path: Path,
    ffprobe: str,
    ffmpeg: str | None,
    visual_check: bool,
) -> dict[str, Any]:
    reasons: list[str] = []
    warnings: list[str] = []

    info = run_ffprobe(ffprobe, video_path)
    fmt = info.get("format", {})
    streams = info.get("streams", [])

    duration = float(fmt.get("duration") or 0.0)
    size_mb = round(video_path.stat().st_size / (1024 * 1024), 2)

    vstreams = [s for s in streams if s.get("codec_type") == "video"]
    astreams = [s for s in streams if s.get("codec_type") == "audio"]
    sstreams = [s for s in streams if s.get("codec_type") == "subtitle"]

    if not vstreams:
        return {
            "file": str(video_path),
            "decision": "REJECT",
            "reasons": ["NO_VIDEO_STREAM"],
            "warnings": [],
        }

    vs = vstreams[0]
    width = int(vs.get("width") or 0)
    height = int(vs.get("height") or 0)
    short_side = min(width, height)
    codec = str(vs.get("codec_name") or "unknown").lower()

    # 1. Hard technical gates
    if duration < 300 or duration > 900:
        reasons.append(f"DURATION_OUT_OF_RANGE({duration:.1f}s, need 300-900s)")
    elif duration < 330 or duration > 660:
        warnings.append(f"DURATION_OUTSIDE_SWEET_SPOT({duration:.1f}s, ideal 330-660s)")

    if short_side < 720:
        reasons.append(f"LOW_RESOLUTION({width}x{height}, need short_side>=720)")

    if codec != "h264":
        warnings.append(f"NON_H264_CODEC({codec}, transcode to h264 while preserving subtitle tracks)")

    if not astreams:
        warnings.append("NO_AUDIO_STREAM(verify English compliance requirements)")

    # 2. Title & filename blacklist
    name_str = video_path.stem
    low_vis_hits = scan_text(name_str, TITLE_LOW_VISUAL_BLACKLIST)
    vio_title_hits = scan_text(name_str, VIOLENCE_REDLINE_TERMS)
    sex_title_hits = scan_text(name_str, SEXUAL_REDLINE_TERMS)
    if vio_title_hits:
        reasons.append(f"TITLE_VIOLENCE_REDLINE({','.join(vio_title_hits)})")
    if sex_title_hits:
        reasons.append(f"TITLE_SEXUAL_REDLINE({','.join(sex_title_hits)})")
    if low_vis_hits:
        warnings.append(f"TITLE_LOW_VISUAL_RISK({','.join(low_vis_hits)})")

    # 3. Subtitle inspection
    sidecar = find_sidecar_subtitle(video_path)
    en_embedded = [
        s for s in sstreams
        if str((s.get("tags") or {}).get("language", "")).lower().startswith(("en", "eng"))
    ]
    sub_meta: dict[str, Any] = {
        "embedded_count": len(sstreams),
        "embedded_english": len(en_embedded),
        "sidecar_file": str(sidecar) if sidecar else None,
        "word_count": None,
        "wpm": None,
    }

    if not sstreams and not sidecar:
        warnings.append("NO_SOFT_SUBTITLES_FOUND(confirm burned English captions exist and are non-spoiler)")

    sub_text = ""
    if sidecar:
        try:
            sub_text = clean_subtitle_text(sidecar.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            sub_text = ""
    elif en_embedded and ffmpeg:
        # Extract first English soft subtitle to stdout as srt for scanning
        idx = en_embedded[0].get("index")
        cmd = [ffmpeg, "-v", "error", "-i", str(video_path), "-map", f"0:{idx}", "-f", "srt", "-"]
        p = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if p.returncode == 0 and p.stdout:
            sub_text = clean_subtitle_text(p.stdout)

    if sub_text:
        words = re.findall(r"[A-Za-z0-9']+", sub_text)
        wc = len(words)
        sub_meta["word_count"] = wc
        if duration > 0:
            wpm = round(wc / (duration / 60.0), 1)
            sub_meta["wpm"] = wpm
            if wpm > 180:
                warnings.append(f"HIGH_SPEECH_DENSITY({wpm} WPM > 180, risk of talking-head or caption spoiler)")
        sex_sub_hits = scan_text(sub_text, SEXUAL_REDLINE_TERMS)
        vio_sub_hits = scan_text(sub_text, SUBTITLE_VIOLENCE_TERMS)
        if sex_sub_hits:
            reasons.append(f"SUBTITLE_SEXUAL_REDLINE({','.join(sex_sub_hits[:5])})")
        if vio_sub_hits:
            warnings.append(f"SUBTITLE_VIOLENCE_SIGNAL({','.join(vio_sub_hits[:5])})")

    # 4. Optional visual dynamics check
    vis_meta: dict[str, Any] = {}
    if visual_check and ffmpeg:
        vis_meta = run_visual_check(ffmpeg, video_path, duration)
        fr = vis_meta.get("freeze_ratio")
        cr = vis_meta.get("scene_cuts_per_sec")
        if fr is not None and fr > 0.35:
            reasons.append(f"HIGH_STATIC_FREEZE_RATIO({fr:.1%} > 35%)")
        elif fr is not None and fr > 0.20:
            warnings.append(f"MODERATE_STATIC_RATIO({fr:.1%})")
        if cr is not None and cr > 0.60:
            reasons.append(f"FAST_MONTAGE_CUTS({cr:.2f} cuts/s > 0.60)")

    # Final decision
    if reasons:
        decision = "REJECT"
    elif len(warnings) >= 2 or any("HIGH_SPEECH_DENSITY" in w or "LOW_VISUAL_RISK" in w or "VIOLENCE" in w for w in warnings):
        decision = "REVIEW"
    else:
        decision = "PASS"

    return {
        "file": str(video_path),
        "decision": decision,
        "reasons": reasons,
        "warnings": warnings,
        "metrics": {
            "duration_sec": round(duration, 2),
            "width": width,
            "height": height,
            "short_side": short_side,
            "codec": codec,
            "size_mb": size_mb,
            "audio_streams": len(astreams),
            "subtitles": sub_meta,
            "visual": vis_meta,
        },
    }


def collect_videos(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    vids = []
    for p in sorted(target.rglob("*")):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
            vids.append(p)
    return vids


def main() -> int:
    parser = argparse.ArgumentParser(description="Pre-filter candidate videos for Plan C+ Hard VideoQA.")
    parser.add_argument("target", help="Video file or directory containing candidate videos")
    parser.add_argument("--out", help="Write structured JSON report to this path")
    parser.add_argument("--visual-check", action="store_true", help="Run ffmpeg freeze & scene-cut dynamics check")
    args = parser.parse_args()

    ffprobe = find_bin("ffprobe", "VIDEOQA_FFPROBE")
    ffmpeg = find_bin("ffmpeg", "VIDEOQA_FFMPEG")
    if not ffprobe:
        print("ERROR: ffprobe not found in PATH or VIDEOQA_FFPROBE.", file=sys.stderr)
        return 2

    target = Path(args.target)
    if not target.exists():
        print(f"ERROR: target not found: {target}", file=sys.stderr)
        return 2

    videos = collect_videos(target)
    results = []
    counts = {"PASS": 0, "REVIEW": 0, "REJECT": 0}
    for vp in videos:
        try:
            r = analyze_video(vp, ffprobe, ffmpeg, args.visual_check)
        except Exception as exc:
            r = {"file": str(vp), "decision": "REJECT", "reasons": [f"PROBE_ERROR({exc})"], "warnings": []}
        results.append(r)
        counts[r["decision"]] = counts.get(r["decision"], 0) + 1
        note = "; ".join(r["reasons"] or r["warnings"] or ["OK"])
        print(f"[{r['decision']:6s}] {vp.name} | {note}")

    summary = {"total": len(results), "counts": counts, "results": results}
    print(f"\nSummary: total={len(results)} | PASS={counts['PASS']} | REVIEW={counts['REVIEW']} | REJECT={counts['REJECT']}")

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Report written to: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
